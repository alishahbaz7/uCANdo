"""Check a cloud raw log: packets, signals, and the bytes against the bus.

Three inputs, each optional after the first:

* the **cloud log** - what the device reported (:mod:`.rawlog`);
* a **signal definition** - a Signature JSON, DBC or CSV, read through
  :mod:`ucando.convert` so all three mean the same thing here;
* one or more **reference logs** - what was on the bus: CAN log files, or what TX
  replay sends.

Everything found is a *finding* ``{area, level, text, view, filter}``: ``level`` is
``bad`` (wrong), ``warn`` (look at it), ``info`` (a fact) or ``ok`` (checked, fine),
``view``/``filter`` name the rows that show it. A check that could not run is absent,
never reported as passed.

Two rules the comparison rests on:

* **A payload is compared as eight bytes.** The device forwards a 5-byte frame filled
  up with zeros, so ``00 01 19 58 00`` and ``00 01 19 58 00 00 00 00`` are the same
  report. A frame that arrives longer is said (an ``info``), not counted as a difference.
* **"Not in the reference" is not "corrupt".** The device samples the bus every few
  seconds; if the reference is another recording, its payloads will not all be there.
  The finding says exactly that and shows the nearest payload, so a flipped bit and a
  wrong file look as different as they are.
"""

from __future__ import annotations

import statistics
import threading
from collections import Counter

from .. import convert
from ..framedecode import _fmt_physical
from . import rawlog

LEVELS = ("bad", "warn", "info", "ok")
DIFF_ROWS = 500           # differences listed with their nearest payload
NEAREST_POOL = 20000      # distinct reference payloads searched for a nearest one
GAP_FACTOR = 3            # a pause this many times the usual interval is a gap
LATE_S = 60               # a live packet logged later than this is late
RESTART_STEP = 50         # the running number falling by more than this = a restart


def pad(payload: bytes) -> bytes:
    """A payload as the device reports it: filled up to eight bytes with zeros."""
    return payload.ljust(8, b"\0")


def id_hex(fid: int) -> str:
    return f"0x{fid:X}"


def _n(x: int) -> str:
    return f"{x:,}"


def _many(x: int, one: str, more: str | None = None) -> str:
    return f"{_n(x)} {one if x == 1 else more or one + 's'}"


def _list(items, limit: int = 8) -> str:
    items = [str(i) for i in items]
    return ", ".join(items[:limit]) + (f" and {len(items) - limit} more" if len(items) > limit else "")


def _runs(numbers) -> list[str]:
    """``[4, 5, 6, 9]`` -> ``["000004–000006", "000009"]``."""
    groups: list[list[int]] = []
    for x in sorted(numbers):
        if groups and x == groups[-1][1] + 1:
            groups[-1][1] = x
        else:
            groups.append([x, x])
    return [f"{a:06d}" if a == b else f"{a:06d}–{b:06d}" for a, b in groups]


