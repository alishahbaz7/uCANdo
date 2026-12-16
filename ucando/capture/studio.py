"""Capture studio: one session, one or two adapters, one test at a time.

This is where the parts meet. The page and the phone only ever talk to :class:`Studio`; everything
they show comes from :meth:`state` (what the session is) and :meth:`live` (what is happening now).
"""

from __future__ import annotations

import ctypes
import logging
import os
import shutil
import sys
import threading
import time
from contextlib import contextmanager
from typing import Callable, Optional

from .. import logstore, txproject
from ..hal import can_listen_only, create_interface
from ..logger import CanLogger
from ..oem_db import fingerprint_from_id_stats
from ..vin import is_valid_format, normalise
from . import buscheck, catalogue, check, findings, photos, report, requests, values, vinfind
from .phone import SKIP_REASONS
from .practice import PracticeCar
from .recorder import Clock, Recorder
from .repository import Repository
from .runner import Runner
from .session import Session, new_folder

_log = logging.getLogger("ucando.capture")

_TEXT = ("make", "model", "variant", "year", "vin", "registration", "engine", "battery_kwh", "gears", "drive_modes",
         "telematics", "wiring")
_CHOICE = {"fuel": catalogue.FUELS, "gearbox": catalogue.GEARBOXES, "body": catalogue.BODIES, "key": catalogue.KEYS}
NEEDED = ("make", "model", "fuel")                            # no session without them; the form marks them *
_PEOPLE = ("person", "place", "customer", "purpose", "note")
_MAKES = sorted({*vinfind.MAKERS.values(), "Isuzu", "Jeep", "Citroen", "BYD", "Force", "TVS", "Bajaj", "Hero", "Royal Enfield",
                 "Ather", "Ola Electric"})
_RANK = {"done": 4, "check": 3, "nochange": 2, "recorded": 1}
_HW = {"pcan": "PCAN", "neovi": "neoVI", "microchip": "Microchip", "virtual": "Virtual"}
_LOW_DISK = 2 * 1024 ** 3


def clean_vehicle(data: dict, old: Optional[dict] = None) -> dict:
    """Only the fields we know, as short text. The page is not the only one who can call this."""
    v = dict(old or {})
    for k in _TEXT:
        if k in data:
            v[k] = " ".join(str(data[k] or "").split())[:120]
    for k, table in _CHOICE.items():
        if k in data:
            v[k] = data[k] if data[k] in table else ""
    if "vin" in data:
        v["vin"] = normalise(v["vin"])
    if isinstance(data.get("equipment"), dict):
        v["equipment"] = {name: bool(data["equipment"].get(name, default)) for name, _, default in catalogue.EQUIPMENT}
    return v


