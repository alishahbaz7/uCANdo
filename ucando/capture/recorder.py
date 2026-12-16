"""Records a bus from the first minute to the last, and cuts the tests out of it.

Recording and testing are two different things here. A field session's most useful moments often
fall *between* tests (a car that locks itself again after 30 s, a bus going to sleep), so the
recording never stops for a test: a test is a pair of times, and its own file is a cut.

* **One clock.** Every frame, prompt, photo and reading of a session is stamped from
  :class:`Clock`. An adapter has its own clock, with its own zero, so :class:`ClockMap` keeps the
  adapter's exact spacing and only moves where it starts.
* **The receive thread does almost nothing.** :meth:`Recorder.consume` is a bus tap: it stamps the
  frame and puts it in a queue. A writer thread puts the queue on disk five times a second, so a
  crash costs a fifth of a second and a slow disk never costs a frame.
* **PCAN-View ``.trc``**, in parts of five minutes: every tool we use opens it, and a part that was
  closed an hour ago cannot be hurt by what happens now.
"""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from datetime import datetime
from typing import Callable, Optional

from .check import Tracker, key_text

PART_S = 300.0
#: No frame for this long: the bus is asleep (or the adapter is out; the studio knows which).
SILENT_S = 2.0
_FLUSH_S = 0.2
_FSYNC_S = 5.0
_OLE_EPOCH = datetime(1899, 12, 30)
#: Distinct payloads kept per ID: enough for a VIN sent in parts, too few to fill a memory.
_SEEN = 12


class Clock:
    """Session time: seconds since 1970 by this PC, but counted by its steady counter, so a clock
    correction in the middle of a session cannot make a test end before it began.

    *rate* is 1. The tests run a whole session in seconds with a faster one."""

    def __init__(self, rate: float = 1.0):
        self.rate = rate
        self._wall = time.time()
        self._perf = time.perf_counter()

    def now(self) -> float:
        return self._wall + (time.perf_counter() - self._perf) * self.rate


class ClockMap:
    """An adapter's timestamps on the session clock.

    The adapter's *spacing* is exact and its *zero* is meaningless (PCAN counts from boot). A frame
    cannot arrive before it was sent, so the smallest arrival lag seen is the best estimate of the
    offset. It is followed slowly (two crystals drift by milliseconds an hour) and jumps only when
    the adapter's clock itself did: a reconnect, or an adapter plugged in again."""

    WINDOW_S = 5.0

    def __init__(self):
        self.offset: Optional[float] = None
        self._first = True
        self._low: Optional[float] = None
        self._until = 0.0
        self._last = 0.0
        self._ts = 0.0

    def reset(self) -> None:
        self.offset = None

    def map(self, ts: Optional[float], arrival: float) -> float:
        if not ts:
            t = arrival
        else:
            lag = arrival - ts
            if self.offset is None or lag - self.offset < -1.0 or ts < self._ts - 1.0:   # it started to count again
                self.offset, self._low, self._first = lag, lag, True
                self._until = arrival + self.WINDOW_S
            if self._low is None or lag < self._low:
                self._low = lag
            if arrival >= self._until:
                step = self._low - self.offset
                limit = 0.05 if self._first else 0.001
                if abs(step) <= 1.0:
                    step = max(-limit, min(limit, step))
                self.offset += step
                self._low, self._first = None, False
                self._until = arrival + self.WINDOW_S
            self._ts = ts
            t = ts + self.offset
        t = max(t, self._last)
        self._last = t
        return t


def _header_time(t: float) -> str:
    d = datetime.fromtimestamp(t)
    return f"{d:%d-%m-%Y %H:%M:%S}.{d.microsecond // 1000:03d}.{d.microsecond % 1000 // 100}"