class Signal:
    """One signal of the definition, with its bit arithmetic resolved once."""

    __slots__ = ("fid", "message", "name", "start", "size", "be", "signed", "scale", "offset",
                 "unit", "table", "lo", "hi")

    def __init__(self, fid: int, message: str, s: dict):
        self.fid, self.message, self.name = fid, message, s["name"]
        self.start, self.size = int(s["start_bit"]), int(s["length"])
        self.be = s["byte_order"] == "big_endian"
        self.signed = bool(s.get("is_signed"))
        self.scale, self.offset = float(s.get("scale", 1) or 1), float(s.get("offset", 0) or 0)
        self.unit = s.get("unit") or ""
        self.table = {int(k): v for k, v in (s.get("value_table") or {}).items()}
        lo, hi = s.get("min"), s.get("max")
        self.lo, self.hi = (lo, hi) if lo is not None and hi is not None and lo < hi else (None, None)

    def raw(self, data: bytes) -> int:
        data = data.ljust(-(-(self.start + self.size) // 8), b"\0")
        if self.be:
            v = int.from_bytes(data, "big") >> (len(data) * 8 - self.start - self.size)
        else:
            v = int.from_bytes(data, "little") >> self.start
        v &= (1 << self.size) - 1
        if self.signed and v >> (self.size - 1):
            v -= 1 << self.size
        return v

    def value(self, data: bytes):
        """``(physical, text)``: the text is the value table's word where it has one."""
        raw = self.raw(data)
        phys = raw * self.scale + self.offset
        return phys, self.table.get(raw) or _fmt_physical(phys, self.scale)

    def outside(self, phys: float) -> bool:
        return self.lo is not None and not (self.lo - 1e-9 <= phys <= self.hi + 1e-9)


class Reference:
    """What was on the bus: the distinct payloads of every ID in one log."""

    def __init__(self, name: str, kind: str = "file"):
        self.name, self.kind, self.frames = name, kind, 0
        self.by_id: dict[int, Counter] = {}
        self.short: dict[int, int] = {}          # ID -> its real length, where under 8

    def add(self, fid: int, payload: bytes) -> None:
        self.frames += 1
        self.by_id.setdefault(fid, Counter())[pad(payload)] += 1
        if len(payload) < 8:
            self.short[fid] = len(payload)

    @classmethod
    def from_store(cls, name: str, store, sel=None, kind: str = "file") -> "Reference":
        ref = cls(name, kind)
        for i in (range(len(store)) if sel is None else sel):
            ref.add(int(store.ids[i]), store.payload(i))
        return ref


class CloudCheck:
    """The open check. One per app, like the other subsystems ``server.py`` holds."""

    def __init__(self, headers=None):
        self._lock = threading.RLock()
        self.headers = headers                   # fieldnames.HeaderList, for titles and units
        self.clear()

    # ---- inputs -----------------------------------------------------------------
    def clear(self) -> None:
        with self._lock:
            self.log = None
            self.definition = None
            self.references: list[Reference] = []
            self._changed()

    def _changed(self) -> None:
        self._cmp = self._found = self._sig = None
        self._mx: dict[str, list] = {}

    def set_log(self, text: str, name: str = "") -> None:
        log = rawlog.read(text, name)
        with self._lock:
            self.log = log
            self._changed()

    def set_definition(self, text: str, name: str = "") -> None:
        parsed = convert.parse(text, filename=name)
        by_id: dict[int, list[Signal]] = {}
        for m in parsed["model"]["messages"]:
            for s in m["signals"]:
                by_id.setdefault(m["frame_id"], []).append(Signal(m["frame_id"], m["name"], s))
        if not by_id:
            raise ValueError("no signals in this file")
        with self._lock:
            self.definition = {"name": name, "format": parsed["from"], "by_id": by_id,
                               "count": sum(map(len, by_id.values()))}
            self._changed()

    def add_reference(self, ref: Reference) -> None:
        if not ref.frames:
            raise ValueError("no CAN frames in this log")
        with self._lock:
            self.references = [r for r in self.references
                               if (r.name, r.kind) != (ref.name, ref.kind)] + [ref]
            self._changed()

    def remove(self, what: str, name: str = "") -> None:
        with self._lock:
            if what == "log":
                self.log = None
            elif what == "definition":
                self.definition = None
            elif what == "reference":
                self.references = [r for r in self.references if r.name != name]
            else:
                raise ValueError(f"unknown input: {what}")
            self._changed()

    # ---- small readings ---------------------------------------------------------
    def _packets(self) -> list:
        return self.log.packets if self.log else []

    def _signals_of(self, fid: int) -> list:
        return self.definition["by_id"].get(fid, []) if self.definition else []

    def _title(self, name: str) -> str:
        return self.headers.title(name) if self.headers else ""

    def _unit(self, s: Signal) -> str:
        if s.unit or not self.headers:
            return s.unit
        u = self.headers.headers.get(s.name, {}).get("unit", "")
        return "" if u.lower() == "none" else u

    def cloud_ids(self) -> Counter:
        return Counter(fid for p in self._packets() for fid, _ in p.can)

    def _by_device(self) -> dict[str, list]:
        out: dict[str, list] = {}
        for p in self._packets():
            out.setdefault(p.imei, []).append(p)
        return out

    # ---- bytes against the bus ----------------------------------------------------
    def compare(self) -> dict | None:
        """Every reported frame looked up in the reference logs. None without both."""
        with self._lock:
            if self._cmp is None and self.log and self.references:
                self._cmp = self._compare()
            return self._cmp

    def _compare(self) -> dict:
        pool: dict[int, set] = {}
        sent: Counter = Counter()
        for r in self.references:
            for fid, pays in r.by_id.items():
                pool.setdefault(fid, set()).update(pays)
                sent[fid] += sum(pays.values())
        rows, nearest, per_id = [], {}, {}
        hits: Counter = Counter()
        bad_packets = set()
        for p in self._packets():
            for fid, data in p.can:
                st = per_id.setdefault(fid, {"frames": 0, "same": 0, "differ": 0})
                st["frames"] += 1
                if fid not in pool:
                    continue
                key = pad(data)
                for i, r in enumerate(self.references):
                    hits[i] += key in r.by_id.get(fid, ())
                if key in pool[fid]:
                    st["same"] += 1
                    continue
                st["differ"] += 1
                bad_packets.add(p.n)
                if len(rows) < DIFF_ROWS:
                    if (fid, key) not in nearest:
                        nearest[(fid, key)] = self._nearest(key, pool[fid])
                    rows.append(self._diff_row(p, fid, key, nearest[(fid, key)]))
        ids = []
        for fid in sorted(set(per_id) | set(sent)):
            st = per_id.get(fid, {"frames": 0, "same": 0, "differ": 0})
            ids.append({
                "id": fid, "id_hex": id_hex(fid), **st, "sent": sent[fid],
                "signals": [s.name for s in self._signals_of(fid)],
                "state": ("absent" if fid not in pool else "unreported" if not st["frames"]
                          else "differs" if st["differ"] else "same")})
        total = sum(i["frames"] for i in ids)

        def pct(x):
            # 100 only when every frame matches: one wrong frame in 2,000 is not "100 %".
            return None if not total else 100 if x == total else min(99.9, round(100 * x / total, 1))
        same = sum(i["same"] for i in ids)
        return {
            "frames": total, "same": same, "differ": sum(i["differ"] for i in ids), "pct": pct(same),
            "ids": ids, "rows": rows, "packets": bad_packets,
            "files": [{"name": r.name, "kind": r.kind, "frames": r.frames, "same": hits[i],
                       "pct": pct(hits[i])} for i, r in enumerate(self.references)]}

    @staticmethod
    def _nearest(key: bytes, pays: set) -> bytes | None:
        want, best, dist = int.from_bytes(key, "big"), None, None
        for i, cand in enumerate(pays):
            if i >= NEAREST_POOL:
                break
            if len(cand) != len(key):
                continue
            d = (int.from_bytes(cand, "big") ^ want).bit_count()
            if dist is None or d < dist:
                best, dist = cand, d
        return best

    def _diff_row(self, p, fid: int, key: bytes, near: bytes | None) -> dict:
        row = {"n": p.n, "number": p.number, "time": _clock(p.received), "id": fid,
               "id_hex": id_hex(fid), "cloud": key.hex().upper(),
               "bus": near.hex().upper() if near else "", "bytes": [], "signals": []}
        if near:
            row["bytes"] = [i for i, (a, b) in enumerate(zip(key, near)) if a != b]
            row["signals"] = [{"name": s.name, "cloud": s.value(key)[1], "bus": s.value(near)[1],
                               "unit": self._unit(s)}
                              for s in self._signals_of(fid) if s.raw(key) != s.raw(near)]
        return row

    # ---- signals --------------------------------------------------------------------
    def signals(self) -> list[dict]:
        """One row per signal of the definition, whether the cloud has it or not."""
        with self._lock:
            if self._sig is None:
                self._sig = self._read_signals()
            return self._sig

    def _read_signals(self) -> list[dict]:
        if not self.definition or not self.log:
            return []
        reported: dict[int, list] = {}
        for p in self._packets():
            for fid, data in p.can:
                reported.setdefault(fid, []).append(data)
        out = []
        for fid, sigs in sorted(self.definition["by_id"].items()):
            pays = reported.get(fid, [])
            for s in sigs:
                row = {"id": fid, "id_hex": id_hex(fid), "message": s.message, "name": s.name,
                       "title": self._title(s.name), "unit": self._unit(s), "samples": len(pays),
                       "last": "", "min": "", "max": "", "values": 0, "changes": 0, "outside": 0,
                       "lo": s.lo, "hi": s.hi, "state": "none"}
                if pays:
                    known = {d: s.value(d) for d in set(pays)}
                    phys = [known[d][0] for d in pays]
                    low, high = min(known.values()), max(known.values())
                    row.update({
                        "last": known[pays[-1]][1], "min": low[1], "max": high[1],
                        "values": len(set(phys)),
                        "changes": sum(a != b for a, b in zip(phys, phys[1:])),
                        "outside": sum(s.outside(v) for v in phys)})
                    row["state"] = "outside" if row["outside"] else "ok"
                out.append(row)
        return out

    def history(self, fid: int, name: str) -> dict:
        """Every reported value of one signal, oldest first."""
        with self._lock:
            s = next((s for s in self._signals_of(fid) if s.name == name), None)
            if s is None:
                raise ValueError(f"{name} is not in the definition")
            pts = []
            for p in self._packets():
                for f, data in p.can:
                    if f == fid:
                        v, text = s.value(data)
                        pts.append({"n": p.n, "number": p.number, "time": _clock(p.received),
                                    "t": p.received.timestamp() if p.received else p.n,
                                    "v": v, "text": text, "out": s.outside(v)})
            return {"id": fid, "id_hex": id_hex(fid), "name": name, "title": self._title(name),
                    "unit": self._unit(s), "points": pts}

    # ---- packets -----------------------------------------------------------------------
    def _steps(self, mine: list) -> list[tuple]:
        """``[(seconds since the one before, packet)]`` by the device's own clock."""
        live = sorted((p for p in mine if p.sent and not p.history), key=lambda p: p.sent)
        return [((b.sent - a.sent).total_seconds(), b) for a, b in zip(live, live[1:])]

    def _gaps(self, mine: list) -> tuple[float, list]:
        """``(usual interval, the pauses well over it)``; ``(0, [])`` with too few packets."""
        steps = self._steps(mine)
        if len(steps) < 3:
            return 0, []
        usual = statistics.median(s for s, _ in steps)
        return usual, [(s, p) for s, p in steps if usual > 0 and s > GAP_FACTOR * usual]

    def _keep(self, flt: str):
        if not flt or flt == "all":
            return lambda p: True
        if flt.startswith("no:"):
            fid = int(flt[3:], 16)
            return lambda p: bool(p.can) and all(f != fid for f, _ in p.can)
        if flt == "differ":
            bad = (self.compare() or {}).get("packets", set())
            return lambda p: p.n in bad
        if flt == "gap":
            gaps = {p.n for mine in self._by_device().values() for _, p in self._gaps(mine)[1]}
            return lambda p: p.n in gaps
        tests = {
            "alert": lambda p: p.alert_id not in (None, 1, 2),
            "crc": lambda p: not p.crc_ok,
            "problem": lambda p: bool(p.problem or p.can_errors),
            "history": lambda p: p.history,
            "nofix": lambda p: p.fields.get("gps_fix") == "0",
            "nocan": lambda p: not p.can,
            "late": lambda p: not p.history and (p.delay_s or 0) > LATE_S,
        }
        if flt not in tests:
            raise ValueError(f"unknown filter: {flt}")
        return tests[flt]

    def packets(self, flt: str = "all", q: str = "", offset: int = 0, limit: int = 200) -> dict:
        with self._lock:
            keep, cmp_ = self._keep(flt), self.compare()
            q = q.strip().upper().removeprefix("0X")
            rows = [p for p in self._packets()
                    if keep(p) and (not q or q in p.raw.upper() or q in p.alert.upper())]
            return {"total": len(rows), "offset": offset,
                    "rows": [self._packet_row(p, cmp_) for p in rows[offset:offset + limit]]}

    def _packet_row(self, p, cmp_) -> dict:
        f = p.fields
        return {"n": p.n, "number": p.number, "time": _clock(p.received),
                "sent": _clock(p.sent), "delay": p.delay_s, "imei": p.imei,
                "type": f.get("type", ""), "alert": p.alert, "alert_id": p.alert_id,
                "history": p.history, "fix": f.get("gps_fix") == "1", "speed": f.get("speed", ""),
                "ignition": _word("ignition", p), "main_v": f.get("main_v", ""),
                "can": len(p.can), "crc": p.crc_ok,
                "problem": p.problem or ("CAN data not readable" if p.can_errors else ""),
                "match": None if cmp_ is None or not p.can else p.n not in cmp_["packets"]}

    # ---- the CAN data of every packet, side by side ---------------------------------------
    def matrix(self, mode: str = "values", offset: int = 0, limit: int = 200) -> dict:
        """One row a packet (the packet list's rows and order), the CAN data across.

        ``values`` has a column per signal; an ID the definition does not describe keeps its
        bytes as one column, so nothing the device reported is left out. ``bytes`` has a
        column per CAN ID. ``groups`` are the columns by CAN ID, an ID of the definition that
        never came included. A row's ``cells`` follow them: ``None`` where the packet has no
        such frame, else ``[text, changed, outside]`` - in ``bytes``, ``changed`` is the list of
        byte positions that did. *Changed* is against the packet before it, from the same device,
        that carried the ID. ``cells`` is ``None`` for a packet with no CAN data at all.
        """
        if mode not in ("values", "bytes"):
            raise ValueError(f"unknown view: {mode}")
        with self._lock:
            groups, rows, before = self._groups(mode), [], {}
            for p in self._packets()[:offset + limit]:
                got = dict(p.can)
                if p.n > offset:
                    cells = [] if got else None
                    for g in groups if got else ():
                        cells += self._cells(mode, g, got.get(g["id"]), before.get((p.imei, g["id"])))
                    rows.append({"n": p.n, "number": p.number, "time": _clock(p.received or p.sent),
                                 "imei": p.imei, "cells": cells})
                for fid, data in got.items():
                    before[(p.imei, fid)] = data
            return {"mode": mode, "total": len(self._packets()), "offset": offset,
                    "groups": groups, "rows": rows}

    def _groups(self, mode: str) -> list[dict]:
        if mode in self._mx:
            return self._mx[mode]
        came: dict[int, list] = {}
        for p in self._packets():
            for fid, data in dict(p.can).items():
                came.setdefault(fid, []).append(data)
        out = []
        for fid in sorted(set(came) | set(self.definition["by_id"] if self.definition else ())):
            pays, sigs = set(came.get(fid, ())), self._signals_of(fid)
            g = {"id": fid, "id_hex": id_hex(fid), "samples": len(came.get(fid, ()))}
            if mode == "values" and sigs:
                g["cols"] = [{"name": s.name, "title": self._title(s.name), "unit": self._unit(s),
                              "changing": len({s.raw(d) for d in pays}) > 1} for s in sigs]
            else:
                g["cols"] = [{"name": "", "signals": [s.name for s in sigs], "bytes": True,
                              "size": max(map(len, pays), default=8), "changing": len(set(map(pad, pays))) > 1}]
            out.append(g)
        self._mx[mode] = out
        return out

    def _cells(self, mode: str, g: dict, data: bytes | None, old: bytes | None) -> list:
        if data is None:
            return [None] * len(g["cols"])
        if g["cols"][0].get("bytes"):
            at = ([] if old is None else
                  [i for i, (a, b) in enumerate(zip(data.ljust(64, b"\0"), old.ljust(64, b"\0"))) if a != b])
            return [[data.hex().upper(), at if mode == "bytes" else bool(at), False]]
        out = []
        for s in self._signals_of(g["id"]):
            phys, text = s.value(data)
            out.append([text, old is not None and s.raw(old) != s.raw(data), s.outside(phys)])
        return out

    def packet(self, n: int) -> dict:
        with self._lock:
            pk = self._packets()
            if not 1 <= n <= len(pk):
                raise ValueError(f"packet {n} is not in the log")
            p, cmp_ = pk[n - 1], self.compare()
            frames = []
            for fid, data in p.can:
                refs = [r.by_id[fid] for r in self.references if fid in r.by_id]
                frames.append({
                    "id": fid, "id_hex": id_hex(fid), "data": data.hex().upper(),
                    "state": (None if cmp_ is None else "absent" if not refs else
                              "same" if any(pad(data) in pays for pays in refs) else "differs"),
                    "signals": [{"name": s.name, "title": self._title(s.name),
                                 "value": s.value(data)[1], "unit": self._unit(s),
                                 "outside": s.outside(s.value(data)[0])}
                                for s in self._signals_of(fid)]})
            return {**self._packet_row(p, cmp_), "count": len(pk), "raw": p.raw, "ota": p.ota,
                    "crc_given": _hex2(p.crc_given), "crc_calc": _hex2(p.crc_calc),
                    "can_errors": p.can_errors, "frames": frames,
                    "fields": [{"label": label, "value": _word(k, p), "unit": unit}
                               for k, label, unit in rawlog.LABELS if p.fields.get(k, "") != ""]}

    # ---- findings ---------------------------------------------------------------------
    def findings(self) -> list[dict]:
        """Everything the checks say, worst first."""
        with self._lock:
            if self._found is None:
                found: list[dict] = []

                def adder(area):
                    def add(level, text, view="", flt=""):
                        found.append({"area": area, "level": level, "text": text,
                                      "view": view, "filter": flt})
                    return add
                if self.log:
                    self._check_packets(adder("Packets"))
                    self._check_can(adder("CAN data"))
                    self._check_definition(adder("Signals"))
                    self._check_bytes(adder("Bytes"))
                found.sort(key=lambda f: LEVELS.index(f["level"]))
                self._found = found
            return self._found

    def _check_packets(self, add) -> None:
        pk = self._packets()
        bad = sum(not p.crc_ok for p in pk)
        if bad:
            add("bad", f"The checksum is wrong in {_n(bad)} of {_many(len(pk), 'packet')}.",
                "packets", "crc")
        else:
            add("ok", f"The checksum is right in all {_many(len(pk), 'packet')}.")
        broken = sum(bool(p.problem or p.can_errors) for p in pk)
        if broken:
            add("bad", f"{_many(broken, 'packet')} could not be read in full.", "packets", "problem")
        if self.log.unread:
            add("info", f"{_many(self.log.unread, 'row')} in the file held no packet.")

        devices = self._by_device()
        for imei, mine in devices.items():
            who = f"{imei}: " if len(devices) > 1 else ""
            self._check_numbers(mine, who, add)
            self._check_times(mine, who, add)

        hist = sum(p.history for p in pk)
        if hist:
            add("info", f"{_many(hist, 'packet')} came from the device's history.", "packets", "history")
        nofix = sum(p.fields.get("gps_fix") == "0" for p in pk)
        if nofix:
            add("warn", f"{_many(nofix, 'packet')} had no GPS fix.", "packets", "nofix")
        alerts = Counter(p.alert for p in pk if p.alert_id not in (None, 1, 2))
        if alerts:
            add("info", "Alerts: " + ", ".join(f"{a} ×{_n(c)}" if c > 1 else a
                                               for a, c in alerts.most_common()) + ".",
                "packets", "alert")

    def _check_times(self, mine: list, who: str, add) -> None:
        live = [p.delay_s for p in mine if not p.history and p.delay_s is not None]
        if live:
            worst, late = max(live), sum(d > LATE_S for d in live)
            if late:
                add("warn", f"{who}{_many(late, 'live packet')} reached the cloud more than {LATE_S} s "
                    f"after the device sent {'it' if late == 1 else 'them'}, the slowest after "
                    f"{_span(worst)}.", "packets", "late")
            elif min(live) < -5:
                add("warn", f"{who}The device clock runs {_span(-min(live))} ahead of the cloud.")
            else:
                add("ok", f"{who}Packets reach the cloud in {_span(statistics.median(live))}, "
                    f"the slowest in {_span(worst)}.")
        usual, gaps = self._gaps(mine)
        if gaps:
            longest = _span(max(s for s, _ in gaps))
            add("warn", f"{who}A packet comes every {_span(usual)}, with "
                + (f"one longer pause of {longest}." if len(gaps) == 1
                   else f"{len(gaps)} longer pauses, the longest {longest}."), "packets", "gap")
        elif usual:
            add("ok", f"{who}A packet comes every {_span(usual)}, with no longer pause.")

    @staticmethod
    def _check_numbers(mine: list, who: str, add) -> None:
        seq = [p for p in mine if p.number is not None]
        if len(seq) < 2:
            return
        runs: list[set] = [set()]
        twice, late, again, top = 0, 0, [], None
        for p in seq:
            x = p.number
            # A number the device sent later than the highest one, yet used before or lower than
            # any so far, is a restart. Sent no later, it is the same packet or a late one.
            if top is not None and x <= top.number and (
                    x < top.number - RESTART_STEP or p.sent and top.sent and p.sent > top.sent
                    and (x in runs[-1] or x < min(runs[-1]))):
                runs.append(set())
                again.append(p)
                top = None
            twice += x in runs[-1]
            late += top is not None and x < top.number and x not in runs[-1]
            runs[-1].add(x)
            top = p if top is None or x > top.number else top
        missing = [x for r in runs for x in range(min(r), max(r) + 1) if x not in r]
        if missing:
            add("warn", f"{who}{_many(len(missing), 'packet')} never arrived: {_list(_runs(missing), 6)}.")
        else:
            add("ok", f"{who}No packet is missing: numbers "
                + _list([f"{min(r):06d} to {max(r):06d}" for r in runs if len(r) > 1]
                        or [f"{min(r):06d}" for r in runs], 3) + ".")
        if twice:
            add("warn", f"{who}{_many(twice, 'packet')} arrived twice.")
        if late:
            add("info", f"{who}{_many(late, 'packet')} arrived out of order.")
        if again:
            add("info", f"{who}The packet number started again {_many(len(again), 'time')}: "
                + _list([_clock(p.received or p.sent)[11:] for p in again], 6) + ".")

    def _check_can(self, add) -> None:
        none = [p for p in self._packets() if not p.can]
        having = [p for p in self._packets() if p.can]
        if none:
            running = any(p.fields.get("ignition") == "1" for p in none)
            add("warn" if running else "info",
                f"{_many(len(none), 'packet')} carried no CAN data"
                f"{', some with the ignition on' if running else ''}.", "packets", "nocan")
        if not having:
            return
        seen = Counter(fid for p in having for fid in {f for f, _ in p.can})
        part = [(fid, len(having) - c) for fid, c in sorted(seen.items()) if c < len(having)]
        if not part:
            add("ok", f"Every packet with CAN data carries the same {_many(len(seen), 'ID')}.")
        for fid, lost in part[:12]:
            add("warn", f"{id_hex(fid)} is missing from {_n(lost)} of {_many(len(having), 'packet')}.",
                "packets", f"no:{fid:X}")
        if len(part) > 12:
            add("warn", f"{len(part) - 12} more IDs are missing from some packets.")

    def _check_definition(self, add) -> None:
        if not self.definition:
            return
        cloud, defined = self.cloud_ids(), self.definition["by_id"]
        never = sorted(set(defined) - set(cloud))
        if never:
            lost = [s.name for fid in never for s in defined[fid]]
            on_bus = [fid for fid in never if any(fid in r.by_id for r in self.references)]
            proof = ""
            if on_bus:
                which = "them all" if len(on_bus) == len(never) else _list(map(id_hex, on_bus))
                # Only a reference whose bytes are the reported ones says what was on the
                # bus at the time; another recording does not prove the device dropped it.
                c = self.compare()
                proven = c["same"] and not c["differ"]
                proof = f" The reference log has {which}" + (
                    ", so the device leaves them out." if proven else ".")
            add("bad", f"{len(never)} of the {_many(len(defined), 'ID')} in the definition never "
                f"{'reaches' if len(never) == 1 else 'reach'} the cloud: {_list(map(id_hex, never), 12)}. "
                f"{_many(len(lost), 'signal has', 'signals have')} no data: {_list(lost, 20)}.{proof}",
                "signals", "none")
        else:
            add("ok", f"All {_many(len(defined), 'ID')} in the definition reach the cloud.")
        extra = sorted(set(cloud) - set(defined))
        if extra:
            add("info", f"{_many(len(extra), 'reported ID has', 'reported IDs have')} no signal in the "
                f"definition: {_list(map(id_hex, extra), 12)}.")
        outside = [r for r in self.signals() if r["outside"]]
        if outside:
            add("warn", "Values outside the range the definition gives: " + _list(
                [f"{r['name']} ({r['min']} to {r['max']}{' ' + r['unit'] if r['unit'] else ''})"
                 for r in outside], 6) + ".", "signals", "outside")

    def _check_bytes(self, add) -> None:
        c = self.compare()
        if not c:
            return
        seen = c["same"] + c["differ"]
        where = (f"“{self.references[0].name}”" if len(self.references) == 1
                 else f"the {len(self.references)} reference logs")
        if c["differ"]:
            add("bad", f"{_n(c['differ'])} of {_many(seen, 'CAN frame')} are not in {where}: "
                f"{_list(i['id_hex'] for i in c['ids'] if i['differ'])}.", "compare", "differs")
        elif seen:
            add("ok", f"All {_many(seen, 'CAN frame')} are byte for byte in {where}.", "compare")
        away = [i["id_hex"] for i in c["ids"] if i["state"] == "absent"]
        if away:
            add("warn", f"{_many(len(away), 'reported ID is', 'reported IDs are')} not in the reference "
                f"at all: {_list(away)}.", "compare", "absent")
        cloud_len = {fid: len(d) for p in self._packets() for fid, d in p.can}
        filled = {fid: n for r in self.references for fid, n in r.short.items()
                  if cloud_len.get(fid, 0) > n}
        if filled:
            add("info", "The device fills short frames up to 8 bytes with zeros: "
                + _list(f"{id_hex(f)} ({n} bytes on the bus)" for f, n in sorted(filled.items())) + ".")

    # ---- the page's summary --------------------------------------------------------------
    def summary(self) -> dict:
        with self._lock:
            d, log, c = self.definition, self.log, self.compare()
            res = {
                "log": None, "definition": None, "tiles": None, "findings": self.findings(),
                "references": [{"name": r.name, "kind": r.kind, "frames": r.frames,
                                "ids": len(r.by_id), "pct": c["files"][i]["pct"] if c else None}
                               for i, r in enumerate(self.references)]}
            if d:
                res["definition"] = {"name": d["name"], "format": d["format"],
                                     "ids": len(d["by_id"]), "signals": d["count"]}
            if not log:
                return res
            pk, sigs = log.packets, self.signals()
            times = [p.received for p in pk if p.received]
            res["log"] = {
                "name": log.name, "packets": len(pk), "devices": sorted(self._by_device()),
                "firmware": sorted({p.fields.get("firmware", "") for p in pk} - {""}),
                "from": _clock(min(times)) if times else "", "to": _clock(max(times)) if times else "",
                "span": _span((max(times) - min(times)).total_seconds()) if times else ""}
            res["tiles"] = {
                "packets": len(pk), "crc": sum(p.crc_ok for p in pk),
                "frames": sum(len(p.can) for p in pk), "ids": len(self.cloud_ids()),
                "signals": sum(r["state"] != "none" for r in sigs) if d else None,
                "signals_total": len(sigs) if d else None,
                "same": c["same"] if c else None,
                "compared": c["same"] + c["differ"] if c else None}
            return res


_WORDS = {
    "ignition": {"1": "On", "0": "Off"}, "main_power": {"1": "Connected", "0": "Disconnected"},
    "gps_fix": {"1": "Yes", "0": "No"}, "tamper": {"C": "Closed", "O": "Open"},
    "status": {"L": "Live", "H": "History"},
}


def _word(key: str, p) -> str:
    """A packet field as a person reads it: ``1`` -> ``On``."""
    v = p.fields.get(key, "")
    if key == "alert_id":
        return f"{v} · {p.alert}" if p.alert else v
    if key in ("lat", "lon"):
        return f"{v} {p.fields.get(key + '_dir', '')}".strip()
    if key == "date" and len(v) == 8:
        return f"{v[:2]}-{v[2:4]}-{v[4:]}"
    if key == "time" and len(v) == 6:
        return f"{v[:2]}:{v[2:4]}:{v[4:]}"
    return _WORDS.get(key, {}).get(v, v)


def _hex2(v) -> str:
    return "" if v is None else f"{v:02X}"


def _clock(t) -> str:
    return t.strftime("%d-%m-%Y %H:%M:%S") if t else ""


def _span(s: float) -> str:
    if s < 120:
        return f"{s:.0f} s"
    if s < 7200:
        return f"{int(s // 60)} min {int(s % 60)} s"
    return f"{int(s // 3600)} h {int(s % 3600 // 60)} min"