class Studio:
    def __init__(self, *, bus, config, storage, oem, data_dir: str, count: Callable[[str], None] = lambda n: None):
        self.bus, self.config, self.storage, self.oem = bus, config, storage, oem
        self.data_dir = data_dir
        self._count = count
        self.clock = Clock()
        self.session: Optional[Session] = None
        self.recs: dict[int, Recorder] = {}
        self.second: Optional[dict] = None                  # {"iface", "logger", "wanted"} of the second adapter
        self.runner = Runner(self.clock, lambda: [self.recs[k] for k in sorted(self.recs)], self._test_done, self._test_event)
        self.last: Optional[dict] = None                    # the newest result, for the card and the voice
        self.phone = None                                   # set by api.py: the phone's own small server
        self.job: Optional[dict] = None                     # something slow in the background, in words
        self._lock = threading.RLock()
        self._repo: Optional[Repository] = None
        self._watch: Optional[threading.Thread] = None
        self._logger_seen: dict[int, object] = {}
        self._lost: dict[int, float] = {}                   # slot -> since when
        self._retry: dict[int, float] = {}                  # slot -> when to open it again
        self.car: Optional[PracticeCar] = None              # the virtual adapter's other end
        self._reopening = False                             # the main adapter changes mode on purpose
        self._ours = False                                  # the main bus was opened from here
        self._held: dict[str, dict] = {}                    # a reading begun, not yet typed
        self._known: list[dict] = []
        self._known_for: tuple = ()
        self._profile_hit: tuple = (None, None)
        self._warned_disk = False

    # ----- the repository --------------------------------------------------
    def _own_folder(self) -> str:
        return os.path.abspath(os.path.join(self.data_dir, "sessions"))

    @property
    def repo(self) -> Repository:
        folder = os.path.abspath(self.config.get("capture_dir") or self._own_folder())
        if self._repo is None or self._repo.folder != folder:
            self._repo = Repository(folder)
        return self._repo

    def set_folder(self, folder: str) -> None:
        with self._lock:
            if self.session:
                raise ValueError("Close the session first")
            folder = (folder or "").strip().strip('"')
            if folder:
                folder = os.path.abspath(os.path.expanduser(folder))
                try:
                    os.makedirs(folder, exist_ok=True)
                    probe = os.path.join(folder, ".ucando-write-test")
                    with open(probe, "w") as f:
                        f.write("ok")
                    os.remove(probe)
                except OSError as exc:
                    raise ValueError(f"uCANdo cannot write to this folder: {exc.strerror or exc}")
            self.config.set("capture_dir", folder)

    def overview(self, q: str = "") -> dict:
        repo = self.repo
        if repo.folder == self._own_folder():
            repo.ready()
        rows = repo.sessions(q)
        return {"folder": repo.folder, "own_folder": repo.folder != self._own_folder(), "available": repo.available(),
                "sessions": [{k: v for k, v in r.items() if k != "folder"} for r in rows], "shared": repo.shared(),
                "open": self.session.id if self.session else None}

    # ----- opening and closing ---------------------------------------------
    def create(self, vehicle: dict, people: dict) -> dict:
        with self._lock:
            self._no_session()
            v = self._spelled(clean_vehicle(vehicle))
            missing = [k for k in NEEDED if not v.get(k)]
            if missing:
                raise ValueError("Still needed: " + ", ".join(missing))
            v["body"] = v.get("body") or "car"
            self.repo.ready()
            now = self.clock.now()
            who = {k: " ".join(str(people.get(k) or "").split())[:200] for k in _PEOPLE}
            self.session = Session.create(new_folder(self.repo.folder, v, now), v, who, now)
            self.session.event(now, "session", "Session started")
            self._fresh()
            if who["person"]:
                self.config.set("capture_person", who["person"])
            self._count("captureSessions")
            return {"id": self.session.id}

    def open(self, sid: str) -> None:
        with self._lock:
            if self.session and self.session.id == sid:
                return
            self._no_session()
            self.session = Session.open(self.repo.find(sid))
            self._fresh()

    def vehicle_of(self, sid: str) -> dict:
        """The vehicle of an earlier session, to start a new one of the same car."""
        return dict(self.repo.data(sid).get("vehicle") or {})

    def _fresh(self) -> None:
        self.last, self._known, self._known_for, self._held = None, [], (), {}
        self._warned_disk = False

    def _no_session(self) -> None:
        if self.session:
            raise ValueError("Another session is open. Close it first")

    def close(self) -> None:
        """Stop everything this session started, and write its reports."""
        with self._lock:
            s = self.session
            if s is None:
                return
            self.runner.cancel()
        self.runner.wait(8)
        with self._lock:
            if self.session is not s:
                return
            self.stop_recording()
            self._close_second()
            self._practice(None)
            if self._ours:
                self.bus.disconnect()
                self._ours = False
            s.event(self.clock.now(), "session", "Session closed")
            s.save()
            self.write_report()
            self.session = None
        if self.phone:
            self.phone.stop()

    def write_report(self) -> None:
        try:
            report.write(self.need(), self._profile())
        except Exception:
            _log.exception("the session report was not written")

    def need(self) -> Session:
        if self.session is None:
            raise ValueError("Open a session first")
        return self.session

    # ----- who and what ----------------------------------------------------
    def set_vehicle(self, vehicle: dict, people: Optional[dict] = None) -> None:
        with self._lock:
            s = self.need()
            v = self._spelled(clean_vehicle(vehicle, s.vehicle))
            if not all(v.get(k) for k in NEEDED):
                raise ValueError("Make, model and fuel cannot be empty")
            s.data["vehicle"] = v
            for k in _PEOPLE:
                if people and k in people:
                    s.data["session"][k] = " ".join(str(people[k] or "").split())[:200]
            s.save()
            if not self.recs and not self.runner.running:
                try:
                    self.repo.place(s)
                except OSError as exc:                        # open in Explorer, or a file in it in Excel
                    _log.info("session folder not moved: %s", exc)

    def set_requests(self, allowed: bool, by: str = "") -> None:
        """Whether this session may send on the bus, and who said so."""
        s = self.need()
        by = " ".join((by or "").split())[:80]
        if allowed and not by:
            raise ValueError("Write down who allowed it")
        s.data["requests"] = {"allowed": bool(allowed), "by": by if allowed else "", "t": self.clock.now()}
        s.event(self.clock.now(), "note" if allowed else "session",
                f"Requests on the bus allowed by {by}" if allowed else "Requests on the bus no longer allowed")
        s.save()

    def set_plan(self, which: str) -> None:
        s = self.need()
        if which not in catalogue.SETS:
            raise ValueError("Unknown set")
        s.data["set"] = which
        s.save()

    # ----- connections -----------------------------------------------------
    def connect(self, slot: int, hw: str, channel: str, bitrate: int, tap: dict, listen_only: bool = True) -> dict:
        """Open an adapter for one connection point, start recording it, and check the bus."""
        with self._lock:
            s = self.need()
            self._idle()
            slot = 2 if int(slot) == 2 else 1
            if any(tap.get("id") and r.tap["id"] == tap["id"] and k != slot for k, r in self.recs.items()):
                raise ValueError("The other adapter already records this connection")
            self._stop_rec(slot)
            self._practice(channel if hw == "virtual" else None, slot)
            if slot == 2:
                if 1 not in self.recs:
                    raise ValueError("Connect the first adapter first")
                c = self.bus.conn or {}
                if c.get("hw") == hw and c.get("channel") == str(channel) and hw != "virtual":
                    raise ValueError("This adapter is already used by the first connection")
                self._close_second()
                self._open_second({"hw": hw, "channel": channel, "bitrate": bitrate, "listen_only": listen_only})
                real = self.second["iface"].listen_only
            else:
                real = self.bus.connect(hw, channel, bitrate=bitrate, simulate=False, listen_only=listen_only)["listen_only"]
                self._ours = True
            return self._record(slot, s.set_tap(tap), hw, channel, bitrate, real)

    def _practice(self, channel: Optional[str], slot: int = 1) -> None:
        """The virtual adapter has a practice car at its other end, so the studio can be learned and
        shown without a vehicle."""
        if slot == 2 and (channel is None or self.car):
            return
        car, self.car = self.car, None
        if car:
            car.stop()
        if channel is not None:
            self.car = PracticeCar.on_bus(self, channel, taps=False)

    def record_current(self, tap: dict) -> dict:
        """Record the bus that is already connected, as it is."""
        with self._lock:
            s = self.need()
            self._idle()
            c = self.bus.conn
            if not c:
                raise ValueError("No bus is connected")
            self._stop_rec(1)
            return self._record(1, s.set_tap(tap), c["hw"], c["channel"], c["bitrate"], c.get("listen_only", False))

    def _record(self, slot: int, t: dict, hw: str, channel, bitrate: int, listen_only: bool) -> dict:
        s = self.need()
        t.update(hw=hw, channel=str(channel), adapter=f"{_HW.get(hw, hw)} {channel}", bitrate=int(bitrate),
                 listen_only=bool(listen_only), other_bus=False)
        t.pop("check", None)
        rec = Recorder(s.path("recordings", t["folder"]), t, self.clock,
                       on_event=lambda at, kind, text, tid=t["id"]: s.event(at, kind, text, tid), on_part=s.set_part,
                       about=f"Session {s.id}, {t['name']}, {int(bitrate) // 1000} kbit/s")
        rec.start()
        self.recs[slot] = rec
        self._logger_seen[slot] = self._logger(slot)
        self._attach(slot, rec)
        s.event(self.clock.now(), "record", f"Recording started: {t['adapter']}, {int(bitrate) // 1000} kbit/s, "
                + ("listen-only" if listen_only else "not listen-only"), t["id"])
        s.save()
        if self._watch is None or not self._watch.is_alive():
            self._watch = threading.Thread(target=self._watching, name="studio-watch", daemon=True)
            self._watch.start()
        self.check_bus(slot)
        self._count("captureRecordings")
        return {"tap": t["id"], "listen_only": bool(listen_only)}

    def _attach(self, slot: int, rec: Recorder) -> None:
        if slot == 1:
            self.bus.add_tap(rec.consume)
        elif self.second and self.second["logger"]:
            self.second["logger"].add_tap(rec.consume)

    def _open_second(self, wanted: dict) -> None:
        iface = create_interface(wanted["hw"], wanted["channel"], bitrate=wanted["bitrate"], listen_only=wanted["listen_only"])
        logger = CanLogger(iface)
        logger.start()
        self.second = {"iface": iface, "logger": logger, "wanted": wanted}

    def _close_second(self) -> None:
        two, self.second = self.second, None
        if two and two["logger"]:
            two["logger"].stop()
            try:
                two["iface"].close()
            except Exception:
                pass

    def _logger(self, slot: int) -> Optional[CanLogger]:
        return (self.second or {}).get("logger") if slot == 2 else self.bus.logger

    def stop_recording(self, slot: Optional[int] = None) -> None:
        with self._lock:
            self._idle()
            for k in [slot] if slot else list(self.recs):
                self._stop_rec(k)

    def _stop_rec(self, slot: int) -> None:
        rec = self.recs.pop(slot, None)
        if rec is None:
            return
        if slot == 1:
            self.bus.remove_tap(rec.consume)
        elif self.second and self.second["logger"]:
            self.second["logger"].remove_tap(rec.consume)
        rec.stop()
        self._logger_seen.pop(slot, None)
        self._lost.pop(slot, None)
        self.need().event(self.clock.now(), "record", "Recording stopped", rec.tap["id"])
        self.need().save()

    def disconnect(self, slot: int = 1) -> None:
        with self._lock:
            self._idle()
            self._stop_rec(slot)
            if slot == 2:
                self._close_second()
            else:
                self._practice(None)
                self.bus.disconnect()
                self._ours = False

    def _idle(self) -> None:
        if self.runner.running:
            raise ValueError("A test is running: finish it first")

    def check_bus(self, slot: int = 1) -> None:
        rec = self.recs.get(slot)
        if rec is None:
            raise ValueError("Connect first")
        rec.tap["check"] = {"verdict": "Checking", "level": "info", "text": "Listening to the bus", "do": ""}
        threading.Thread(target=self._bus_check, args=(slot, rec, self.need()), name="studio-buscheck", daemon=True).start()

    def _bus_check(self, slot: int, rec: Recorder, s: Session) -> None:
        """A few seconds of listening, while the recording already runs."""
        logger = self._logger(slot)
        before = {k: v.count for k, v in list(rec.live.items())}
        e0 = logger.error_frames if logger else 0
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < buscheck.SECONDS:
            time.sleep(0.25)
            if self.recs.get(slot) is not rec:
                return
        logger = self._logger(slot)
        counts = {k: v.count - before.get(k, 0) for k, v in list(rec.live.items())}
        res = buscheck.judge(seconds=time.perf_counter() - t0, counts={k: n for k, n in counts.items() if n > 0},
                             errors=(logger.error_frames - e0) if logger else 0,
                             read_error=(logger.read_error or "") if logger else "", bitrate=rec.tap["bitrate"],
                             listen_only=rec.tap["listen_only"])
        rec.tap["check"] = res
        s.event(self.clock.now(), "check", f"Bus check: {res['verdict']}. {res['text']}", rec.tap["id"])
        s.save()

    def find_bitrate(self, hw: str, channel: str) -> dict:
        """Listen at each usual bitrate. Only for adapters that can listen without taking part:
        a wrong bitrate on an adapter that acknowledges disturbs the car's bus."""
        if not can_listen_only(hw):
            raise ValueError("This adapter cannot listen without taking part, and a wrong bitrate would disturb the bus")
        with self._lock:
            self._idle()
            if 1 in self.recs:
                raise ValueError("Stop the recording first")
            if self.bus.connected:
                self.bus.disconnect()
            tried: list[dict] = []
            for rate in buscheck.BITRATES:
                try:
                    iface = create_interface(hw, channel, bitrate=rate, listen_only=True)
                except Exception as exc:
                    if rate == buscheck.BITRATES[0]:
                        raise ValueError(f"The adapter did not open: {exc}")
                    continue                                   # this adapter does not know this bitrate
                frames = errors = 0
                try:
                    end = time.perf_counter() + 1.0
                    while time.perf_counter() < end:
                        m = iface.recv(0.1)
                        if m is not None:
                            bad = getattr(m, "is_error_frame", False)
                            errors, frames = errors + bad, frames + (not bad)
                finally:
                    iface.close()
                tried.append({"bitrate": rate, "frames": frames, "errors": errors})
                if frames > 50 and not errors:
                    break
            return {"bitrate": buscheck.best_bitrate(tried), "tried": tried}

    # ----- watching over the recording -------------------------------------
    def _watching(self) -> None:
        _stay_awake(True)
        turn = 0
        try:
            while self.recs:
                time.sleep(1.0)
                turn += 1
                try:
                    for slot in list(self.recs):
                        self._watch_adapter(slot)
                    if turn % 5 == 0:
                        self._learn()
                    if turn % 30 == 1:
                        self._watch_disk()
                except Exception:
                    _log.exception("studio watch")
        finally:
            _stay_awake(False)

    def _watch_adapter(self, slot: int) -> None:
        rec, s = self.recs.get(slot), self.session
        if rec is None or s is None or self._reopening:
            return
        logger = self._logger(slot)
        if logger is not self._logger_seen.get(slot):          # opened again, here or in another view
            self._logger_seen[slot] = logger
            rec.map.reset()
            self._attach(slot, rec)
        bad = (logger.read_error or "") if logger else "it was disconnected"
        now = self.clock.now()
        if not bad:
            if slot in self._lost:
                s.event(now, "adapter", f"The adapter is back after {now - self._lost.pop(slot):.0f} s", rec.tap["id"])
            return
        if slot not in self._lost:
            self._lost[slot], self._retry[slot] = now, now + 2.0
            s.event(now, "adapter", f"The adapter was lost: {bad}", rec.tap["id"])
            return
        if now < self._retry[slot]:
            return
        self._retry[slot] = now + 3.0
        if slot == 1:
            self.bus.recover(reopen=True)                      # never a bus the person disconnected
        elif self.second:
            wanted = self.second["wanted"]
            self._close_second()
            try:
                self._open_second(wanted)
            except Exception:
                self.second = {"iface": None, "logger": None, "wanted": wanted}

    def _learn(self) -> None:
        """What the car says about itself: its VIN, and whether the OEM database knows its bus."""
        s = self.session
        for rec in list(self.recs.values()):
            if s is None:
                return
            live = {check.key_text(*k): v for k, v in list(rec.live.items())}
            for hit in vinfind.find({k: list(v.seen) for k, v in live.items() if v.count > 3}):
                self._add_vin(hit["vin"], hit["ids"], "The car says its VIN", rec.tap["id"])
            seen = (s.data.get("match") or {}).get("ids", 0)
            if len(live) >= 8 and len(live) > seen * 1.1:
                best = self.oem.identify_from_signature(_signature(live), top=1, min_score=0.6)
                s.data["match"] = {"ids": len(live)}
                if best:
                    s.data["match"].update(profile_id=best[0]["profile_id"], score=best[0]["score"],
                                           name=f"{best[0]['oem']} {best[0]['name']}")
                s.save()

    def _add_vin(self, vin: str, ids: list[str], text: str, tap: str = "") -> None:
        s = self.need()
        old = next((v for v in s.data["vins"] if v["vin"] == vin), None)
        if old:
            if set(ids) - set(old["ids"]):
                old["ids"] = sorted(set(old["ids"]) | set(ids))
                s.save()
            return
        s.data["vins"].append({"vin": vin, "ids": ids, "maker": vinfind.maker(vin)})
        if not s.vehicle.get("vin"):
            s.vehicle["vin"] = vin
        s.event(self.clock.now(), "vin", f"{text}: {vin}", tap)
        s.save()

    def _watch_disk(self) -> None:
        s = self.session
        if s is None or self._warned_disk:
            return
        free = shutil.disk_usage(s.folder).free
        if free < _LOW_DISK:
            self._warned_disk = True
            s.event(self.clock.now(), "warning", f"Only {free / 1024 ** 3:.1f} GB left on this disk")

    def known(self) -> list[dict]:
        """Earlier sessions of this car or model. Worked out again only when something about it changed."""
        s = self.session
        if s is None:
            return []
        ids = {i for t in s.data["taps"] for i in t.get("ids") or []}
        sign = (s.id, s.vehicle.get("vin"), s.vehicle.get("registration"), len(s.data["vins"]), len(ids))
        if sign != self._known_for:
            self._known_for = sign
            self._known = self.repo.known(s.id, s.vehicle, [v["vin"] for v in s.data["vins"]], ids)
        return self._known

    def _profile(self) -> Optional[dict]:
        pid = ((self.session.data.get("match") or {}) if self.session else {}).get("profile_id")
        if not pid:
            return None
        if self._profile_hit[0] != pid:
            self._profile_hit = (pid, self.oem.profile_signals(pid))
        return self._profile_hit[1]

    # ----- tests -----------------------------------------------------------
    def taps_now(self) -> list[str]:
        return [self.recs[k].tap["id"] for k in sorted(self.recs)]

    def start_test(self, test_id: str, pace: str = "normal") -> dict:
        with self._lock:
            s = self.need()
            test = catalogue.find(s.plan(), test_id)
            self._idle()
            if not self.recs:
                raise ValueError("Connect to the bus first: a test needs the recording")
            if self._lost:
                raise ValueError("The adapter is not connected")
            work = None
            if test["kind"] == "request":
                if not s.data["requests"].get("allowed"):
                    raise ValueError("This session may not send on the bus")
                if 1 not in self.recs:
                    raise ValueError("Questions go through the first adapter: connect it")
                work = lambda say, stop, t=test: self._ask(t, say, stop)
            n = s.next_number()
            self.last = None
            self.runner.start(test, number=n, paths=s.test_files(n, test, self.taps_now()), pace=pace, work=work)
            self._count("captureTests")
            return {"n": n}

    def _test_event(self, kind: str, text: str) -> None:
        if self.session:
            self.session.event(self.clock.now(), kind, text)

    def _test_done(self, r: dict) -> None:
        """Judge the test on every bus that was recorded. Runs in the runner's thread."""
        s = self.session
        if s is None:
            return
        test, ended = r["test"], r["ended"]
        files = {t: os.path.basename(p) for t, p in r["paths"].items() if os.path.exists(p)}
        a = {"n": r["n"], "test": test["id"], "title": test["title"], "group": test.get("group", ""), "kind": test["kind"],
             "signal": test.get("signal", ""), "t0": r["t0"], "t1": r["t1"], "taps": list(r["paths"]), "files": files,
             "steps": r["done"], "asked": catalogue.asked(test), "results": {}, "note": "",
             "spec": {k: test[k] for k in ("id", "kind", "states", "cycles", "unit") if k in test}}
        if ended == "stop" and test["kind"] == "switch":
            a["asked"] = r["cycles"]
        early = ended == "stop" and (test["kind"] == "request" or test["kind"] == "switch" and a["asked"] < 2
                                     or test["kind"] in ("states", "level") and len(r["done"]) < 4)
        compare = False
        if ended in ("cancel", "error") or early:
            a.update(state="stopped", text="Cancelled" if ended == "cancel" else r.get("error") or "Stopped too early to say anything")
        elif test["kind"] == "request":
            compare = self._request_result(a, r["extra"])
        else:
            for t, tr in r["trackers"].items():
                if tr:
                    a["results"][t] = check.evaluate(test, tr, r["steps"].get(t, []), a["asked"], s.others(test["id"], t))
            self._sum_up(a)
            if ended == "stop":
                a["text"] = "Stopped early" if a["text"] == "Recorded" else f"{a['text']}. Stopped early"
            if self._lost:
                a.update(state="check", text="The adapter was lost during this test")
        s.add_attempt(a, {t: tr.activity() for t, tr in r["trackers"].items() if tr})
        s.event(self.clock.now(), "result", f"{a['title']}: {a['text']}")
        self._set_last(a)
        if compare:
            self._background("Comparing with the car's answers", lambda: self._compare(a, r["extra"]["series"]))

    def _set_last(self, a: dict) -> None:
        self.last = {"n": a["n"], "test": a["test"], "title": a["title"], "state": a["state"], "text": a["text"]}

    @staticmethod
    def _sum_up(a: dict) -> None:
        """One line for a test that may have run on two buses: the best of them."""
        best = max(a["results"].values(), key=lambda r: _RANK.get(r["verdict"], 0), default=None)
        a.update(state=best["verdict"], text=best["text"]) if best else a.update(state="check", text="Nothing was recorded")

    def recheck(self, n: int) -> dict:
        """Judge a test again from its file: with more tests done, more of the by-standers are known."""
        s = self.need()
        a = s.attempt(n)
        if a["state"] in ("skipped", "stopped") or a["kind"] == "request":
            return a
        for t, f in a.get("files", {}).items():
            path = s.inside("tests", s.tap_folder(t), f)
            if os.path.exists(path):
                steps = [check.Step(d["kind"], d["state"], d["t0"], d["t1"]) for d in a["steps"]]
                tr = check.track_file(path, steps)
                a["results"][t] = check.evaluate(a["spec"], tr, steps, a["asked"], s.others(a["test"], t))
        a["pick"] = {}
        if a["state"] not in ("kept", "absent"):
            self._sum_up(a)
        s.save()
        return a

    def recheck_all(self) -> None:
        s = self.need()
        todo = [a["n"] for a in s.data["tests"]
                if not a.get("replaced") and a.get("files") and a["kind"] in ("switch", "states", "level")]
        if not todo:
            raise ValueError("No tests to check yet")

        def work():
            for i, n in enumerate(todo, start=1):
                if self.session is not s:
                    return
                self.job["text"] = f"Checking test {i} of {len(todo)} again"
                self.recheck(n)
        self._background("Checking all tests again", work)

    def _background(self, text: str, work: Callable[[], None]) -> None:
        if self.job and self.job["running"]:
            raise ValueError(f"{self.job['text']}: wait for it to finish")
        self.job = job = {"running": True, "text": text, "error": ""}

        def run():
            try:
                work()
            except Exception as exc:
                _log.exception("studio job: %s", text)
                job["error"] = str(exc)
            finally:
                job["running"] = False
                if self.session:
                    self.session.rev += 1
        threading.Thread(target=run, name="studio-job", daemon=True).start()

    def mark_attempt(self, n: int, what: str, text: str = "") -> None:
        """What the person says about a result: keep it, it was really done, or take it back."""
        s = self.need()
        a = s.attempt(n)
        said = {"keep": "kept as it is", "absent": "not on this bus", "again": "to be done again"}
        if what == "keep":
            a["state"] = "kept"
        elif what == "absent":
            a.update(state="absent", text="Really done, and nothing on this bus followed")
        elif what == "again":
            a["replaced"] = True
        elif what == "note":
            a["note"] = " ".join(text.split())[:300]
        else:
            raise ValueError("Unknown action")
        if what in said:
            s.event(self.clock.now(), "result", f"{a['title']}: {said[what]}")
        if self.last and self.last["n"] == n:
            if what == "again":
                self.last = None
            else:
                self._set_last(a)
        s.save()

    def skip(self, test_id: str, reason: str) -> None:
        s = self.need()
        test = catalogue.find(s.plan(), test_id)
        reason = " ".join((reason or "").split())[:120]
        if not reason:
            raise ValueError("Say why")
        now = self.clock.now()
        s.add_attempt({"n": s.next_number(), "test": test_id, "title": test["title"], "group": test["group"], "kind": test["kind"],
                       "state": "skipped", "reason": reason, "text": reason, "taps": self.taps_now(), "t0": now, "t1": now,
                       "files": {}, "results": {}, "steps": []})
        s.event(now, "result", f"{test['title']}: skipped, {reason[:1].lower()}{reason[1:]}")

    def mark(self, text: str = "") -> None:
        """Something happened now. The sentence can be written later; the moment cannot."""
        text = " ".join((text or "").split())[:300]
        self.need().event(self.clock.now(), "note" if text else "mark", text or "Mark")

    def add_test(self, data: dict) -> str:
        s = self.need()
        taken = {t["id"] for g in catalogue.load()["groups"] for t in g["tests"]} | {t["id"] for t in s.data["custom"]}
        t = catalogue.custom_test(data, taken)
        s.data["custom"].append(t)
        s.save()
        return t["id"]

    def remove_test(self, test_id: str) -> None:
        s = self.need()
        s.data["custom"] = [t for t in s.data["custom"] if t["id"] != test_id]
        s.save()

    # ----- asking the car --------------------------------------------------
    @contextmanager
    def _sending(self):
        """The main adapter in normal mode, for as long as it takes to ask. Then back to listening."""
        wanted = self.bus.wanted()
        rec, s = self.recs.get(1), self.need()
        if not wanted or rec is None:
            raise RuntimeError("Not connected")
        quiet = bool((self.bus.conn or {}).get("listen_only"))
        asker = requests.Asker(self.bus.send)

        def reopen(listen_only: bool) -> None:
            self._reopening = True
            try:
                self.bus.connect(**{**wanted, "listen_only": listen_only})
                self._logger_seen[1] = self.bus.logger
                rec.map.reset()
            finally:
                self._reopening = False
        if quiet:
            reopen(False)
            time.sleep(0.3)
        self.bus.add_tap(asker.consume)
        s.event(self.clock.now(), "send", "Questions are sent on the bus from here", rec.tap["id"])
        try:
            yield asker
        finally:
            self.bus.remove_tap(asker.consume)
            if quiet:
                try:
                    reopen(True)
                except Exception as exc:
                    s.event(self.clock.now(), "adapter", f"The adapter did not open again: {exc}", rec.tap["id"])
            s.event(self.clock.now(), "send", "No more questions", rec.tap["id"])

    def _ask(self, test: dict, say, stop) -> dict:
        try:
            with self._sending() as asker:
                if test["request"] == "poll":
                    return {"series": requests.poll(asker, test.get("seconds", 60), self.clock.now, say, stop)}
                return {"asked": requests.snapshot(asker, say, stop)}
        except requests.NoAnswer as exc:
            return {"none": str(exc)}

    def _request_result(self, a: dict, extra: dict) -> bool:
        """Puts the answers into the attempt. True: there are series to compare with the bus."""
        if extra.get("none") is not None:
            text = extra["none"] or "The car did not answer"
            a.update(state="check", text=text[:1].upper() + text[1:])
            return False
        if "asked" in extra:
            x = a["asked_values"] = extra["asked"]
            if x["vin"]:
                self._add_vin(x["vin"], x["vin_ids"], "The car answered with its VIN")
            codes = len(x["codes"])
            a.update(state="recorded", text=f"Answered with {'the VIN' if x['vin'] else 'no VIN'}, {len(x['values'])} live values and "
                                            f"{codes} trouble code{'' if codes == 1 else 's'}")
            return False
        series = extra.get("series") or {}
        moved = [k for k, (_, v) in series.items() if len(v) >= 5 and max(v) > min(v)]
        a.update(state="recorded" if moved else "check",
                 text=f"{len(series)} values followed" if moved else "The car answered, but nothing changed")
        return bool(moved)

    def _compare(self, a: dict, series: dict) -> None:
        """Which broadcast signals move with the car's own answers (OBD correlation)."""
        from ..dashboard import OBD_PIDS
        from ..re_engines.correlate import correlate_windows
        s = self.need()
        units = {name: unit for name, unit, _ in OBD_PIDS.values()}
        tap = a["taps"][0]
        path = s.inside("tests", s.tap_folder(tap), a["files"][tap])
        # through logstore: only there does a .trc carry the session clock, which the answers are timed by
        st, frames = logstore.load(path, use_cache=False), {}
        for i in range(len(st)):
            if not st.flags[i] & 2:
                f = frames.setdefault((int(st.ids[i]), bool(st.flags[i] & 1)), {"timestamps": [], "payloads": []})
                f["timestamps"].append(st.t[i])
                f["payloads"].append(st.payload(i))
        frames = {k: v for k, v in frames.items() if len(set(v["payloads"])) >= 8}
        truth = {k: v for k, v in series.items() if len(v[1]) >= 5 and max(v[1]) > min(v[1])}
        best: dict[str, list] = {}
        for h in correlate_windows(frames, truth, widths=(8, 16), step=8):
            best.setdefault(h["label"], []).append(h)
        answers = []
        for label, hits in best.items():
            top = max(abs(h["r"]) for h in hits)             # a car repeats its rpm in other frames, as closely
            for h in [h for h in hits if abs(h["r"]) >= top - 0.01][:3]:
                pays = [p for p in frames[(h["id"], h["ext"])]["payloads"] if len(p) * 8 >= h["start_bit"] + h["length"]]
                start, length, order, scale, offset = values.trim(pays, h["start_bit"], h["length"], h["byte_order"], h["scale"], h["offset"])
                scale, offset = values.usual(scale, offset, [values.read(p, start, length, order) for p in pays])
                answers.append({"id": h["id"], "ext": h["ext"], "id_hex": h["id_hex"], "start": start, "length": length,
                                "byte": start // 8, "bit": 7 - start % 8, "size": len(pays[0]), "order": order,
                                "kind": "follows", "label": findings.camel(label), "r": h["r"], "scale": scale, "offset": offset,
                                "unit": units.get(label, ""), "values": {}, "also": []})
        for x in answers:                                      # two answers that moved together fit the same place
            near = {y["label"]: y["r"] for y in answers if y["label"] != x["label"] and y["id_hex"] == x["id_hex"]
                    and y["start"] < x["start"] + x["length"] and x["start"] < y["start"] + y["length"]}
            rival = max(near, key=lambda k: abs(near[k]), default="")
            if rival and abs(near[rival]) > abs(x["r"]) - 0.01:
                x["rival"] = rival
        answers.sort(key=lambda x: (bool(x.get("rival")), -abs(x["r"])))
        text = f"{len(best)} of {len(truth)} values found on the bus"
        a["results"] = {tap: {"verdict": "recorded", "seen": len(best), "asked": len(truth), "answers": answers, "text": text}}
        a["text"] = text
        if self.last and self.last["n"] == a["n"]:
            self._set_last(a)
        s.save()

    # ----- readings and photos ---------------------------------------------
    def begin_reading(self) -> str:
        """The moment the person looks at the cluster. What every ID says is kept now; typing the
        numbers may take a minute."""
        self.need()
        now = self.clock.now()
        key = f"{now:.3f}"
        self._held = {key: {"t": now, "payloads": {r.tap["id"]: r.payloads() for r in self.recs.values() if not r.silent}}}
        return key

    def save_reading(self, key: str, vals: dict, source: str = "", note: str = "", extra: Optional[list] = None) -> dict:
        s = self.need()
        known = {r[0]: r for r in catalogue.READINGS}
        rows = []
        for k, text in (vals or {}).items():
            text = str(text if text is not None else "").strip().replace(",", ".")
            if not text or k not in known or k == "other":
                continue
            try:
                float(text)
            except ValueError:
                raise ValueError(f"{known[k][1]} must be a number")
            rows.append({"key": k, "label": known[k][1], "value": text, "unit": known[k][2]})
        for x in extra or []:
            label, text = " ".join(str(x.get("label") or "").split())[:40], str(x.get("value") or "").strip()[:40]
            if label and text:
                rows.append({"key": "other", "label": label, "value": text, "unit": str(x.get("unit") or "").strip()[:10]})
        if not rows:
            raise ValueError("Type at least one number")
        held = self._held.pop(key, None) or {"t": self.clock.now(), "payloads": {}}
        r = s.add_reading({"t": held["t"], "values": rows, "source": source.strip()[:40], "note": note.strip()[:200],
                           "bus": bool(held["payloads"])}, held["payloads"])
        s.event(held["t"], "reading", ", ".join(f"{v['label']} {v['value']} {v['unit']}".strip() for v in rows))
        return r

    def add_photo(self, slot: str, data: bytes, label: str = "", note: str = "") -> dict:
        s = self.need()
        ext = photos.kind(data)
        if ext is None:
            raise ValueError("This is not a photo (JPG, PNG, WebP or HEIC)")
        names = {p[0]: p[1] for p in catalogue.PHOTOS}
        slot = slot if slot in names else "other"
        p = s.add_photo(slot, label.strip()[:40] or names[slot], data, ext, self.clock.now(), photos.taken(data), note.strip()[:200])
        s.event(p["t"], "photo", p["label"])
        self._count("capturePhotos")
        return p

    # ----- what was found, and where it goes -------------------------------
    def findings(self) -> list[dict]:
        return findings.collect(self.need(), self._profile())

    def set_finding(self, key: str, *, name: Optional[str] = None, out: Optional[bool] = None, pick: Optional[int] = None) -> None:
        s = self.need()
        if pick is not None:
            test, tap = key.split("|")[:2]
            for a in s.data["tests"]:
                if a["test"] == test and not a.get("replaced") and tap in (a.get("results") or {}):
                    a.setdefault("pick", {})[tap] = max(0, int(pick))
        f = s.data["findings"].setdefault(key, {})
        if name is not None:
            f["name"] = "".join(c for c in name if c.isalnum() or c == "_")[:32]
        if out is not None:
            f["out"] = bool(out)
        s.save()

    def dbc(self, grades: str = "AB") -> tuple[str, list[str]]:
        return findings.dbc(self.need(), self.findings(), grades)

    def save_profile(self) -> dict:
        """The findings as a vehicle of the OEM database, so the next car of this model is recognised."""
        s = self.need()
        text, left = self.dbc()
        v = s.vehicle
        fuel = catalogue.FUELS.get(v.get("fuel", ""), ("",))[0]
        live = {check.key_text(*k): x for r in self.recs.values() for k, x in list(r.live.items())}
        if live:
            sig = _signature(live)
        else:
            sig = fingerprint_from_id_stats([{"id": int(i, 16), "ext": len(i) > 3, "dlc": 8, "period_ms": 0}
                                             for i in sorted({i for t in s.data["taps"] for i in t.get("ids") or []})])
        name = " ".join(x for x in (v.get("model"), v.get("variant"), v.get("year"), fuel) if x)
        pid = self.oem.add_profile(v["make"], name, model=v["model"], dbc=text, signature=sig, status="draft")
        s.event(self.clock.now(), "session", f"Saved in the OEM database as {v['make']} {name}")
        return {"profile_id": pid, "name": f"{v['make']} {name}", "left": left}

    def _session(self, sid: Optional[str]) -> Session:
        """The open session, or a finished one from the list: to replay a car nobody has to open it."""
        if not sid or self.session and self.session.id == sid:
            return self.need()
        return Session.open(self.repo.find(sid))

    def files(self, what: str, tap: Optional[str] = None, sid: Optional[str] = None) -> tuple[dict, list[dict]]:
        """The trace files of one connection: the whole recording, or the tests. → (tap, files)"""
        s = self._session(sid)
        frames = {t["id"]: sum(p["frames"] for p in s.data["parts"] if p["tap"] == t["id"]) for t in s.data["taps"]}
        if not any(p for p in s.data["parts"]):
            raise ValueError("Nothing is recorded yet")
        t = s.tap(tap) if tap else max(s.data["taps"], key=lambda t: frames[t["id"]])
        items = []
        if what == "recording":
            for p in s.data["parts"]:
                if p["tap"] == t["id"] and p["t1"]:
                    items.append({"path": s.path("recordings", t["folder"], p["file"]), "label": p["file"][:-4]})
        else:
            for a in s.data["tests"]:
                if not a.get("replaced") and a["state"] not in ("stopped", "skipped") and t["id"] in a.get("files", {}):
                    items.append({"path": s.path("tests", t["folder"], a["files"][t["id"]]), "label": a["title"]})
        items = [i for i in items if os.path.exists(i["path"])]
        if not items:
            raise ValueError("No finished file yet: stop the recording first" if what == "recording" else "No tests recorded yet")
        return t, items

    def scenario(self, what: str, tap: Optional[str] = None, sid: Optional[str] = None) -> str:
        """A TX replay scenario from a session: the car again, on the bench."""
        s = self._session(sid)
        t, files = self.files(what, tap, sid)
        items = [txproject.TxItem(path=f["path"], label=f["label"], baud=t.get("bitrate"),
                                  gap_before_ms=0.0 if i == 0 else "auto" if what == "recording" else 1000.0)
                 for i, f in enumerate(files)]
        name = f"{s.title()} {s.id}" + (" tests" if what == "tests" else "")
        txproject.save(self.storage, name, items)
        return name

    # ----- for the page and the phone --------------------------------------
    def makes(self) -> list[str]:
        """What the form offers: the makes we know, the OEM database's, and every one somebody added. An
        added make needs no list of its own: it is in the session it was added for."""
        out = {m.lower(): m for m in _MAKES}
        for m in (p["oem"] for p in self.oem.list_profiles()):
            if m and not m.lower().startswith(("sim", "ucando", "demo", "generic")):
                out.setdefault(m.lower(), m)
        for r in self.repo.sessions():                        # the newest first: a corrected spelling wins
            if r["make"]:
                out.setdefault(r["make"].lower(), r["make"])
        return sorted(out.values(), key=str.lower)

    @staticmethod
    def _spelled(v: dict) -> dict:
        """"tata" is Tata: one make is one folder and one name. A make we do not know stays as it was typed."""
        v["make"] = next((m for m in _MAKES if m.lower() == v.get("make", "").lower()), v.get("make", ""))
        return v

    def options(self) -> dict:
        return {
            "fuels": [{"key": k, "label": v[0]} for k, v in catalogue.FUELS.items()],
            "gearboxes": [{"key": k, "label": v[0], "gears": v[2]} for k, v in catalogue.GEARBOXES.items()],
            "bodies": [{"key": k, "label": v[0]} for k, v in catalogue.BODIES.items()],
            "keys": [{"key": k, "label": v[0]} for k, v in catalogue.KEYS.items()],
            "equipment": [{"key": k, "label": label, "on": on} for k, label, on in catalogue.EQUIPMENT],
            "sets": [{"key": k, "label": catalogue.SET_LABEL[k]} for k in catalogue.SETS],
            "reasons": list(SKIP_REASONS), "person": self.config.get("capture_person") or "",
            "makes": self.makes(), "needed": list(NEEDED),
        }

    def state(self) -> dict:
        s = self.session
        if s is None:
            return {"open": False, "rev": 0}
        caps, taps, d = s.capabilities(), self.taps_now(), s.data
        rev, vin = s.rev, s.vehicle.get("vin", "")
        return {
            "open": True, "rev": rev, "id": s.id, "title": s.title(), "folder": s.folder, "vehicle": s.vehicle, "people": d["session"],
            "vin": {"ok": is_valid_format(vin) if vin else None, "maker": vinfind.maker(vin) if vin else "", "heard": [v["vin"] for v in d["vins"]]},
            "requests": d["requests"], "set": d.get("set", "quick"), "taps": d["taps"], "recorded": s.recorded(),
            "plan": s.plan(), "states": s.states(taps),
            "tests": d["tests"], "progress": s.progress(taps), "missing": s.missing(taps), "photos": d["photos"],
            "photo_slots": [{"key": k, "label": label, "need": bool(must)} for k, label, must, _ in catalogue.for_vehicle(catalogue.PHOTOS, caps)],
            "readings": d["readings"], "reading_fields": [{"key": k, "label": label, "unit": unit} for k, label, unit, _ in
                                                           catalogue.for_vehicle(catalogue.READINGS, caps) if k != "other"],
            "match": d.get("match"), "known": self.known(), "events": s.events(120),
        }

    def live(self) -> dict:
        """What changes several times a second. Small: the page asks four times a second."""
        s = self.session
        out = {"open": s is not None, "rev": s.rev if s else 0, "test": self.runner.status(), "last": self.last, "slots": [],
               "job": self.job if self.job and (self.job["running"] or self.job["error"]) else None,
               "bus": {"connected": self.bus.connected, "conn": self.bus.conn}}
        for k in sorted(self.recs):
            rec = self.recs.get(k)
            if rec is None:
                continue
            logger = self._logger(k)
            out["slots"].append({"slot": k, **rec.status(), "name": rec.tap["name"], "adapter": rec.tap.get("adapter", ""),
                                 "bitrate": rec.tap.get("bitrate"), "listen_only": self._quiet(k), "lost": k in self._lost,
                                 "errors": logger.error_frames if logger else 0, "check": rec.tap.get("check")})
        if self.phone:
            out["phone"] = self.phone.status()
        return out

    def _quiet(self, slot: int) -> bool:
        if slot == 2:
            return bool(self.second and self.second["iface"] and self.second["iface"].listen_only)
        return bool((self.bus.conn or {}).get("listen_only"))

    def badge(self) -> Optional[dict]:
        """For the banner, in every view: a recording that goes on is never out of sight."""
        s = self.session
        if s is None or not self.recs:
            return None
        return {"title": s.title(), "lost": bool(self._lost), "test": self.runner.status().get("title", "") if self.runner.running else ""}

    def interrupts(self) -> list[str]:
        """What a restart would stop, in words (the updater asks)."""
        if self.runner.running:
            return ["A Capture studio test is running: it is cancelled"]
        return ["Capture studio is recording: the recording is saved and stops"] if self.recs else []


def _signature(live: dict) -> dict:
    return fingerprint_from_id_stats([{"id": int(k, 16), "ext": len(k) > 3, "dlc": v.size, "period_ms": v.period * 1000}
                                      for k, v in live.items()])


def _stay_awake(on: bool) -> None:
    """A laptop that goes to sleep in the middle of a drive loses the drive."""
    if sys.platform != "win32":
        return
    try:
        # continuous | system required | display required
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | (0x00000003 if on else 0))
    except Exception:
        pass
