"""One session: a car, what was connected where, every test, photo and reading, in one folder.

The folder explains itself. ``session.json`` holds everything the tool knows, ``events.csv`` what
happened when, and the recordings, photos and readings lie beside them under names a person can
read. Someone who was not there, with another tool, can still use all of it.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import secrets
import threading
from datetime import datetime
from typing import Any, Optional

from . import catalogue

FORMAT = 1
#: Attempts that count as finished for a test.
FINISHED = ("done", "kept", "absent", "skipped", "recorded")
#: What the state of an attempt is called on the page and in the reports.
STATE_LABEL = {
    "todo": "To do", "running": "Recording", "done": "Done", "check": "Check", "kept": "Done, kept as it is",
    "nochange": "No change seen", "absent": "Not on this bus", "skipped": "Skipped", "recorded": "Recorded",
    "stopped": "Stopped",
}


def safe_name(text: str, limit: int = 60) -> str:
    """A name Windows accepts in a folder. Never empty, never a path."""
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", str(text or ""))
    text = " ".join(text.split()).strip(". ")[:limit].strip(". ")
    if re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?", text):
        text = "_" + text
    return text or "Unknown"


def clock_text(t: Optional[float], fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    return datetime.fromtimestamp(t).strftime(fmt) if t else ""


def readings_csv(readings: list[dict]) -> str:
    f = io.StringIO()
    w = csv.writer(f)
    w.writerow(["Time", "Seconds since 1970", "What", "Value", "Unit", "Read from", "Note"])
    for r in readings:
        for v in r["values"]:
            w.writerow([clock_text(r["t"]), f"{r['t']:.3f}", v["label"], v["value"], v["unit"], r.get("source", ""),
                        r.get("note", "")])
    return f.getvalue()


def write_json(path: str, data: Any) -> None:
    """All or nothing: a crash in the middle leaves the previous file."""
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class Session:
    """The open session. Every change is saved at once: there is no Save button to forget."""

    def __init__(self, folder: str, data: dict):
        self.folder = folder
        self.data = data
        self.rev = 1
        self._lock = threading.RLock()
        self._activity: Optional[dict[int, dict]] = None

    # ----- on disk ---------------------------------------------------------
    @classmethod
    def create(cls, folder: str, vehicle: dict, people: dict, now: float) -> "Session":
        from .. import __version__
        sid = os.path.basename(folder).rsplit(" ", 1)[-1]
        s = cls(folder, {
            "format": FORMAT, "id": sid, "created": now, "updated": now, "app": f"uCANdo {__version__}",
            "vehicle": vehicle, "session": people, "set": "quick", "requests": {"allowed": False},
            "taps": [], "parts": [], "tests": [], "custom": [], "photos": [], "readings": [], "findings": {},
            "vins": [], "match": None, "n": 0,
        })
        for d in ("recordings", "tests", "photos", "analysis"):
            os.makedirs(os.path.join(folder, d), exist_ok=True)
        s.save()
        return s

    @classmethod
    def open(cls, folder: str) -> "Session":
        with open(os.path.join(folder, "session.json"), encoding="utf-8") as f:
            data = json.load(f)
        if data.get("format", 0) > FORMAT:
            raise ValueError("This session was made by a newer uCANdo. Update uCANdo to open it")
        s = cls(folder, data)
        s._mend()
        return s

    def _mend(self) -> None:
        """A part that was open when the tool stopped: its end is in the file itself."""
        changed = False
        for p in self.data["parts"]:
            if p.get("t1") is None:
                path = self.path("recordings", self.tap_folder(p["tap"]), p["file"])
                try:
                    from .. import logstore
                    st = logstore.load(path, use_cache=False)
                    p["frames"], p["t1"] = len(st), (st.t[-1] if len(st) else p["t0"])
                    p["mended"] = True
                except Exception:
                    p["t1"], p["lost"] = p["t0"], True
                changed = True
        if changed:
            self.event(self.data["updated"], "warning", "The recording was cut off here and has been closed")
            self.save()

    def save(self) -> None:
        with self._lock:
            self.data["updated"] = max(self.data.get("updated", 0), datetime.now().timestamp())
            self.rev += 1
            write_json(os.path.join(self.folder, "session.json"), self.data)

    def path(self, *parts: str) -> str:
        return os.path.join(self.folder, *parts)

    def inside(self, *parts: str) -> str:
        """A path that is certainly in this session's folder, whatever the page sent."""
        p = os.path.realpath(self.path(*parts))
        if os.path.commonpath([p, os.path.realpath(self.folder)]) != os.path.realpath(self.folder):
            raise ValueError("Not a file of this session")
        return p

    def event(self, t: float, kind: str, text: str, tap: str = "") -> None:
        path = self.path("events.csv")
        with self._lock:
            new = not os.path.exists(path)
            with open(path, "a", encoding="utf-8-sig" if new else "utf-8", newline="") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(["Time", "Seconds since 1970", "Connection", "Kind", "What happened"])
                w.writerow([datetime.fromtimestamp(t).isoformat(" ", "milliseconds"), f"{t:.3f}",
                            self.tap_name(tap), kind, text])
            self.rev += 1

    def events(self, limit: int = 200) -> list[dict]:
        try:
            with open(self.path("events.csv"), encoding="utf-8-sig", newline="") as f:
                rows = list(csv.reader(f))[1:]
        except OSError:
            return []
        return [{"time": r[0], "tap": r[2], "kind": r[3], "text": r[4]} for r in rows[-limit:] if len(r) >= 5][::-1]

    # ----- who and what ----------------------------------------------------
    @property
    def id(self) -> str:
        return self.data["id"]

    @property
    def vehicle(self) -> dict:
        return self.data["vehicle"]

    def title(self) -> str:
        v = self.vehicle
        return " ".join(x for x in (v.get("make"), v.get("model"), v.get("variant")) if x) or "Unnamed vehicle"

    def plan(self) -> list[dict]:
        return catalogue.plan(self.vehicle, which=self.data.get("set", "quick"),
                              requests=bool(self.data["requests"].get("allowed")), custom=self.data.get("custom"))

    def capabilities(self) -> set[str]:
        return catalogue.capabilities(self.vehicle, bool(self.data["requests"].get("allowed")))

    # ----- connections -----------------------------------------------------
    def tap(self, tap_id: str) -> dict:
        for t in self.data["taps"]:
            if t["id"] == tap_id:
                return t
        raise KeyError(tap_id)

    def tap_name(self, tap_id: str) -> str:
        try:
            return self.tap(tap_id)["name"]
        except KeyError:
            return ""

    def tap_folder(self, tap_id: str) -> str:
        return self.tap(tap_id)["folder"]

    def set_tap(self, data: dict) -> dict:
        """Add a connection point, or change what is written about one."""
        with self._lock:
            fields = {k: str(data.get(k, "")).strip()[:200] for k in ("name", "place", "pins", "cable", "note") if k in data}
            if data.get("id"):
                t = self.tap(data["id"])
                t.update(fields)
            else:
                n = 1 + max((int(x["id"][1:]) for x in self.data["taps"]), default=0)
                t = {"id": f"t{n}", "name": "", "place": "", "pins": "", "cable": "", "note": "", **fields}
                t["name"] = t["name"] or t["place"] or f"Connection {n}"
                t["folder"] = f"{n} {safe_name(t['name'], 30)}"
                self.data["taps"].append(t)
            self.save()
            return t

    def set_part(self, info: dict) -> None:
        with self._lock:
            for p in self.data["parts"]:
                if p["tap"] == info["tap"] and p["file"] == info["file"]:
                    p.update(info)
                    break
            else:
                self.data["parts"].append(dict(info))
            self.save()

    def recorded(self) -> dict[str, dict]:
        """How much there is of each connection, files that are still being written left out."""
        out: dict[str, dict] = {}
        for p in self.data["parts"]:
            r = out.setdefault(p["tap"], {"files": 0, "frames": 0})
            r["files"] += 1
            r["frames"] += p.get("frames") or 0
        return out

    # ----- tests -----------------------------------------------------------
    def next_number(self) -> int:
        with self._lock:
            self.data["n"] += 1
            return self.data["n"]

    def attempt(self, n: int) -> dict:
        for a in self.data["tests"]:
            if a["n"] == n:
                return a
        raise KeyError(n)

    def test_files(self, n: int, test: dict, taps: list[str]) -> dict[str, str]:
        times = f" x{test['cycles']}" if test.get("kind") == "switch" else ""
        again = sum(1 for a in self.data["tests"] if a["test"] == test["id"] and a.get("files"))
        name = f"{n:02d} {safe_name(test['title'], 50)}{times}{f' ({again + 1})' if again else ''}.trc"
        return {t: self.path("tests", self.tap_folder(t), name) for t in taps}

    def add_attempt(self, a: dict, activity: Optional[dict] = None) -> dict:
        """A new result for a test. Earlier ones of the same test on the same connection stay, marked
        as replaced: a first try that failed can still hold the only cold start of the day."""
        with self._lock:
            taps = set(a.get("taps") or [])
            if a["state"] != "stopped":
                for old in self.data["tests"]:
                    if old["test"] == a["test"] and not old.get("replaced") and \
                            (not taps or not old.get("taps") or taps & set(old["taps"])):
                        old["replaced"] = True
            self.data["tests"].append(a)
            if activity:
                self._load_activity()[a["n"]] = activity
                write_json(self.path("analysis", f"{a['n']:02d} bits that moved.json"), activity)
            self.save()
            return a

    def _load_activity(self) -> dict[int, dict]:
        if self._activity is None:
            self._activity = {}
            for a in self.data["tests"]:
                try:
                    with open(self.path("analysis", f"{a['n']:02d} bits that moved.json"), encoding="utf-8") as f:
                        self._activity[a["n"]] = json.load(f)
                except (OSError, ValueError):
                    pass
        return self._activity

    def others(self, test_id: str, tap: str) -> list[dict]:
        """What moved during the other tests on this connection. One entry per test."""
        act = self._load_activity()
        latest = {a["test"]: a["n"] for a in self.data["tests"]
                  if a["test"] != test_id and a["n"] in act and tap in act[a["n"]] and a["state"] != "stopped"}
        return [{k: set(v) for k, v in act[n][tap].items()} for n in latest.values()]

    def states(self, taps: list[str]) -> dict[str, dict]:
        """Every test's latest result, for the connections in use now."""
        out: dict[str, dict] = {}
        here = set(taps)
        for a in self.data["tests"]:
            if a.get("replaced") or a["state"] == "stopped":
                continue
            on = set(a.get("taps") or [])
            if not here or not on or on & here:
                out[a["test"]] = {"state": a["state"], "n": a["n"], "text": a.get("text", ""), "reason": a.get("reason", "")}
            elif a["test"] not in out:
                out[a["test"]] = {"state": "todo", "n": None, "text": "",
                                  "elsewhere": ", ".join(self.tap_name(t) for t in sorted(on))}
        return out

    # ----- readings --------------------------------------------------------
    def add_reading(self, reading: dict, payloads: dict[str, dict]) -> dict:
        with self._lock:
            n = 1 + max((r["n"] for r in self.data["readings"]), default=0)
            reading["n"] = n
            if payloads:
                write_json(self.path("analysis", f"reading {n}.json"), payloads)
            self.data["readings"].append(reading)
            self._write_readings()
            self.save()
            return reading

    def remove_reading(self, n: int) -> None:
        with self._lock:
            self.data["readings"] = [r for r in self.data["readings"] if r["n"] != n]
            self._write_readings()
            self.save()

    def reading_payloads(self, n: int) -> dict[str, dict]:
        try:
            with open(self.path("analysis", f"reading {n}.json"), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _write_readings(self) -> None:
        with open(self.path("readings.csv"), "w", encoding="utf-8-sig", newline="") as f:
            f.write(readings_csv(self.data["readings"]))

    # ----- photos ----------------------------------------------------------
    def add_photo(self, slot: str, label: str, data: bytes, ext: str, t: float, taken: str = "", note: str = "") -> dict:
        with self._lock:
            n = 1 + max((p["n"] for p in self.data["photos"]), default=0)
            name = f"{n:02d} {safe_name(label, 40)} {datetime.fromtimestamp(t):%H%M%S}.{ext}"
            with open(self.path("photos", name), "wb") as f:
                f.write(data)
            p = {"n": n, "slot": slot, "label": label, "file": name, "t": t, "taken": taken, "note": note,
                 "size": len(data)}
            self.data["photos"].append(p)
            self.save()
            return p

    def photo(self, n: int) -> dict:
        for p in self.data["photos"]:
            if p["n"] == n:
                return p
        raise KeyError(n)

    def remove_photo(self, n: int) -> None:
        with self._lock:
            p = self.photo(n)
            self.data["photos"].remove(p)
            try:
                os.remove(self.inside("photos", p["file"]))
            except OSError:
                pass
            self.save()

    # ----- what is still missing -------------------------------------------
    def progress(self, taps: list[str]) -> dict:
        st = self.states(taps)
        tests = [t for g in self.plan() for t in g["tests"] if t["in_set"] or t["id"] in st and st[t["id"]]["state"] != "todo"]
        count = {"all": len(tests), "done": 0, "check": 0, "skipped": 0, "left_s": 0}
        for t in tests:
            s = st.get(t["id"], {}).get("state", "todo")
            if s in ("done", "kept", "absent", "recorded"):
                count["done"] += 1
            elif s in ("check", "nochange"):
                count["check"] += 1
            elif s == "skipped":
                count["skipped"] += 1
            else:
                count["left_s"] += t["seconds"] + 20          # getting to the next thing takes time too
        return count

    def missing(self, taps: list[str]) -> list[dict]:
        """What would make this session better, most valuable first."""
        out: list[dict] = []
        v, caps = self.vehicle, self.capabilities()
        st = self.states(taps)
        for t in (t for g in self.plan() for t in g["tests"] if t["in_set"]):
            s = st.get(t["id"], {}).get("state", "todo")
            if s == "check":
                out.append({"level": 0, "go": "tests", "test": t["id"], "text": f"{t['title']}: {st[t['id']]['text']}"})
            elif s == "nochange":
                out.append({"level": 0, "go": "tests", "test": t["id"], "text": f"{t['title']}: no change seen. Was it really done?"})
        todo = [t["title"] for g in self.plan() for t in g["tests"]
                if t["in_set"] and st.get(t["id"], {}).get("state", "todo") == "todo"]
        if todo:
            out.append({"level": 1, "go": "tests", "text": f"{len(todo)} {'test' if len(todo) == 1 else 'tests'} to do: "
                        + ", ".join(todo[:4]) + (" and more" if len(todo) > 4 else "")})
        odo = {x["value"] for r in self.data["readings"] for x in r["values"] if x["key"] == "odometer"}
        if len(odo) < 2:
            out.append({"level": 1, "go": "photos", "text": "Two different odometer readings prove the odometer signal. "
                        f"{'One is' if odo else 'None is'} typed in so far"})
        have = {p["slot"] for p in self.data["photos"]}
        need = [label for key, label, must, _ in catalogue.for_vehicle(catalogue.PHOTOS, caps) if must and key not in have]
        if need:
            out.append({"level": 2, "go": "photos", "text": f"{len(need)} {'photo' if len(need) == 1 else 'photos'} missing: "
                        + ", ".join(need[:4]) + (" and more" if len(need) > 4 else "")})
        gaps = [label for key, label in (("vin", "VIN"), ("year", "model year"), ("gearbox", "gearbox"), ("key", "key type"))
                if not v.get(key)]
        if gaps:
            out.append({"level": 2, "go": "vehicle", "text": "Vehicle details missing: " + ", ".join(gaps)})
        return out


def new_folder(repo: str, vehicle: dict, now: float) -> str:
    """<repository>/<Make>/<Model>/<date> <fuel> <id>"""
    fuel = catalogue.FUELS.get(vehicle.get("fuel", ""), ("",))[0]
    name = " ".join(x for x in (clock_text(now, "%Y-%m-%d %H%M"), safe_name(fuel, 20) if fuel else "", secrets.token_hex(2)) if x)
    return os.path.join(repo, safe_name(vehicle.get("make")), safe_name(vehicle.get("model")), name)
