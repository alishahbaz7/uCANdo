"""Asking the car: OBD-II and UDS over ISO-TP, flow control included.

Recording only listens, and some things are never broadcast: on a gated port the VIN exists only as
an answer. This is the one part of the studio that *sends*, so it runs only when the session says
who allowed it, sends only questions (never a write, never "clear codes"), and the studio returns
to listen-only afterwards.
"""

from __future__ import annotations

import time
from collections import deque
from threading import Condition
from typing import Callable, Optional

import can

from ..dashboard import OBD_PIDS
from ..dtc import decode_obd_dtc
from ..vin import is_valid_format

_FUEL_TYPES = {1: "Petrol", 4: "Diesel", 5: "LPG", 6: "CNG", 8: "Electric", 11: "Petrol and CNG", 12: "Petrol and LPG",
               13: "Petrol and CNG", 17: "Hybrid petrol", 19: "Hybrid diesel"}


class NoAnswer(Exception):
    pass


class Refused(Exception):
    """The car answered, and the answer was no (7F .. code)."""

    def __init__(self, code: int):
        super().__init__(f"refused, code {code:02X}")
        self.code = code


class Asker:
    """ISO-TP requester. Feed it from the bus (:meth:`consume`), give it a way to send."""

    def __init__(self, send: Callable[[can.Message], None]):
        self._send = send
        self._q: deque = deque(maxlen=4000)
        self._cv = Condition()
        self.ext = False                                     # 29-bit addressing, decided by who answers

    # ----- bus side --------------------------------------------------------
    def consume(self, msg) -> None:
        arb = msg.arbitration_id
        if (not msg.is_extended_id and 0x7E8 <= arb <= 0x7EF) or (msg.is_extended_id and arb >> 8 == 0x18DAF1):
            with self._cv:
                self._q.append((arb, bool(msg.is_extended_id), bytes(msg.data)))
                self._cv.notify()

    def _tx(self, arb: int, data: bytes) -> None:
        self._send(can.Message(arbitration_id=arb, is_extended_id=self.ext, data=data.ljust(8, b"\0")))

    def _answer_to(self, rx: int) -> int:
        return (0x18DA00F1 | (rx & 0xFF) << 8) if self.ext else rx - 8

    @property
    def functional(self) -> int:
        return 0x18DB33F1 if self.ext else 0x7DF

    # ----- one question ----------------------------------------------------
    def ask(self, payload: bytes, *, to: Optional[int] = None, timeout: float = 0.6, all_answers: bool = False) -> dict[int, bytes]:
        """Send *payload* (up to 7 bytes) and collect the answers: {ECU: payload}. Raises
        :class:`NoAnswer`, or :class:`Refused` when the only answer was a refusal."""
        with self._cv:
            self._q.clear()
        want = payload[0] + 0x40
        self._tx(to if to is not None else self.functional, bytes([len(payload)]) + payload)
        open_: dict[int, dict] = {}
        out: dict[int, bytes] = {}
        refused: Optional[Refused] = None
        end = time.perf_counter() + timeout
        while True:
            with self._cv:
                while not self._q:
                    left = end - time.perf_counter()
                    if left <= 0 or not self._cv.wait(left):
                        break
                frame = self._q.popleft() if self._q else None
            if frame is None:
                break
            arb, ext, d = frame
            if ext != self.ext or not d:
                continue
            kind = d[0] >> 4
            if kind == 0:
                body = d[1:1 + (d[0] & 0x0F)]
                if len(body) >= 3 and body[0] == 0x7F:
                    if body[1] != payload[0]:
                        continue
                    if body[2] == 0x78:                     # "wait, I am working on it"
                        end = time.perf_counter() + 5.0
                        continue
                    refused = Refused(body[2])
                    if to is not None:
                        break
                    continue
                if body[:1] == bytes([want]):
                    out[arb] = body
            elif kind == 1 and len(d) == 8:
                size = (d[0] & 0x0F) << 8 | d[1]
                if d[2] != want:
                    continue
                open_[arb] = {"size": size, "data": bytearray(d[2:]), "next": 1}
                self._tx(self._answer_to(arb), b"\x30\x00\x05")        # go on, all of it, 5 ms apart
                end = max(end, time.perf_counter() + 1.5)
            elif kind == 2 and arb in open_:
                o = open_[arb]
                if d[0] & 0x0F != o["next"] & 0x0F:
                    del open_[arb]                           # a frame is missing: no half answers
                    continue
                o["data"] += d[1:]
                o["next"] += 1
                if len(o["data"]) >= o["size"]:
                    out[arb] = bytes(o["data"][:o["size"]])
                    del open_[arb]
            if out and not open_ and not all_answers:
                break
        if out:
            return out
        if refused:
            raise refused
        raise NoAnswer("no answer")

    # ----- what we want to know --------------------------------------------
    def supported(self) -> dict[int, set[int]]:
        """Which live values each ECU offers. Also finds out how this car is addressed."""
        for self.ext in (False, True):
            try:
                first = self.ask(b"\x01\x00", all_answers=True)
                break
            except (NoAnswer, Refused):
                continue
        else:
            self.ext = False
            raise NoAnswer("The car did not answer. Is the ignition on?")
        out: dict[int, set[int]] = {}
        page, answers = 0, first
        while True:
            more = False
            for ecu, body in answers.items():
                if len(body) < 6 or body[1] != page:
                    continue
                mask = int.from_bytes(body[2:6], "big")
                pids = {page + 1 + i for i in range(32) if mask >> (31 - i) & 1}
                out.setdefault(ecu, set()).update(pids)
                more |= page + 32 in pids
            page += 32
            if not more or page > 0xC0:
                return out
            try:
                answers = self.ask(bytes([1, page]), all_answers=True, timeout=0.3)
            except (NoAnswer, Refused):
                return out

    def value(self, pid: int) -> Optional[float]:
        name_unit_fn = OBD_PIDS.get(pid)
        if not name_unit_fn:
            return None
        try:
            body = next(iter(self.ask(bytes([1, pid]), timeout=0.25).values()))
            return name_unit_fn[2](body[2:]) if body[1] == pid else None
        except (NoAnswer, Refused, IndexError):
            return None

    def vin(self) -> tuple[str, list[str]]:
        """(VIN, the ID that said it), by OBD first and by UDS where the car ignores that."""
        for payload, to, skip in ((b"\x09\x02", None, 3), (b"\x22\xf1\x90", 0x7E0 if not self.ext else 0x18DA10F1, 3)):
            try:
                for ecu, body in self.ask(payload, to=to, timeout=1.2).items():
                    text = "".join(chr(b) for b in body[skip - (payload[0] == 9 and len(body) < 20):] if 32 < b < 127)[-17:]
                    if is_valid_format(text):
                        return text, [f"{ecu:08X}" if self.ext else f"{ecu:03X}"]
            except (NoAnswer, Refused):
                continue
        return "", []

    def codes(self) -> list[dict]:
        out = []
        for mode, what in ((3, "Stored"), (7, "Pending"), (0x0A, "Permanent")):
            try:
                for body in self.ask(bytes([mode]), all_answers=True, timeout=0.5).values():
                    data = body[2:] if len(body) % 2 == 0 else body[1:]       # CAN: a count comes first
                    for i in range(0, len(data) - 1, 2):
                        if data[i] or data[i + 1]:
                            out.append({"code": decode_obd_dtc(data[i], data[i + 1]), "what": what})
            except (NoAnswer, Refused):
                continue
        return out


