"""A made-up car that does what Capture studio asks for: the virtual adapter's other end.

To learn the studio without a vehicle, and for the tests: it sends a small, believable bus (rolling
counters, noise, a checksum that flips with its signals, a VIN in three parts), follows the prompt of
the running test about as fast as a person does, and answers questions as an engine ECU would.
Everything in it is invented, the VIN included.
"""

from __future__ import annotations

import math
import threading
from typing import Optional

import can

VIN = "MA3FAKE00S1234567"

#: test -> what changes: (name of the state, value in each state of the test)
FOLLOWS = {
    "door_driver": ("door_fl", (0, 1)), "door_passenger": ("door_fr", (0, 1)), "door_rear_left": ("door_rl", (0, 1)),
    "door_rear_right": ("door_rr", (0, 1)), "tailgate": ("boot", (0, 1)), "lock_switch": ("locked", (0, 1)),
    "lock_key": ("locked", (0, 1)), "brake": ("brake", (0, 1)), "parking_brake": ("hand", (0, 1)),
    "belt_driver": ("belt", (0, 1)), "clutch": ("clutch", (0, 1)), "low_beam": ("low", (0, 1)), "ind_left": ("left", (0, 1)),
    "ac": ("ac", (0, 1)), "ignition": ("ign", (0, 1, 2)), "accelerator": ("pedal", (0, 100, 200)),
    "speeds": ("speed", (0, 10, 20, 30)), "rpm": ("rpm", (800, 1500, 2000, 3000)), "engine": ("ign", (1, 2)),
    "gear": ("gear", (0, 1, 2, 3, 4, 5, 6)), "ready": ("ign", (1, 2)),
}


