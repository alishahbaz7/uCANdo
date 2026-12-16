"""Capture studio: does the check find the signal, and does it say so honestly when there is none?

The bus here is made up. Every case is one that a real recording taught us: counters that move in
time with a person, a checksum that flips with its signal, a blinking lamp, a person who was slow.
"""

from __future__ import annotations

import pytest

from ucando.capture import buscheck, catalogue, check, values, vinfind

BRAKE = {"id": "brake", "title": "Brake pedal", "kind": "switch", "cycles": 5, "signal": "BrakePedal",
         "states": [{"name": "Released", "say": "Let go"}, {"name": "Pressed", "say": "Press"}]}


def play(test: dict, payloads, *, late: float = 0.6, pace: str = "normal", skip_cycle: int = 0):
    """Run a test's own script over a made-up bus. *payloads(t, state)* -> {ID: bytes}, every 20 ms."""
    tr, steps = check.Tracker(), []
    t, state = 100.0, 0
    for p in catalogue.script(test, pace):
        a, b = t, t + p["s"]
        old = state
        new = old if skip_cycle and p["cycle"] == skip_cycle and p["kind"] == "act" else p["state"]
        while t < b:
            state = new if t - a >= late or p["kind"] != "act" else old
            for arb, data in payloads(t, state).items():
                tr.feed(t, arb, False, data)
            t += 0.02
        steps.append(check.Step(p["kind"], p["state"], a, b, tr.tail(b - 1.0)))
    return tr, steps


def busy(t: float, state: int, at=lambda s: s << 6) -> dict[int, bytes]:
    """A counter, a fast measurement, a slow clock, a constant frame - and the signal in 0x120."""
    n = int(t * 50)
    noise = (n * 1103515245 + 12345) >> 8 & 0xFFFF
    sig = at(state)
    return {0x120: bytes([noise & 255, noise >> 8, sig, 0, 0, n & 15, 0, (sig + n) & 255]),
            0x200: bytes([n >> 8 & 255, n & 255, int(t) & 255, 0x55]), 0x300: b"\x01\x02\x03\x04",
            0x310: bytes([int(t / 3) % 2, 0, 0, 0])}


def test_the_brake_is_found_where_it_is_and_counted():
    tr, steps = play(BRAKE, busy)
    r = check.evaluate(BRAKE, tr, steps, 5, [])
    assert r["verdict"] == "done" and r["text"] == "Seen 5 of 5"
    a = r["answers"][0]
    assert (a["id_hex"], a["byte"], a["bit"], a["length"]) == ("120", 2, 6, 1)
    assert a["values"] == {"Released": 0, "Pressed": 1}


def test_a_signal_that_is_low_when_active_reads_the_right_way_round():
    tr, steps = play(BRAKE, lambda t, s: busy(t, s, lambda s: (1 - s) << 6))
    a = check.evaluate(BRAKE, tr, steps, 5, [])["answers"][0]
    assert a["values"] == {"Released": 1, "Pressed": 0}


def test_a_two_bit_state_is_one_field():
    tr, steps = play(BRAKE, lambda t, s: busy(t, s, lambda s: 0b10 if s else 0b01))
    a = check.evaluate(BRAKE, tr, steps, 5, [])["answers"][0]
    assert (a["byte"], a["length"], a["values"]) == (2, 2, {"Released": 1, "Pressed": 2})


def test_nothing_on_the_bus_is_said_not_guessed():
    tr, steps = play(BRAKE, lambda t, s: busy(t, 0))
    r = check.evaluate(BRAKE, tr, steps, 5, [])
    assert r["verdict"] == "nochange" and not r["answers"]


def test_a_missing_cycle_is_a_check_not_a_done():
    tr, steps = play(BRAKE, busy, skip_cycle=3)
    r = check.evaluate(BRAKE, tr, steps, 5, [])
    assert r["verdict"] == "check" and r["seen"] == 4 and "asked 5" in r["text"]


