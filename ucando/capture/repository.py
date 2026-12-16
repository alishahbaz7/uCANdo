"""The folder all sessions live in, and how one is shared.

A plain folder tree anyone can open in Explorer, copy to a server or put on a shared drive::

    <repository>/Hyundai/Aura/2026-12-16 1030 Petrol 3fa2/session.json ...
    <repository>/_shared/      zip files made for sharing
    <repository>/_removed/     removed sessions: moved here, never deleted

There is no database behind it: what is in the folder is what is listed, so a session copied in by
hand appears by itself.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import zipfile
from datetime import datetime
from typing import Optional

from . import catalogue, photos
from .session import Session, clock_text, readings_csv, safe_name, write_json

SHARED, REMOVED = "_shared", "_removed"
#: What a shared copy leaves out when asked: who and whose, never what the car is.
PRIVATE_VEHICLE = ("vin", "registration", "engine_number")
PRIVATE_SESSION = ("person", "place", "customer", "purpose", "note")
#: Photos that show a number plate or the VIN, whole or in part.
PRIVATE_PHOTOS = ("front", "rear", "left", "right", "vin_plate", "app", "other")
_MAX_ZIP = 8 * 1024 ** 3


class Repository:
    def __init__(self, folder: str):
        self.folder = os.path.abspath(folder)
        self._cache: dict[str, tuple[float, dict]] = {}

    def ready(self) -> None:
        os.makedirs(self.folder, exist_ok=True)

    def available(self) -> bool:
        return os.path.isdir(self.folder)

    # ----- finding ---------------------------------------------------------
    def folders(self) -> list[str]:
        out = []
        try:
            for make in os.scandir(self.folder):
                if not make.is_dir() or make.name.startswith("_"):
                    continue
                for model in os.scandir(make.path):
                    if model.is_dir():
                        out += [s.path for s in os.scandir(model.path)
                                if s.is_dir() and os.path.isfile(os.path.join(s.path, "session.json"))]
        except OSError:
            pass
        return out

    def _read(self, folder: str) -> Optional[dict]:
        path = os.path.join(folder, "session.json")
        try:
            stamp = os.path.getmtime(path)
            hit = self._cache.get(folder)
            if hit and hit[0] == stamp:
                return hit[1]
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return None
        self._cache[folder] = (stamp, data)
        return data

    def sessions(self, q: str = "") -> list[dict]:
        rows = []
        for folder in self.folders():
            d = self._read(folder)
            if d is None:
                continue
            v, people = d.get("vehicle", {}), d.get("session", {})
            live = [a for a in d.get("tests", []) if not a.get("replaced") and a.get("state") != "stopped"]
            row = {
                "id": d.get("id"), "folder": folder, "make": v.get("make", ""), "model": v.get("model", ""),
                "variant": v.get("variant", ""), "year": v.get("year", ""), "registration": v.get("registration", ""),
                "vin": v.get("vin", ""), "fuel": catalogue.FUELS.get(v.get("fuel", ""), ("",))[0],
                "person": people.get("person", ""), "place": people.get("place", ""), "created": d.get("created", 0),
                "date": clock_text(d.get("created"), "%d %b %Y, %H:%M"), "shared": bool(d.get("shared")),
                "tests": len({a["test"] for a in live if a["state"] in ("done", "kept", "recorded", "absent")}),
                "check": len({a["test"] for a in live if a["state"] in ("check", "nochange")}),
                "photos": len(d.get("photos", [])), "taps": [{"id": t["id"], "name": t["name"]} for t in d.get("taps", [])],
                "seconds": round(sum(max(0.0, (p.get("t1") or p["t0"]) - p["t0"]) for p in d.get("parts", []))),
            }
            if q:
                text = " ".join(str(row[k]) for k in ("make", "model", "variant", "year", "registration", "vin", "fuel",
                                                      "person", "place", "date")).lower()
                if not all(w in text for w in q.lower().split()):
                    continue
            rows.append(row)
        rows.sort(key=lambda r: -r["created"])
        return rows

    def find(self, sid: str) -> str:
        for folder in self.folders():
            d = self._read(folder)
            if d and d.get("id") == sid:
                return folder
        raise KeyError(sid)

    def data(self, sid: str) -> dict:
        return self._read(self.find(sid)) or {}

    # ----- same car? -------------------------------------------------------
    def known(self, sid: str, vehicle: dict, vins: list[str], ids: set[str]) -> list[dict]:
        """Earlier sessions of this car, or of the same model by its bus. Only the VIN or the number
        plate says *this car*: two cars of one model send the same IDs."""
        from ..vin import normalise
        mine = {normalise(v) for v in [vehicle.get("vin", ""), *vins] if v}
        plate = normalise(vehicle.get("registration", ""))
        out = []
        for row in self.sessions():
            if row["id"] == sid:
                continue
            d = self._read(row["folder"]) or {}
            theirs = {normalise(v) for v in [row["vin"], *(x["vin"] for x in d.get("vins", []))] if v}
            name = " ".join(x for x in (row["make"], row["model"]) if x)
            if mine & theirs or plate and plate == normalise(row["registration"]):
                out.append({"id": row["id"], "same": "car", "score": 1.0, "text": f"The same car as on {row['date']}", "name": name})
                continue
            best = 0.0
            for t in d.get("taps", []):
                other = set(t.get("ids") or [])
                if ids and other:
                    best = max(best, len(ids & other) / len(ids | other))
            if best >= 0.8:
                out.append({"id": row["id"], "same": "model", "score": round(best, 2), "name": name,
                            "text": f"The same bus as the {name} of {row['date']}: {best:.0%} of the IDs"})
        out.sort(key=lambda k: (k["same"] != "car", -k["score"]))
        return out[:5]

    # ----- moving ----------------------------------------------------------
    def place(self, session: Session) -> None:
        """Move a session under the make and model it has now. Called while nothing records."""
        want = os.path.join(self.folder, safe_name(session.vehicle.get("make")), safe_name(session.vehicle.get("model")),
                            os.path.basename(session.folder))
        if os.path.normcase(want) == os.path.normcase(session.folder) or os.path.exists(want):
            return
        old = os.path.dirname(session.folder)
        os.makedirs(os.path.dirname(want), exist_ok=True)
        os.rename(session.folder, want)
        session.folder = want
        self._tidy(old)

    def _tidy(self, folder: str) -> None:
        for _ in range(2):                                     # an empty model folder, then its make
            try:
                if os.path.normcase(folder) == os.path.normcase(self.folder):
                    return
                os.rmdir(folder)
            except OSError:
                return
            folder = os.path.dirname(folder)

    def remove(self, sid: str) -> str:
        folder = self.find(sid)
        where = os.path.join(self.folder, REMOVED)
        os.makedirs(where, exist_ok=True)
        parent = os.path.dirname(folder)
        name = f"{os.path.basename(os.path.dirname(parent))} {os.path.basename(parent)} {os.path.basename(folder)}"
        target, n = os.path.join(where, name), 2
        while os.path.exists(target):
            target, n = os.path.join(where, f"{name} ({n})"), n + 1
        os.rename(folder, target)
        self._cache.pop(folder, None)
        self._tidy(parent)
        return target

    # ----- sharing ---------------------------------------------------------
    def share(self, sid: str, *, private: bool = False, recordings: bool = True) -> dict:
        """One zip in ``_shared``. *private* keeps VIN, number plate, people and place in it;
        without it those are left out, with the photos that show them and the frames in which the car
        says its own VIN. *recordings* off sends the test files only, which is a fraction of the size."""
        folder = self.find(sid)
        data = json.loads(json.dumps(self._read(folder)))
        v, people = data["vehicle"], data["session"]
        dropped_ids: set[str] = set()
        left_out: list[str] = []
        if not private:
            dropped_ids = {i for x in data.get("vins", []) for i in x.get("ids", [])}
            for k in PRIVATE_VEHICLE:
                v.pop(k, None)
            for k in PRIVATE_SESSION:
                people.pop(k, None)
            data["vins"] = []
            data["requests"] = {"allowed": bool(data.get("requests", {}).get("allowed"))}
            gone = [p for p in data["photos"] if p["slot"] in PRIVATE_PHOTOS or p["file"].endswith((".heic", ".webp"))]
            data["photos"] = [p for p in data["photos"] if p not in gone]
            left_out.append("VIN, number plate, people, place, purpose and notes")
            if gone:
                left_out.append(f"{len(gone)} photos that can show the car's number plate or VIN")
            if dropped_ids:
                left_out.append("the frames in which the car says its VIN: " + ", ".join("0x" + i for i in sorted(dropped_ids)))
            for part in ("tests", "photos", "readings", "taps"):
                for x in data[part]:
                    x.pop("note", None)
                    (x.get("asked_values") or {}).pop("vin", None)
        if not recordings:
            data["parts"] = []
            left_out.append("the whole recording: only the test files are here")
        data["shared"] = {"left_out": left_out, "made": datetime.now().timestamp()}
        name = " ".join(x for x in (safe_name(v.get("make")), safe_name(v.get("model")), os.path.basename(folder),
                                    "" if private else "without private details", "" if recordings else "tests only") if x)
        where = os.path.join(self.folder, SHARED)
        os.makedirs(where, exist_ok=True)
        path = os.path.join(where, name + ".zip")
        keep_photos = {p["file"] for p in data["photos"]}
        with zipfile.ZipFile(path + ".part", "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            z.writestr("session.json", json.dumps(data, ensure_ascii=False, indent=1))
            for root, dirs, files in os.walk(folder):
                rel = os.path.relpath(root, folder).replace("\\", "/")
                top = rel.split("/")[0]
                if top == "recordings" and not recordings:
                    dirs[:] = []
                    continue
                for f in sorted(files):
                    arc = f if rel == "." else f"{rel}/{f}"
                    full = os.path.join(root, f)
                    if arc == "session.json" or f.endswith(".part"):
                        continue
                    if top == "photos" and f not in keep_photos:
                        continue
                    if rel == "." and f.startswith("Session report"):
                        continue                               # made again below, from what is in here
                    if not private:
                        if arc == "events.csv":
                            self._write_events(z, full)
                            continue
                        if arc == "readings.csv":
                            z.writestr(arc, "\ufeff" + readings_csv(data["readings"]))
                            continue
                        if top == "photos":
                            with open(full, "rb") as fh:
                                z.writestr(arc, photos.without_place(fh.read()) or b"")
                            continue
                        if f.endswith(".trc") and dropped_ids:
                            self._write_trace(z, full, arc, dropped_ids)
                            continue
                        if rel == "analysis" and f.startswith("reading ") and dropped_ids:
                            with open(full, encoding="utf-8") as fh:
                                pays = json.load(fh)
                            z.writestr(arc, json.dumps({t: {i: p for i, p in m.items() if i not in dropped_ids}
                                                        for t, m in pays.items()}))
                            continue
                    z.write(full, arc)
            from . import report
            z.writestr("Session report.html", report.html(Session(folder, data)))
        os.replace(path + ".part", path)
        return {"name": os.path.basename(path), "path": path, "size": os.path.getsize(path), "left_out": left_out}

    @staticmethod
    def _write_trace(z: zipfile.ZipFile, full: str, arc: str, ids: set[str]) -> None:
        drop = {f"{int(i, 16):0{8 if len(i) > 3 else 4}X}" for i in ids}
        with open(full, encoding="ascii", errors="replace") as src, z.open(arc, "w") as dst:
            for line in src:
                if not line.startswith(";"):
                    cols = line.split(None, 4)
                    if len(cols) > 3 and cols[3] in drop:
                        continue
                dst.write((line.rstrip("\n") + "\r\n").encode("ascii", "replace"))

    @staticmethod
    def _write_events(z: zipfile.ZipFile, full: str) -> None:
        """The log without the lines a person typed: those can name anyone."""
        with open(full, encoding="utf-8-sig", newline="") as f:
            lines = f.read().splitlines(keepends=True)
        z.writestr("events.csv", "\ufeff" + "".join(x for x in lines if ",note," not in x and ",vin," not in x))

    def shared(self) -> list[dict]:
        where = os.path.join(self.folder, SHARED)
        try:
            files = [f for f in os.scandir(where) if f.is_file() and f.name.lower().endswith(".zip")]
        except OSError:
            return []
        files.sort(key=lambda f: -f.stat().st_mtime)
        return [{"name": f.name, "size": f.stat().st_size, "date": clock_text(f.stat().st_mtime, "%d %b %Y, %H:%M")} for f in files]

    def shared_path(self, name: str) -> str:
        if name != os.path.basename(name) or not name.lower().endswith(".zip"):
            raise ValueError("Not a shared file")
        path = os.path.join(self.folder, SHARED, name)
        if not os.path.isfile(path):
            raise KeyError(name)
        return path

    def take_in(self, zip_path: str) -> dict:
        """A session zip from someone else becomes a session here."""
        self.ready()
        with tempfile.TemporaryDirectory(dir=self.folder, prefix="_incoming ") as tmp:
            try:
                with zipfile.ZipFile(zip_path) as z:
                    infos = z.infolist()
                    if "session.json" not in {i.filename for i in infos}:
                        raise ValueError("This zip is not a Capture studio session")
                    if sum(i.file_size for i in infos) > _MAX_ZIP:
                        raise ValueError("This zip is too large")
                    root = os.path.realpath(tmp)
                    for i in infos:
                        target = os.path.realpath(os.path.join(tmp, i.filename))
                        if re.match(r"^[A-Za-z]:|^[\\/]", i.filename) or os.path.commonpath([target, root]) != root:
                            raise ValueError("This zip holds files outside its own folder and was not opened")
                    for i in infos:
                        z.extract(i, tmp)
            except zipfile.BadZipFile:
                raise ValueError("This file is not a zip, or it is damaged")
            try:
                with open(os.path.join(tmp, "session.json"), encoding="utf-8") as f:
                    data = json.load(f)
                sid = str(data["id"])
                if not re.fullmatch(r"[0-9a-f]{4,16}", sid) or not isinstance(data["vehicle"], dict):
                    raise KeyError
            except (ValueError, KeyError, TypeError):
                raise ValueError("The session file in this zip cannot be read")
            try:
                there = self.data(sid)
            except KeyError:
                there = None
            if there is not None:
                raise ValueError(f"This session is already here, from {clock_text(there.get('created'), '%d %b %Y, %H:%M')}")
            for folder in ("recordings", "tests", "photos", "analysis"):
                os.makedirs(os.path.join(tmp, folder), exist_ok=True)
            fuel = catalogue.FUELS.get(data["vehicle"].get("fuel", ""), ("",))[0]
            name = " ".join(x for x in (clock_text(data.get("created"), "%Y-%m-%d %H%M"), fuel, sid) if x)
            target = os.path.join(self.folder, safe_name(data["vehicle"].get("make")),
                                  safe_name(data["vehicle"].get("model")), name)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copytree(tmp, target)
        data["received"] = datetime.now().timestamp()
        write_json(os.path.join(target, "session.json"), data)
        return {"id": sid, "folder": target}

    # ----- two sessions side by side ---------------------------------------
    def compare(self, a: str, b: str) -> dict:
        """The same tests in two sessions: is the signal at the same place? That is how a find on one
        car becomes a find for the model."""
        da, db = self.data(a), self.data(b)

        def best(d: dict) -> dict:
            out = {}
            for x in d.get("tests", []):
                if not x.get("replaced") and x["state"] != "stopped":
                    pick = None
                    for tap, res in (x.get("results") or {}).items():
                        ans = res.get("answers") or []
                        if ans and ans[0].get("kind") != "follows":        # the car's own answers are many, not one
                            pick = pick or ans[min((x.get("pick") or {}).get(tap, 0), len(ans) - 1)]
                    out[x["test"]] = {"title": x["title"], "state": x["state"], "pick": pick}
            return out

        from .report import where
        ra, rb = best(da), best(db)
        rows = []
        for t in list(ra) + [t for t in rb if t not in ra]:
            x, y = ra.get(t), rb.get(t)
            px, py = (x or {}).get("pick"), (y or {}).get("pick")
            same = False
            if px and py:
                places = {(p["id_hex"], p["start"]) for p in [py, *py.get("also", [])]}
                same = any((p["id_hex"], p["start"]) in places for p in [px, *px.get("also", [])])
            rows.append({"test": t, "title": (x or y)["title"], "a": (x or {}).get("state", "todo"), "b": (y or {}).get("state", "todo"),
                         "at_a": where(px) if px else "", "at_b": where(py) if py else "",
                         "verdict": "same" if same else "other" if px and py else "one" if px or py else "none"})
        ia = {i for t in da.get("taps", []) for i in t.get("ids") or []}
        ib = {i for t in db.get("taps", []) for i in t.get("ids") or []}
        return {"a": _head(da), "b": _head(db), "rows": rows,
                "ids": {"both": len(ia & ib), "a": sorted(ia - ib), "b": sorted(ib - ia)}}


def _head(d: dict) -> dict:
    v = d.get("vehicle", {})
    return {"id": d.get("id"), "name": " ".join(x for x in (v.get("make"), v.get("model"), v.get("variant")) if x),
            "date": clock_text(d.get("created"), "%d %b %Y, %H:%M"), "fuel": catalogue.FUELS.get(v.get("fuel", ""), ("",))[0]}