def snapshot(asker: Asker, say: Callable[[str], None] = lambda t: None, stop: Callable[[], bool] = lambda: False) -> dict:
    """VIN, every live value the car offers that we can read, and its trouble codes."""
    say("Asking what the car offers")
    ecus = asker.supported()
    offered = sorted(set().union(*ecus.values())) if ecus else []
    values = []
    for pid in offered:
        if stop():
            break
        if pid not in OBD_PIDS:
            continue
        name, unit, _ = OBD_PIDS[pid]
        say(f"Asking for {name[:1].lower()}{name[1:]}")
        v = asker.value(pid)
        if v is not None:
            values.append({"pid": f"{pid:02X}", "name": name, "value": round(v, 2), "unit": unit})
    fuel = ""
    if 0x51 in offered and not stop():
        try:
            fuel = _FUEL_TYPES.get(next(iter(asker.ask(b"\x01\x51").values()))[2], "")
        except (NoAnswer, Refused, IndexError):
            pass
    say("Asking for the VIN")
    vin, ids = asker.vin() if not stop() else ("", [])
    say("Asking for trouble codes")
    codes = asker.codes() if not stop() else []
    return {"ecus": len(ecus), "offered": [f"{p:02X}" for p in offered], "values": values, "fuel_type": fuel,
            "vin": vin, "vin_ids": ids, "codes": codes, "bits": 29 if asker.ext else 11}


def poll(asker: Asker, seconds: float, now: Callable[[], float], say: Callable[[str], None] = lambda t: None,
         stop: Callable[[], bool] = lambda: False) -> dict:
    """Asks for the moving values again and again while the bus is recorded.
    → {name: ([times], [values])}, on the session clock."""
    ecus = asker.supported()
    offered = set().union(*ecus.values()) if ecus else set()
    pids = [p for p in (0x0C, 0x0D, 0x11, 0x0B, 0x10, 0x04, 0x05, 0x2F, 0x0F, 0x46) if p in offered and p in OBD_PIDS]
    if not pids:
        raise NoAnswer("The car offers no live values")
    out: dict[str, tuple[list, list]] = {OBD_PIDS[p][0]: ([], []) for p in pids}
    fast, slow = pids[:6], pids[6:]
    end, turn, said = now() + seconds, 0, ""
    while now() < end and not stop():
        for p in fast + slow[turn % len(slow):turn % len(slow) + 1] if slow else fast:
            a = now()
            v = asker.value(p)
            if v is not None:
                ts, vs = out[OBD_PIDS[p][0]]
                ts.append((a + now()) / 2)
                vs.append(float(v))
        turn += 1
        third = (end - now()) / seconds
        text = "Let it idle" if third > 0.75 or third < 0.1 else "Press the accelerator slowly, let go, and again"
        if text != said:
            say(text)
            said = text
    return {k: v for k, v in out.items() if v[0]}