def test_a_person_one_step_behind_is_still_found():
    """Everything happens after the step it belongs to: the steps no longer fit, the pattern does."""
    tr, steps = play(BRAKE, busy, late=2.7)
    r = check.evaluate(BRAKE, tr, steps, 5, [])
    assert r["answers"] and r["answers"][0]["id_hex"] == "120" and r["answers"][0]["byte"] == 2


def test_a_silent_bus_is_not_a_missing_signal():
    r = check.evaluate(BRAKE, check.Tracker(), [], 5, [])
    assert r["verdict"] == "check" and "silent" in r["text"]


def test_what_moves_in_every_other_test_is_ruled_out():
    """A lamp that goes on with the doors follows the door test; five other tests say it always does."""
    tr, steps = play(BRAKE, busy)
    others = [{"120": set(range(16, 24))} for _ in range(5)]
    r = check.evaluate(BRAKE, tr, steps, 5, others)
    assert all(a["id_hex"] != "120" or a["byte"] != 2 for a in r["answers"])


def test_a_scan_tools_own_frames_are_never_the_answer():
    tr, steps = play(BRAKE, lambda t, s: {0x7E8: bytes([4, 0x41, 0x0C, s, 0, 0, 0, 0]), 0x300: b"\x01\x02"})
    assert check.evaluate(BRAKE, tr, steps, 5, [])["verdict"] == "nochange"


def test_a_selector_is_told_apart_position_by_position():
    gear = next(t for g in catalogue.plan({"fuel": "petrol", "gearbox": "automatic"}, which="full") for t in g["tests"]
                if t.get("from") == "gears")
    tr, steps = play(gear, lambda t, s: busy(t, s, lambda s: s << 4))
    r = check.evaluate(gear, tr, steps, catalogue.asked(gear), [])
    assert r["verdict"] == "done", r["text"]
    assert r["answers"][0]["id_hex"] == "120" and len(set(r["answers"][0]["values"].values())) == 4


def test_a_pedal_is_found_as_a_level_with_a_rough_scale():
    pedal = {"id": "accelerator", "title": "Accelerator", "kind": "level", "unit": "%", "repeat": 2, "hold": 4,
             "states": [{"name": "Released", "say": "Let go", "level": 0}, {"name": "Half", "say": "Half", "level": 50},
                        {"name": "Full", "say": "Full", "level": 100}]}
    tr, steps = play(pedal, lambda t, s: busy(t, s, lambda s: (0, 98, 201)[s]))
    r = check.evaluate(pedal, tr, steps, catalogue.asked(pedal), [])
    a = r["answers"][0]
    assert r["verdict"] == "done" and (a["id_hex"], a["byte"], a["length"]) == ("120", 2, 8)
    assert a["scale"] == pytest.approx(0.5, abs=0.02)


def test_bits_of_a_test_are_kept_for_the_tests_after_it():
    tr, _ = play(BRAKE, busy)
    act = tr.activity()
    assert 17 in act["120"] and "300" not in act


# ----- the numbers the cluster shows ------------------------------------------
def test_one_reading_is_a_candidate_and_two_different_ones_are_a_proof():
    def pays(km10):
        return {"300": (km10.to_bytes(3, "big") + b"\x80\x78\0\0\0").hex(), "120": "00112233445566", "7E8": "0441050000"}
    one = values.match("odometer", [("40241", pays(402413))])
    assert one and one[0]["id_hex"] == "300" and one[0]["grade"] != "A"
    two = values.match("odometer", [("40241", pays(402413)), ("40243", pays(402431))])
    assert two[0]["grade"] == "A" and (two[0]["start"], two[0]["length"], two[0]["scale"]) == (0, 24, 0.1)


def test_a_constant_cannot_follow_the_display():
    same = {"300": "009D31FFFFFFFFFF"}
    assert not values.match("odometer", [("40241", same), ("40243", same)])


def test_zero_is_everywhere_and_proves_nothing():
    assert values.match("speed", [("0", {"300": "0000000000000000"})]) == []