class TrcWriter:
    """One PCAN-View 2.0 trace. The start time in the header is the first frame's own time, so
    files of one session line up to the millisecond however late they were opened."""

    def __init__(self, path: str, about: str = ""):
        self.path = path
        self.about = about
        self.frames = 0
        self.t0: Optional[float] = None
        self.t1: Optional[float] = None
        self._f = None

    def _open(self, t: float) -> None:
        from .. import __version__
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        # the header carries milliseconds and tenths: start the count from exactly that
        self.t0 = round(t, 4)
        days = (datetime.fromtimestamp(self.t0) - _OLE_EPOCH).total_seconds() / 86400.0
        rule = ";" + "-" * 79
        self._f = open(self.path, "w", encoding="ascii", errors="replace", newline="\r\n")
        self._f.write("\n".join([
            ";$FILEVERSION=2.0", f";$STARTTIME={days:.10f}", ";$COLUMNS=N,O,T,I,d,l,D", ";",
            f";   Start time: {_header_time(self.t0)}",
            f";   Generated by uCANdo v{__version__} Capture studio",
            f";   {self.about}", rule,
            ";   Message   Time    Type ID     Rx/Tx",
            ";   Number    Offset  |    [hex]  |  Data Length",
            ";   |         [ms]    |    |      |  |  Data [hex] ...",
            ";   |         |       |    |      |  |  |",
            ";---+-- ------+------ +- --+----- +- +- +- -- -- -- -- -- -- --", ""]))

    def write(self, row: tuple) -> None:
        t, arb, flags, data = row
        if self._f is None:
            self._open(t)
        self.frames += 1
        self.t1 = t
        ext, remote, fd, tx = flags & 1, flags & 2, flags & 4, flags & 8
        kind = "RR" if remote else "FD" if fd else "DT"
        body = "" if remote else data.hex(" ").upper()
        size = flags >> 8 if remote else len(data)
        self._f.write(f"{self.frames:7d} {max(0.0, (t - self.t0) * 1000.0):13.3f} {kind} "
                      f"{arb:08X} " if ext else
                      f"{self.frames:7d} {max(0.0, (t - self.t0) * 1000.0):13.3f} {kind}     {arb:04X} ")
        self._f.write(f"{'Tx' if tx else 'Rx'} {size}  {body}".rstrip() + "\n")

    def flush(self, hard: bool = False) -> None:
        if self._f is None:
            return
        self._f.flush()
        if hard:
            os.fsync(self._f.fileno())

    def close(self) -> None:
        if self._f is not None:
            try:
                self.flush(hard=True)
            finally:
                self._f.close()
                self._f = None


class Cut:
    """One test's own file, written while it happens."""

    def __init__(self, path: str, t0: float, about: str):
        self.t0 = t0
        self.t1: Optional[float] = None
        self.writer = TrcWriter(path, about)
        self.done = threading.Event()


class _Live:
    __slots__ = ("size", "count", "last", "t0", "t", "period", "seen")

    def __init__(self, data: bytes, t: float):
        self.size = len(data)
        self.count = 0
        self.last = data
        self.t0 = self.t = t
        self.period = 0.0
        self.seen: list[bytes] = [data]


