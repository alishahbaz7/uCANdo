"""Signal Viewer — decode live frames against a DBC and buffer time series.

A loaded cantools database is used to decode every incoming frame (delivered
via a :class:`~ucando.logger.CanLogger` tap). Decoded scalar signals are
appended to bounded per-signal ring buffers; the UI polls :meth:`series` to
draw strip charts.

The decoder is deliberately defensive: unknown IDs and short payloads are skipped
rather than raised, so a partial or mismatched DBC never stalls the live view. A
signal with a value table (``Closed`` / ``Open``) is buffered as its number like any
other - :meth:`info` hands the page the words - because a value that is on the bus
and shown as "not seen" is a wrong statement about the vehicle.
"""

from __future__ import annotations

import threading
import time
from bisect import bisect_right
from collections import Counter, deque

import cantools

from .derived import AlarmMonitor, ComputedSignals

COMPUTED_PREFIX = "COMPUTED"


def _numbers(db, frame_id: int, data: bytes) -> dict:
    """Every signal of one frame as a number, value-table signals included.

    ``allow_truncated``: some messages legitimately vary DLC frame-to-frame (a
    state-only send has fewer bytes) - what is present decodes, as in framedecode.py.
    """
    return db.decode_message(frame_id, data, decode_choices=False, allow_truncated=True)


def _choices(s) -> list:
    """``[[value, word], ...]`` of a value table, by the *decoded* value - the one the
    series carry - so a scaled signal's table still finds its word."""
    if not s.choices:
        return []
    return [[float(s.conversion.raw_to_scaled(raw, decode_choices=False)), str(word)]
            for raw, word in s.choices.items()]