class PracticeCar:
    """*send(msg)* puts a frame on the bus, or straight into a recorder. *miss* makes the person
    leave out one cycle of that test, so a "Check" can be seen too."""

    def __init__(self, studio, send, *, taps: bool = True, delay: float = 0.7, miss: str = "", rate: float = 1.0):
        self.studio, self.send, self.taps, self.delay, self.miss, self.rate = studio, send, taps, delay, miss, rate
        self.s = {"ign": 1, "odo": 402410, "rpm": 0, "speed": 0, "temp": 88, "fuel": 120}
        self._n = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._seq = -1
        self._at = 0.0
        self._acted = True
        self.asleep = False
        self._was = 0.0
        self._bus: Optional[can.BusABC] = None

    @classmethod
    def on_bus(cls, studio, channel: str, **kw) -> "PracticeCar":
        """The car on the virtual bus *channel*, with its own connection to it."""
        bus = can.Bus(interface="virtual", channel=channel)
        car = cls(studio, bus.send, **kw)
        car._bus = bus
        threading.Thread(target=car._listen, name="practice-ecu", daemon=True).start()
        car.start()
        return car

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="practice-car", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)
        if self._bus:
            self._bus.shutdown()

    # ----- the person ------------------------------------------------------
    def _obey(self, now: float) -> None:
        st = self.studio.runner.status()
        if st["seq"] != self._seq:
            self._seq, self._at, self._acted = st["seq"], now, False
        if self._acted or not st.get("running") or now - self._at < self.delay:
            return
        self._acted = True
        self.asleep = st.get("until") == "silent"
        name, vals = FOLLOWS.get(st.get("test"), ("", ()))
        state = st.get("state", 0)
        if name and state < len(vals) and not (self.miss == st.get("test") and st.get("cycle") == 3):
            self.s[name] = vals[state]
        if self.taps and st.get("wait") and not self.asleep:             # a bus falls asleep by itself
            self.studio.runner.tap()

    # ----- the car ---------------------------------------------------------
    def _run(self) -> None:
        clock = self.studio.clock
        while not self._stop.wait(0.01 / min(self.rate, 2.0)):
            now = clock.now()
            self._obey(now)
            self._move(now)
            if not self.asleep:
                self.frames(now)

    def _move(self, now: float) -> None:
        """What goes on by itself: a pressed accelerator while the car is asked, and the kilometres."""
        dt, self._was = min(1.0, max(0.0, now - self._was)), now
        test = self.studio.runner.status().get("test")
        if test == "obd_compare":
            self.s["pedal"] = round(100 + 100 * math.sin(now / 2.5))
            self.s["rpm"] = round(self.s["rpm"] + (800 + self.s["pedal"] * 11 - self.s["rpm"]) * min(1.0, dt * 1.2))   # an engine lags
        elif test in ("distance", "pull_away"):
            self.s["speed"] = 36
        self.s["odo"] += self.s.get("speed", 0) * dt / 360            # tenths of a kilometre

    # ----- its engine ECU --------------------------------------------------
    _PIDS = (0x05, 0x0C, 0x0D, 0x11, 0x2F, 0x51)

    def _listen(self) -> None:
        while not self._stop.is_set():
            try:
                msg = self._bus.recv(0.2)
            except Exception:                                # shut down while waiting
                return
            if msg is not None and msg.arbitration_id in (0x7DF, 0x7E0) and not msg.is_extended_id:
                self.answer(bytes(msg.data))

    def answer(self, d: bytes) -> None:
        """One question, answered the way a car does: short at once, long after the go-ahead."""
        def out(data: bytes) -> None:
            self.send(can.Message(arbitration_id=0x7E8, is_extended_id=False, data=data.ljust(8, b"\xAA")))
        if not d or self.asleep:
            return
        if d[0] >> 4 == 3 and self._long:
            for i in range(0, len(self._long), 7):
                out(bytes([0x21 + i // 7]) + self._long[i:i + 7])
            self._long = b""
            return
        ask, g = d[1:1 + (d[0] & 15)], self.s.get
        if ask == b"\x01\x00":
            out(bytes([6, 0x41, 0]) + sum(1 << (32 - p) for p in (*self._PIDS, 32) if p <= 32).to_bytes(4, "big"))
        elif ask[:1] == b"\x01" and len(ask) == 2:
            rpm = (g("rpm", 0) or 800) * 4
            body = {0x05: [g("temp", 0) + 40], 0x0C: [rpm >> 8, rpm & 255], 0x0D: [int(g("speed", 0))], 0x11: [g("pedal", 0)],
                    0x20: list(sum(1 << (64 - p) for p in (*self._PIDS, 64) if 32 < p <= 64).to_bytes(4, "big")),
                    0x40: list(sum(1 << (96 - p) for p in self._PIDS if 64 < p <= 96).to_bytes(4, "big")),
                    0x2F: [g("fuel", 0)], 0x51: [1]}.get(ask[1])
            if body is not None:
                out(bytes([2 + len(body), 0x41, ask[1], *body]))
        elif ask == b"\x09\x02":
            full = b"\x49\x02\x01" + VIN.encode()
            self._long = full[6:]
            out(bytes([0x10, len(full)]) + full[:6])
        elif ask[:1] in (b"\x03", b"\x07", b"\x0a"):
            out(b"\x04\x43\x01\x01\x71" if ask == b"\x03" else bytes([2, ask[0] + 0x40, 0]))
        else:
            out(bytes([3, 0x7F, ask[0] if ask else 0, 0x11]))

    _long = b""

    def _tx(self, arb: int, data: bytes, now: float) -> None:
        self.send(can.Message(arbitration_id=arb, is_extended_id=False, data=data, timestamp=now))

    def frames(self, now: float) -> None:
        self._n += 1
        n, g = self._n, self.s.get
        noise = (n * 1103515245 + 12345) >> 8 & 0xFFFF
        body = bytes([g("door_fl", 0) << 4 | g("door_fr", 0) << 5 | g("door_rl", 0) << 6 | g("door_rr", 0) << 7 | g("boot", 0),
                      g("locked", 0) << 2, g("belt", 0) << 3 | g("hand", 0), 0, 0x55, 0])
        self._tx(0x1F0, body + bytes([n & 15, sum(body) + n & 0xFF]), now)
        if n % 2 == 0:
            self._tx(0x120, bytes([noise & 0xFF, noise >> 8, g("brake", 0) << 6, g("pedal", 0), 0, n & 3, 0, 0xA5]), now)
            rpm = (g("rpm", 0) or (800 if g("ign", 0) == 2 else 0)) * 4 + (noise & 7 if g("ign", 0) == 2 else 0)
            self._tx(0x130, rpm.to_bytes(2, "big") + bytes([g("clutch", 0), 0, 0, 0, 0, n & 0xFF]), now)
            self._tx(0x140, round(g("speed", 0) * 32).to_bytes(2, "big") + bytes([0, 0, 0, 0, 0, n >> 1 & 0xFF]), now)
        if n % 10 == 0:
            blink = g("left", 0) and int(now * 3) % 2
            self._tx(0x210, bytes([g("low", 0) << 1, blink << 5, g("ac", 0), g("gear", 0) << 4, g("ign", 0), 0, 0, 0]), now)
            self._tx(0x300, int(g("odo", 0)).to_bytes(3, "big") + bytes([g("temp", 0) + 40, g("fuel", 0), 0, 0, 0]), now)
            self._tx(0x310, bytes([noise & 0xFF, 1, 2, 3, 4, 5, 6, 7]), now)
            self._tx(0x320, bytes([0x10, 0x20, 0x30, 0x40, 0, 0, 0, 0]), now)
            self._tx(0x330, bytes([noise >> 8, noise & 0xFF, 0, 0]), now)
        if n % 20 == 0:
            k = n // 20 % 3
            part = ("\0" + VIN).encode()[k * 6:k * 6 + 6]
            self._tx(0x500, bytes([0x75, k + 1]) + part, now)