class Recorder:
    """One connection point ("tap") being recorded.

    *on_event* receives ``(t, kind, text)`` for what the bus did by itself; *on_part* the parts as
    they open and close, so the session file always knows what is on disk."""

    def __init__(self, folder: str, tap: dict, clock: Clock, *,
                 on_event: Callable[[float, str, str], None] = lambda *a: None,
                 on_part: Callable[[dict], None] = lambda p: None,
                 about: str = ""):
        self.folder = folder
        self.tap = tap
        self.clock = clock
        self.map = ClockMap()
        self.about = about
        self.frames = 0
        self.live: dict[tuple[int, bool], _Live] = {}
        #: the test being run follows every bit; None between tests
        self.tracker: Optional[Tracker] = None
        self.error: Optional[str] = None
        self.silent = False
        self.last_t = 0.0
        self.started = clock.now()
        self._on_event, self._on_part = on_event, on_part
        self._q: deque = deque()
        self._cut: Optional[Cut] = None
        self._part: Optional[TrcWriter] = None
        self._part_info: Optional[dict] = None
        self._bytes_done = 0
        self._rate: deque = deque(maxlen=12)                 # (t, frames) twice a second
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._window: set = set()
        self._window_t = 0.0

    # ----- the bus side ----------------------------------------------------
    def consume(self, msg) -> None:
        """Bus tap. Runs in the receive thread for every frame."""
        t = self.map.map(msg.timestamp, self.clock.now())
        arb, ext = msg.arbitration_id, bool(msg.is_extended_id)
        data = bytes(msg.data)
        flags = int(ext)
        if msg.is_remote_frame:
            flags |= 2 | (msg.dlc << 8)
        if getattr(msg, "is_fd", False):
            flags |= 4
        if not getattr(msg, "is_rx", True):
            flags |= 8
        self._q.append((t, arb, flags, data))
        self.frames += 1
        self.last_t = t
        if flags & 2:
            return
        s = self.live.get((arb, ext))
        if s is None:
            s = self.live[(arb, ext)] = _Live(data, t)
        else:
            gap = t - s.t
            s.period = gap if not s.period else 0.9 * s.period + 0.1 * gap
            if data != s.last and len(s.seen) < _SEEN and data not in s.seen:
                s.seen.append(data)
        s.count += 1
        s.last = data
        s.t = t
        tr = self.tracker
        if tr is not None:
            tr.feed(t, arb, ext, data)

    # ----- tests -----------------------------------------------------------
    def begin_cut(self, path: str) -> Cut:
        """Start a test's own file. It follows every bit from the same moment."""
        self._cut = cut = Cut(path, self.clock.now(), self.about)
        self.tracker = Tracker()
        return cut

    def end_cut(self, wait_s: float = 3.0) -> Optional[Tracker]:
        """End it, and hand over what the bits did."""
        tr, self.tracker = self.tracker, None
        cut = self._cut
        if cut is not None:
            cut.t1 = self.clock.now()
            if self._running:
                cut.done.wait(wait_s)
        return tr

    # ----- the disk side ---------------------------------------------------
    def start(self) -> None:
        self._running = True
        self._thread = threading.Thread(target=self._run, name="studio-recorder", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        if self._thread:
            self._thread.join(timeout=5)
        self._drain()
        self._end_part()
        if self._cut is not None:
            self._close_cut()

    def _run(self) -> None:
        synced = time.perf_counter()
        while self._running:
            time.sleep(_FLUSH_S)
            try:
                self._drain()
                hard = time.perf_counter() - synced >= _FSYNC_S
                for w in (self._part, self._cut.writer if self._cut else None):
                    if w is not None:
                        w.flush(hard)
                if hard:
                    synced = time.perf_counter()
                self.error = None
            except OSError as exc:                 # disk full, a network folder gone
                if self.error is None:
                    self._on_event(self.clock.now(), "error", f"Writing failed: {exc}")
                self.error = str(exc)
            self._watch()

    def _drain(self) -> None:
        q = self._q
        while q:
            row = q[0]                             # left in the queue until it is on its way to disk
            t = row[0]
            if self._part is None or t - (self._part.t0 or t) >= PART_S:
                self._end_part()
                self._begin_part(t)
            self._part.write(row)
            cut = self._cut
            if cut is not None:
                if cut.t1 is not None and t > cut.t1:
                    self._close_cut()
                elif t >= cut.t0:
                    cut.writer.write(row)
            q.popleft()
        cut = self._cut
        if cut is not None and cut.t1 is not None and self.clock.now() > cut.t1 + 0.1:
            self._close_cut()

    def _begin_part(self, t: float) -> None:
        name = f"{datetime.fromtimestamp(t):%Y-%m-%d_%H%M%S}.trc"
        path = os.path.join(self.folder, name)
        n = 2
        while os.path.exists(path):
            path = os.path.join(self.folder, f"{name[:-4]}_{n}.trc")
            n += 1
        self._part = TrcWriter(path, self.about)
        self._part_info = {"tap": self.tap["id"], "file": os.path.basename(path), "t0": t, "t1": None, "frames": 0}
        self._on_part(self._part_info)

    def _end_part(self) -> None:
        p, info = self._part, self._part_info
        self._part = self._part_info = None
        if p is None:
            return
        p.close()
        info.update(t1=p.t1, frames=p.frames)
        try:
            self._bytes_done += os.path.getsize(p.path)
        except OSError:
            pass
        self._on_part(info)

    def _close_cut(self) -> None:
        cut, self._cut = self._cut, None
        cut.writer.close()
        cut.done.set()

    # ----- what the bus does by itself -------------------------------------
    def _watch(self) -> None:
        now = self.clock.now()
        if not self._rate or now - self._rate[-1][0] >= 0.5:
            self._rate.append((now, self.frames))
        if self.frames and not self.silent and now - self.last_t > SILENT_S:
            self.silent = True
            self._on_event(self.last_t, "silent", "The bus went quiet")
        elif self.silent and now - self.last_t <= SILENT_S:
            self.silent = False
            self._on_event(self.last_t, "active", "The bus is active again")
        self._watch_ids(now)

    def _watch_ids(self, now: float) -> None:
        """Another bus on the same cable looks like this: most IDs are new and the old ones are
        gone. On a December session that mistake was found weeks later, in the files."""
        if now - self._window_t < 10.0:
            return
        fresh = {key_text(*k) for k, s in list(self.live.items()) if now - s.t < 10.0 and s.count > 3}
        self._window_t = now
        if len(fresh) < 8 or self.silent:
            return
        base = set(self.tap.get("ids") or [])
        if not base:
            self.tap["ids"] = sorted(fresh)
            return
        if len(fresh & base) / len(fresh) < 0.4:
            if not self.tap.get("other_bus"):
                self.tap["other_bus"] = True
                self._on_event(now, "warning", "These are not the IDs this connection had before. Is the cable on the same bus?")
        else:
            self.tap["other_bus"] = False
            if fresh - base:
                self.tap["ids"] = sorted(base | fresh)

    def fps(self) -> float:
        r = list(self._rate)
        if len(r) < 2 or self.silent:
            return 0.0
        a, b = r[-min(5, len(r))], r[-1]
        return (b[1] - a[1]) / (b[0] - a[0]) if b[0] > a[0] else 0.0

    def payloads(self) -> dict[str, str]:
        """What every ID says now: stored with a reading, so the typed number can be looked for."""
        return {key_text(*k): s.last.hex().upper() for k, s in list(self.live.items())}

    def status(self) -> dict:
        size = self._bytes_done
        p = self._part
        if p is not None:
            try:
                size += os.path.getsize(p.path)
            except OSError:
                pass
        return {"tap": self.tap["id"], "frames": self.frames, "fps": round(self.fps()), "ids": len(self.live),
                "silent": self.silent, "seconds": round(self.clock.now() - self.started, 1), "bytes": size,
                "error": self.error, "other_bus": bool(self.tap.get("other_bus"))}