class SignalViewer:
    def __init__(self, maxlen: int = 600):
        self._lock = threading.Lock()
        self._db = None
        self._dbc_name: str | None = None
        self._maxlen = maxlen
        # "MSG.SIGNAL" -> deque[(t, value)]
        self._series: dict[str, deque] = {}
        self._t0: float | None = None
        self._frames_decoded = 0
        self._frames_seen = 0
        # Latest value per signal key — feeds computed signals + alarms.
        self._latest: dict[str, float] = {}
        self.computed = ComputedSignals()
        self.alarms = AlarmMonitor()
        # Callables invoked with a copy of the latest values each frame, OUTSIDE
        # the lock (e.g. the rules engine). Like logger taps, kept cheap.
        self._value_subscribers: list = []
        # The log open for playback: id -> (times, payloads), times on the series' clock.
        self._log: dict[int, tuple[list, list]] | None = None

    # ----- DBC management --------------------------------------------------
    def load_dbc_string(self, text: str, name: str = "inline.dbc") -> dict:
        db = cantools.database.load_string(text, database_format="dbc")
        with self._lock:
            self._db = db
            self._dbc_name = name
            self._series.clear()
            self._t0 = None
            self._frames_decoded = 0
            self._frames_seen = 0
        return self.info()

    def load_dbc_file(self, path: str) -> dict:
        db = cantools.database.load_file(path)
        with self._lock:
            self._db = db
            self._dbc_name = path
            self._series.clear()
            self._t0 = None
        return self.info()

    def db(self):
        """The loaded cantools database, or ``None``.

        Lets other subsystems (TX signal patching) reuse the DBC the operator
        already loaded here instead of asking for it twice.
        """
        with self._lock:
            return self._db

    def info(self) -> dict:
        with self._lock:
            if not self._db:
                return {"loaded": False, "signals": []}
            sigs = []
            for m in self._db.messages:
                for s in m.signals:
                    # minimum/maximum/length/is_signed let the UI flag a decoded
                    # value that falls outside what the DBC itself declares —
                    # the fastest tell for a wrong scale, length, or signedness.
                    # cantools leaves min/max as None when the DBC omits them.
                    sigs.append({"key": f"{m.name}.{s.name}", "message": m.name,
                                 "signal": s.name, "unit": s.unit or "",
                                 "minimum": getattr(s, "minimum", None),
                                 "maximum": getattr(s, "maximum", None),
                                 "length": getattr(s, "length", None),
                                 "is_signed": bool(getattr(s, "is_signed", False)),
                                 "choices": _choices(s)})
            return {"loaded": True, "dbc": self._dbc_name,
                    "messages": len(self._db.messages), "signals": sigs}

    # ----- live tap (called per frame by the logger) -----------------------
    def consume(self, msg) -> None:
        if self._db is None:
            return
        with self._lock:
            self._frames_seen += 1
        try:
            decoded = _numbers(self._db, msg.arbitration_id, bytes(msg.data))
        except Exception:
            return
        t = msg.timestamp or time.time()
        try:
            message = self._db.get_message_by_frame_id(msg.arbitration_id)
            mname = message.name
        except Exception:
            mname = f"0x{msg.arbitration_id:X}"
        with self._lock:
            if self._t0 is None:
                self._t0 = t
            rel = round(t - self._t0, 4)
            for sig_name, value in decoded.items():
                if not isinstance(value, (int, float)):
                    try:
                        value = float(value)
                    except Exception:
                        continue
                key = f"{mname}.{sig_name}"
                self._append(key, rel, float(value))
                self._latest[key] = float(value)
            # Derived: computed signals (math channels), then alarms.
            for cname, cval in self.computed.evaluate(self._latest).items():
                ckey = f"{COMPUTED_PREFIX}.{cname}"
                self._append(ckey, rel, cval)
                self._latest[ckey] = cval
            self.alarms.evaluate(self._latest)
            self._frames_decoded += 1
            latest_copy = dict(self._latest) if self._value_subscribers else None
        # Notify subscribers (rules engine) outside the lock.
        if latest_copy is not None:
            for fn in self._value_subscribers:
                try:
                    fn(latest_copy)
                except Exception:
                    pass

    def decode_frames_offline(self, frames: list[dict]) -> dict:
        """Decode a whole log (chronologically ordered) against the loaded
        DBC, for a signal-vs-time plot from an uploaded file rather than the
        live bus. Mirrors :meth:`consume`'s decode/skip rules exactly, but is
        read-only w.r.t. ``self._db`` and never touches the live ring buffers
        (``_series``/``_latest``/``_t0``) — a connected live session, if any,
        is unaffected. Unbounded (no ``maxlen`` cap): the log is already a
        fixed, finite file, not an ever-growing live stream.

        ``frames``: ``[{"id", "data", "timestamp"}, ...]`` — see
        :func:`ucando.reverse.flatten_frames_by_id`.

        A DBC only ever covers *some* of a real bus's traffic, so most logs
        decode a minority of their frames — that is expected, not a bug.
        To make that legible instead of a mystery number, frames are split
        three ways: decoded, **unknown** (id has no message in this DBC —
        the normal case), and **errored** (id *is* defined but decode still
        raised — a real problem, e.g. a DBC/vehicle mismatch), each reported
        with counts so the caller can tell which case they're in.
        """
        with self._lock:
            db = self._db
        if db is None:
            return {"loaded": False, "series": {}}
        known_ids = {m.frame_id for m in db.messages}
        series: dict[str, list] = {}
        t0 = None
        frames_seen = frames_decoded = 0
        unknown_counts: Counter = Counter()
        error_counts: dict[int, dict] = {}
        for fr in frames:
            frames_seen += 1
            fid = fr["id"]
            if fid not in known_ids:
                unknown_counts[fid] += 1
                continue
            try:
                decoded = _numbers(db, fid, bytes(fr["data"]))
            except Exception as exc:
                err = error_counts.setdefault(fid, {"count": 0, "error": str(exc)})
                err["count"] += 1
                continue
            t = fr["timestamp"]
            if t0 is None:
                t0 = t
            rel = round(t - t0, 4)
            mname = db.get_message_by_frame_id(fid).name
            decoded_any = False
            for sig_name, value in decoded.items():
                if not isinstance(value, (int, float)):
                    try:
                        value = float(value)
                    except Exception:
                        continue
                series.setdefault(f"{mname}.{sig_name}", []).append((rel, float(value)))
                decoded_any = True
            frames_decoded += decoded_any
        return {
            "loaded": True, "frames_seen": frames_seen, "frames_decoded": frames_decoded,
            "series": series, "t0": t0,
            "unknown_ids": [{"id_hex": f"{i:X}", "count": c}
                            for i, c in sorted(unknown_counts.items(), key=lambda kv: -kv[1])],
            "decode_errors": [{"id_hex": f"{i:X}", "count": v["count"], "error": v["error"]}
                              for i, v in sorted(error_counts.items(), key=lambda kv: -kv[1]["count"])],
        }

    # ----- the open log, frame by frame ------------------------------------
    def open_log(self, frames_by_id: dict, t0: float | None) -> None:
        """Keep a log for playback by frame. ``t0`` is the series' zero
        (:meth:`decode_frames_offline`), so one playhead time means the same in both."""
        log = {}
        if t0 is None:                         # nothing in it decodes: its bytes still play
            t0 = min((b["timestamps"][0] for b in frames_by_id.values() if b["timestamps"]), default=0.0)
        for (fid, _ext), b in frames_by_id.items():
            at = [ts - t0 for ts in b["timestamps"]]
            log[fid] = (at, b["payloads"])
        with self._lock:
            self._log = log

    def close_log(self) -> None:
        with self._lock:
            self._log = None

    def log_rows(self, t: float) -> list[dict]:
        """Each ID's latest frame at playhead ``t`` - what a logger connected since the
        start of the log would show (:meth:`ucando.logger.CanLogger.live_rows`)."""
        with self._lock:
            log = self._log or {}
        rows = []
        for fid in sorted(log):
            at, pays = log[fid]
            n = bisect_right(at, t)
            if not n:
                continue
            rows.append({"id": fid, "id_hex": f"{fid:X}", "count": n, "dlc": len(pays[n - 1]),
                         "data": pays[n - 1].hex().upper(), "age_s": round(max(0.0, t - at[n - 1]), 3),
                         "period_ms": (round((at[-1] - at[0]) / (len(at) - 1) * 1000, 1)
                                       if len(at) > 1 else None)})
        return rows

    def add_value_subscriber(self, fn) -> None:
        if fn not in self._value_subscribers:
            self._value_subscribers.append(fn)

    def _append(self, key: str, t: float, value: float) -> None:
        buf = self._series.get(key)
        if buf is None:
            buf = deque(maxlen=self._maxlen)
            self._series[key] = buf
        buf.append((t, value))

    # ----- read API --------------------------------------------------------
    def series(self, keys: list[str] | None = None) -> dict:
        with self._lock:
            out = {}
            wanted = keys or list(self._series.keys())
            for k in wanted:
                buf = self._series.get(k)
                if buf:
                    out[k] = list(buf)
            return {
                "loaded": self._db is not None,
                "frames_seen": self._frames_seen,
                "frames_decoded": self._frames_decoded,
                "series": out,
            }

    # ----- computed signals & alarms --------------------------------------
    def set_computed(self, defs: list[dict]) -> dict:
        self.computed.set(defs)
        return {"computed": self.computed.defs()}

    def set_alarms(self, defs: list[dict]) -> dict:
        self.alarms.set(defs)
        return self.alarms.snapshot()

    def derived(self) -> dict:
        """Computed-signal defs + current alarm states (UI polls this)."""
        with self._lock:
            return {"computed": self.computed.defs(), **self.alarms.snapshot()}

    def clear(self) -> None:
        with self._lock:
            self._series.clear()
            self._latest.clear()
            self._t0 = None
            self.alarms.clear()
