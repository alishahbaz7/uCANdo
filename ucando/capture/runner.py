"""Runs one test: says what to do, counts the time, notes what the bus said after each step.

The timing lives here, in the server, not in the page: closing the browser, a phone that sleeps or
a slow screen must not stretch or lose a test that someone is doing at the tailgate.

The end of every step is when the bus is read ("what does every ID say now?"). The person has had
the whole step to act, so the value at its end is the answer to the instruction.
"""

from __future__ import annotations

import logging
import threading
from typing import Callable, Optional

from . import catalogue
from .check import Step

_log = logging.getLogger("ucando.capture")

#: The state of a level is steady in the last second of its step.
_PLATEAU_S = 1.0


class Runner:
    """One test at a time. *clock* is the session clock, *recorders* returns the ones recording."""

    def __init__(self, clock, recorders: Callable[[], list], on_done: Callable[[dict], None],
                 on_event: Callable[[str, str], None] = lambda kind, text: None):
        self._clock = clock
        self._recorders = recorders
        self._on_done = on_done
        self._on_event = on_event
        self._lock = threading.RLock()
        self._thread: Optional[threading.Thread] = None
        self._go = threading.Event()
        self._tap = False
        self._end: Optional[str] = None            # "stop" | "cancel"
        self.seq = 0                               # goes up with every prompt: the page speaks once per number
        self._st: dict = {"running": False}

    # ----- what the page may do --------------------------------------------
    @property
    def running(self) -> bool:
        return bool(self._st.get("running"))

    def start(self, test: dict, *, number: int, paths: dict, pace: str = "normal",
              work: Optional[Callable] = None) -> None:
        """*paths*: tap id -> the file for this test. *work* replaces the waiting for a test the tool
        does by itself (asking the car)."""
        with self._lock:
            if self.running:
                raise RuntimeError("A test is already running")
            phases = catalogue.script(test, pace)
            self._go.clear()
            self._tap, self._end = False, None
            self._st = {"running": True, "test": test["id"], "title": test["title"], "kind": test["kind"], "n": number,
                        "phases": len(phases), "cycles": test.get("cycles") or max((p.get("cycle", 0) for p in phases), default=0),
                        "total_s": sum(p["s"] for p in phases), "stage": "run", "t0": self._clock.now()}
            self._thread = threading.Thread(target=self._run, args=(test, phases, number, paths, work),
                                            name="studio-test", daemon=True)
            self._thread.start()

    def tap(self) -> None:
        """"Done": the person did what the step asked for."""
        with self._lock:
            if self.running and self._st.get("wait"):
                self._tap = True
                self._go.set()

    def stop(self) -> None:
        """Finish now and judge what was done so far."""
        self._finish("stop")

    def cancel(self) -> None:
        """Forget this attempt. Its file stays, marked as replaced."""
        self._finish("cancel")

    def _finish(self, how: str) -> None:
        with self._lock:
            if self.running and self._end is None:
                self._end = how
                self._go.set()

    def wait(self, timeout: float = 10.0) -> bool:
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout)
            return not t.is_alive()
        return True

    def status(self) -> dict:
        with self._lock:
            st = dict(self._st)
            if st.get("running"):
                now = self._clock.now()
                if st.get("wait") or st.get("until"):
                    st["left"] = None
                else:
                    st["left"] = max(0.0, round(st.get("due", now) - now, 1))
                st["elapsed"] = round(now - st["t0"], 1)
            st["seq"] = self.seq
            return st

    # ----- the test itself -------------------------------------------------
    def _run(self, test: dict, phases: list[dict], number: int, paths: dict, work) -> None:
        recs = {r.tap["id"]: r for r in self._recorders()}
        t0 = self._clock.now()
        steps: dict[str, list[Step]] = {k: [] for k in recs}
        done: list[dict] = []
        note = {}
        try:
            for k, r in recs.items():
                if k in paths:
                    r.begin_cut(paths[k])
            self._on_event("start", f"{test['title']}: start")
            for i, p in enumerate(phases):
                if self._end:
                    break
                a = self._clock.now()
                self._say(i, p, phases[i + 1]["say"] if i + 1 < len(phases) else "")
                if p["kind"] == "request" and work:
                    note = work(self._progress, lambda: self._end is not None) or {}
                else:
                    if p["tap"]:
                        self._wait_tap()
                        if not self._end:
                            self._on_event("done", f"{test['title']}: {p['say']}")
                    if p["until"] == "silent" and not self._end:
                        self._wait_silent(recs.values(), p["s"])
                    elif not self._end:
                        self._hold(p["s"])
                if self._end and p["kind"] in ("act", "request"):
                    break                              # a step cut short says nothing
                b = self._clock.now()
                done.append({"kind": p["kind"], "state": p["state"], "say": p["say"], "t0": a, "t1": b})
                for k, r in recs.items():
                    tr = r.tracker
                    if tr is not None:
                        steps[k].append(Step(p["kind"], p["state"], a, b, tr.tail(b - _PLATEAU_S)))
            with self._lock:
                self._st.update(stage="check", wait=False, until="", say="Checking", next="")
                self.seq += 1
            trackers = {k: r.end_cut() for k, r in recs.items()}
            cycles = max((p.get("cycle", 0) for p, d in zip(phases, done) if d["state"] == 0 and d["kind"] == "act"),
                         default=0) if test["kind"] == "switch" else 0
            self._on_event("end", f"{test['title']}: " + ("cancelled" if self._end == "cancel" else
                                                          "stopped" if self._end else "end"))
            self._on_done({"test": test, "n": number, "t0": t0, "t1": self._clock.now(), "steps": steps, "done": done,
                           "trackers": trackers, "paths": paths, "ended": self._end or "complete", "cycles": cycles,
                           "extra": note})
        except Exception as exc:
            _log.exception("test %s failed", test.get("id"))
            for r in recs.values():
                r.end_cut(0.5)
            self._on_event("error", f"{test['title']}: {exc}")
            self._on_done({"test": test, "n": number, "t0": t0, "t1": self._clock.now(), "steps": steps, "done": done,
                           "trackers": {}, "paths": paths, "ended": "error", "cycles": 0, "extra": {},
                           "error": str(exc)})
        finally:
            with self._lock:
                self._st = {"running": False}
                self.seq += 1

    def _say(self, i: int, p: dict, then: str = "") -> None:
        now = self._clock.now()
        with self._lock:
            self._tap = False
            self._go.clear()
            if self._end:
                self._go.set()
            self._st.update(phase=i + 1, phase_kind=p["kind"], state=p["state"], say=p["say"], next=then,
                            cycle=p.get("cycle", 0), hold=p["s"],
                            wait=bool(p["tap"]), until=p["until"], due=now + p["s"])
            self.seq += 1

    def _progress(self, text: str) -> None:
        with self._lock:
            self._st["say"] = text
            self.seq += 1

    def _wait_tap(self) -> None:
        while not self._tap and not self._end:
            self._go.wait(1.0)
        with self._lock:
            self._st.update(wait=False, due=self._clock.now() + self._st.get("hold", 0))

    def _hold(self, seconds: float) -> None:
        end = self._clock.now() + seconds
        while not self._end:
            left = end - self._clock.now()
            if left <= 0:
                return
            self._go.wait(min(left / self._clock.rate, 0.5))
            if self._go.is_set() and not self._end:
                self._go.clear()

    def _wait_silent(self, recs, limit: float) -> None:
        """Until every bus is quiet, or the limit. The person may also say that it is enough."""
        with self._lock:
            self._st["wait"] = True
        end = self._clock.now() + limit
        while not self._end and not self._tap and self._clock.now() < end:
            if recs and all(r.silent for r in recs):
                return
            self._go.wait(0.5)