# ----- the VIN in the traffic -------------------------------------------------
def test_a_vin_in_parts_is_found_and_text_that_is_no_vin_is_not():
    vin = "MA3FAKE00S1234567"
    parts = [bytes([0x75, i + 1]) + ("\0" + vin).encode()[i * 6:i * 6 + 6] for i in range(3)]
    hit = vinfind.find({"500": parts, "120": [b"\x01\x02\x03"] * 2})
    assert [(h["vin"], h["ids"]) for h in hit] == [(vin, ["500"])]
    assert vinfind.find({"500": [b"\x01SOFTWAR", b"\x02EVERSIO", b"\x03NTWOOO"]}) == []


# ----- is this bus worth recording? -------------------------------------------
@pytest.mark.parametrize("want, kw", [
    ("Healthy", {"counts": {(i, False): 400 for i in range(0x100, 0x120)}}),
    ("No traffic", {"counts": {}}),
    ("Wrong bitrate", {"counts": {}, "errors": 900}),
    ("Only a scan tool", {"counts": {(0x7DF, False): 20, (0x7E8, False): 20}}),
    ("Nobody acknowledges", {"counts": {(0x120, False): 30000}}),
    ("Very little traffic", {"counts": {(0x120, False): 80, (0x121, False): 80}}),
    ("Many errors", {"counts": {(i, False): 100 for i in range(0x100, 0x120)}, "errors": 900}),
    ("Adapter lost", {"counts": {}, "read_error": "gone"}),
])
def test_the_bus_check_has_a_word_for_every_afternoon_lost(want, kw):
    r = buscheck.judge(seconds=8.0, **kw)
    assert r["verdict"] == want and r["text"]
    assert r["do"] or r["level"] == "ok"                     # trouble always comes with what to do


def test_a_bitrate_is_only_believed_when_it_was_read_clearly():
    assert buscheck.best_bitrate([{"bitrate": 500_000, "frames": 0, "errors": 300},
                                  {"bitrate": 250_000, "frames": 900, "errors": 1}]) == 250_000
    assert buscheck.best_bitrate([{"bitrate": 500_000, "frames": 3, "errors": 0}]) is None


def test_two_answers_that_moved_together_prove_neither():
    from ucando.capture.findings import grade
    a = {"kind": "follows", "r": 0.998}
    assert grade({}, a)[0] == "A" and grade({}, {**a, "rival": "Engine RPM"})[0] == "C"


def test_a_fit_over_two_bytes_lets_go_of_the_one_that_is_not_part_of_it():
    import math
    import random
    rng = random.Random(7)
    level = [round(120 + 100 * math.sin(i / 25)) for i in range(400)]
    still = [bytes([7, v]) for v in level]
    assert values.trim(still, 0, 16, "big_endian", 0.4, 0) == (8, 8, "big_endian", 0.4, pytest.approx(0.4 * 256 * 7))
    noisy = [bytes([rng.randrange(256), v]) for v in level]
    start, length, _, scale, _ = values.trim(noisy, 0, 16, "little_endian", 0.4 / 256, 0)
    assert (start, length) == (8, 8) and scale == pytest.approx(0.4)
    rpm = [round((2000 + 1200 * math.sin(i / 25)) * 4).to_bytes(2, "big") for i in range(400)]
    assert values.trim(rpm, 0, 16, "big_endian", 0.25, 0)[:2] == (0, 16)
    assert values.trim(rpm[::12], 0, 16, "big_endian", 0.25, 0)[:2] == (0, 16)      # also when it is sent rarely
    slow = [(9000 + i // 3 + rng.randrange(8)).to_bytes(2, "big") for i in range(4000)]
    assert values.trim(slow, 0, 16, "big_endian", 0.25, 0)[:2] == (0, 16)           # or barely moves, and trembles


def test_a_measured_scale_becomes_the_one_a_maker_would_choose():
    raws = list(range(3200, 12000, 100))
    assert values.usual(0.25008, 0.3, raws) == (0.25, 0.0)
    assert values.usual(1.002, -40.1, list(range(40, 140))) == (1.0, -40.0)
    assert values.usual(0.3311, 12.345, raws) == (0.3311, 12.35)             # near nothing usual: left as measured
