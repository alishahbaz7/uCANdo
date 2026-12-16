"""Capture studio: what is written to disk, what is asked of which vehicle, and what leaves with a share.

Everything here is made up, the VIN included: no recording of a real car belongs in this repo.
"""

from __future__ import annotations

import json
import os
import struct
import zipfile

import can
import pytest

from ucando import logstore
from ucando.capture import catalogue, photos, qr, report
from ucando.capture.recorder import Clock, ClockMap, Recorder
from ucando.capture.repository import Repository
from ucando.capture.session import Session, new_folder, safe_name

VIN = "MA3FAKE00S1234567"
CAR = {"make": "Testa", "model": "Uno", "variant": "ZX", "fuel": "petrol", "gearbox": "manual", "body": "car", "key": "key",
       "vin": VIN, "registration": "XX 00 TEST 0001", "year": "2026"}
PEOPLE = {"person": "Somebody", "place": "Somewhere", "customer": "Someone", "purpose": "Trying out", "note": "Private words"}


def msg(arb, data, t, ext=False, **kw):
    return can.Message(arbitration_id=arb, is_extended_id=ext, data=data, timestamp=t, **kw)


def a_session(repo: str, car=CAR, people=PEOPLE, now=1_800_000_000.0) -> Session:
    return Session.create(new_folder(repo, car, now), dict(car), dict(people), now)


def jpeg(place: bool = True, turn: int = 6) -> bytes:
    """The smallest file a camera could have written: EXIF with time, orientation and a GPS block."""
    when = b"2026:12:16 10:30:00\0"
    n = 3 if place else 2
    tags = struct.pack(">HHII", 0x0112, 3, 1, turn << 16) + struct.pack(">HHII", 0x0132, 2, 20, 8 + 2 + 12 * n + 4)
    if place:
        tags += struct.pack(">HHII", 0x8825, 4, 1, 8 + 2 + 12 * n + 4 + 20)
    tiff = b"MM\0*\0\0\0\x08" + struct.pack(">H", n) + tags + b"\0\0\0\0" + when + (b"GPSDATA-12.97N-77.59E" if place else b"")
    app1 = b"Exif\0\0" + tiff
    return b"\xff\xd8\xff\xe1" + struct.pack(">H", len(app1) + 2) + app1 + b"\xff\xda\0\x02PICTURE\xff\xd9"


# ----- the recorder -----------------------------------------------------------
def test_what_was_on_the_bus_is_what_is_in_the_file(tmp_path):
    clock, parts = Clock(), []
    at = [clock.now()]
    clock.now = lambda: at[0]                                               # a bus cannot be faster than time
    rec = Recorder(str(tmp_path / "recordings"), {"id": "t1", "name": "OBD"}, clock, on_part=lambda p: parts.append(dict(p)))
    rec.start()
    t0, sent = clock.now(), []
    for i in range(300):
        ext = i % 3 == 0
        m = msg(0x18FEF100 if ext else 0x120, bytes([i & 255] * (i % 8 + 1)), t0 + i * 0.01, ext)
        sent.append((m.arbitration_id, ext, bytes(m.data)))
        at[0] = m.timestamp + 0.002
        rec.consume(m)
    at[0] += 0.05
    cut = rec.begin_cut(str(tmp_path / "tests" / "01 Brake.trc"))
    for i in range(50):
        at[0] = cut.t0 + 0.004 + i * 0.001
        rec.consume(msg(0x200, b"\x01\x02", at[0] - 0.002))
    tr = rec.end_cut()
    rec.stop()
    st = logstore.load(parts[-1] and os.path.join(tmp_path, "recordings", parts[-1]["file"]), use_cache=False)
    got = [(st.ids[i], bool(st.flags[i] & 1), st.payload(i)) for i in range(300)]
    assert got == sent
    assert st.t[299] - st.t[0] == pytest.approx(2.99, abs=0.0005)          # the adapter's own spacing
    assert abs(st.t[0] - t0) < 0.05                                         # on this PC's clock, not 1970 or UTC
    assert tr.ids[(0x200, False)].count == 50
    one = logstore.load(str(tmp_path / "tests" / "01 Brake.trc"), use_cache=False)
    assert len(one) == 50 and parts[-1]["frames"] == 350


def test_an_adapter_that_counts_from_boot_lands_on_the_session_clock():
    m = ClockMap()
    wall = 1_800_000_000.0
    assert m.map(131.4, wall) == pytest.approx(wall, abs=1e-3)
    assert m.map(131.9, wall + 0.6) == pytest.approx(wall + 0.5, abs=1e-3)  # late by 0.1 s: the spacing wins
    assert m.map(0.5, wall + 9) == pytest.approx(wall + 9, abs=1e-3)        # plugged in again: a new zero
    assert m.map(0.4, wall + 9.1) >= wall + 9                               # and time never runs backwards


def test_a_full_disk_is_said_and_loses_nothing(tmp_path):
    said = []
    rec = Recorder(str(tmp_path), {"id": "t1", "name": "OBD"}, Clock(), on_event=lambda t, k, x: said.append((k, x)))
    real, broken = rec._drain, [True]

    def drain():
        if broken[0]:
            raise OSError(28, "No space left on device")
        real()
    rec._drain = drain
    rec.start()
    rec.consume(msg(0x120, b"\x01", 1.0))
    from conftest import wait_until
    assert wait_until(lambda: any(k == "error" for k, _ in said))
    broken[0] = False
    rec.stop()
    assert sum(1 for k, _ in said if k == "error") == 1                     # once, not five times a second
    files = [f for f in os.listdir(tmp_path) if f.endswith(".trc")]
    assert len(logstore.load(str(tmp_path / files[0]), use_cache=False)) == 1


# ----- which tests for which car ----------------------------------------------
@pytest.mark.parametrize("fuel", list(catalogue.FUELS))
@pytest.mark.parametrize("gearbox", list(catalogue.GEARBOXES))
def test_every_vehicle_gets_a_plan_that_can_be_run(fuel, gearbox):
    for body in catalogue.BODIES:
        for which in catalogue.SETS:
            plan = catalogue.plan({"fuel": fuel, "gearbox": gearbox, "body": body, "key": "key"}, which=which, requests=True)
            ids = [t["id"] for g in plan for t in g["tests"]]
            assert len(ids) == len(set(ids)) and any(t["in_set"] for g in plan for t in g["tests"])
            for t in (t for g in plan for t in g["tests"]):
                steps = catalogue.script(t)
                assert all(p["say"] and p["s"] >= 0 for p in steps), t["id"]
                if t["kind"] in ("switch", "states", "level"):
                    assert steps[0]["kind"] == "rest" and steps[0]["s"] >= 10     # rest first: that is the proof
                    assert steps[0]["state"] == 0 and {p["state"] for p in steps} == set(range(len(t["states"]))), t["id"]
                if t["kind"] == "switch":
                    assert 3 <= t["cycles"] <= 10 or t.get("drive") or t["cycles"] >= 2, t["id"]


def test_only_what_the_fuel_changes_is_different():
    def ids(**v):
        return {t["id"] for g in catalogue.plan({"gearbox": "manual", "body": "car", "key": "key", **v}, which="full") for t in g["tests"]}
    petrol, cng, both, ev = ids(fuel="petrol"), ids(fuel="cng"), ids(fuel="petrol_cng"), ids(fuel="ev", gearbox="single")
    common = petrol & cng & both & ev
    assert {"door_driver", "brake", "belt_driver", "low_beam", "ignition"} <= common
    assert len(common) > 25
    assert petrol <= both and cng <= both and both - petrol - cng        # both fuels, and the changeover between them
    assert ev - petrol and petrol - ev


def test_the_gears_are_the_ones_this_car_has():
    plan = catalogue.plan({"fuel": "diesel", "gearbox": "manual", "gears": "N, 1, 2, 3, 4, 5, 6, R"}, which="full")
    gear = next(t for g in plan for t in g["tests"] if t.get("from") == "gears")
    assert [s["name"] for s in gear["states"]] == ["N", "1", "2", "3", "4", "5", "6", "R"]
    assert gear["order"][:5] == [0, 1, 0, 2, 0]                           # through neutral, as a gearbox is used


def test_a_test_of_ones_own():
    t = catalogue.custom_test({"title": "Horn  relay", "states": "Off, On", "cycles": 99}, set())
    assert (t["id"], t["signal"], t["cycles"], t["kind"]) == ("own_horn_relay", "HornRelay", 20, "switch")
    assert catalogue.custom_test({"title": "Horn relay"}, {"own_horn_relay"})["id"] == "own_horn_relay_2"
    with pytest.raises(ValueError):
        catalogue.custom_test({"title": " "}, set())


# ----- the folder -------------------------------------------------------------
def test_a_name_is_never_a_path():
    assert "\\" not in safe_name("..\\..\\Windows") and safe_name("a/b:c*?") == "a b c"
    assert safe_name("CON") == "_CON" and safe_name("...") == "Unknown" and safe_name("") == "Unknown"


def test_the_repository_lists_what_lies_in_the_folder(tmp_path):
    repo = Repository(str(tmp_path))
    s = a_session(str(tmp_path))
    assert os.path.relpath(s.folder, tmp_path).split(os.sep)[:2] == ["Testa", "Uno"]
    assert [r["id"] for r in repo.sessions()] == [s.id]
    assert repo.sessions("uno petrol") and repo.sessions(VIN.lower()) and not repo.sessions("diesel")
    s.vehicle["model"] = "Due"
    s.save()
    repo.place(s)
    assert os.path.isfile(os.path.join(tmp_path, "Testa", "Due", os.path.basename(s.folder), "session.json"))
    assert not os.path.exists(tmp_path / "Testa" / "Uno")                  # no empty folders left behind
    gone = repo.remove(s.id)
    assert not repo.sessions() and os.path.isfile(os.path.join(gone, "session.json"))     # moved, not deleted


def test_a_recording_cut_off_by_a_crash_is_closed_when_the_session_opens(tmp_path):
    s = a_session(str(tmp_path))
    tap = s.set_tap({"name": "OBD"})
    parts = []
    rec = Recorder(s.path("recordings", tap["folder"]), tap, Clock(), on_part=lambda p: (parts.append(p), s.set_part(p)))
    for i in range(20):
        rec.consume(msg(0x120, bytes([i]), 10 + i * 0.01))
    rec._drain()
    rec._part.flush(True)                                                  # and here the power goes
    again = Session.open(s.folder)
    p = again.data["parts"][0]
    assert p["frames"] == 20 and p["mended"] and p["t1"] >= p["t0"]
    assert "cut off" in again.events()[0]["text"]
    rec._part.close()


def test_a_session_of_a_newer_ucando_is_not_half_opened(tmp_path):
    s = a_session(str(tmp_path))
    s.data["format"] = 99
    s.save()
    with pytest.raises(ValueError, match="newer uCANdo"):
        Session.open(s.folder)


def test_nothing_outside_the_session_can_be_asked_for(tmp_path):
    s = a_session(str(tmp_path))
    with pytest.raises(ValueError):
        s.inside("photos", "..", "..", "..", "other.txt")


def test_a_redo_keeps_the_first_try(tmp_path):
    s = a_session(str(tmp_path))
    for n, state in ((1, "check"), (2, "done")):
        s.add_attempt({"n": n, "test": "brake", "title": "Brake pedal", "state": state, "text": "", "taps": ["t1"]})
    s.add_attempt({"n": 3, "test": "brake", "title": "Brake pedal", "state": "stopped", "text": "", "taps": ["t1"]})
    first, second, third = s.data["tests"]
    assert first["replaced"] and not second.get("replaced")                # a cancelled third try replaces nothing
    assert s.states(["t1"])["brake"]["n"] == 2


def test_the_same_car_is_known_by_its_vin_and_the_model_by_its_bus(tmp_path):
    repo = Repository(str(tmp_path))
    old = a_session(str(tmp_path))
    old.set_tap({"name": "OBD"})["ids"] = [f"{i:03X}" for i in range(0x100, 0x120)]
    old.save()
    assert repo.known("new", {"vin": VIN.lower()}, [], set())[0]["same"] == "car"
    ids = {f"{i:03X}" for i in range(0x100, 0x11F)}
    assert repo.known("new", {"vin": "MA3FAKE00S7654321"}, [], ids)[0]["same"] == "model"
    assert repo.known("new", {}, [], {"7FF"}) == []


# ----- photos -----------------------------------------------------------------
def test_a_photo_says_when_and_loses_where():
    raw = jpeg()
    assert photos.kind(raw) == "jpg" and photos.taken(raw) == "2026-12-16 10:30:00"
    clean = photos.without_place(raw)
    assert b"GPSDATA" not in clean and b"PICTURE" in clean
    assert photos._read(clean) == ("", 6)                                   # which way is up stays
    assert photos.kind(b"MZ\x90\0" + b"\0" * 20) is None                    # a program called photo.jpg is not one


# ----- sharing ----------------------------------------------------------------
@pytest.fixture
def full(tmp_path):
    """A session with one of everything a car or a person could be recognised by."""
    s = a_session(str(tmp_path / "a"))
    tap = s.set_tap({"name": "OBD", "note": "Private words"})
    rec = Recorder(s.path("recordings", tap["folder"]), tap, Clock(), on_part=s.set_part)
    for i in range(30):
        rec.consume(msg(0x120, bytes([i]), 10 + i * 0.01))
        rec.consume(msg(0x500, VIN[:8].encode(), 10.005 + i * 0.01))
        rec.consume(msg(0x18DAF110, VIN[8:16].encode(), 10.006 + i * 0.01, True))
    rec._drain()
    rec._end_part()
    s.data["vins"] = [{"vin": VIN, "ids": ["500", "18DAF110"], "maker": "Maruti Suzuki"}]
    s.data["requests"] = {"allowed": True, "by": "Somebody"}
    s.add_photo("cluster_start", "Cluster at the start", jpeg(), "jpg", 1_800_000_000.0)
    s.add_photo("vin_plate", "VIN plate", jpeg(), "jpg", 1_800_000_001.0)
    s.add_reading({"t": 1_800_000_000.0, "values": [{"key": "odometer", "label": "Odometer", "value": "40241", "unit": "km"}],
                   "note": "Private words"}, {"t1": {"500": VIN[:8].encode().hex(), "120": "00"}})
    s.event(1_800_000_000.0, "vin", f"The car says its VIN: {VIN}", "t1")
    s.event(1_800_000_000.0, "note", "Private words", "t1")
    s.event(1_800_000_000.0, "result", "Brake pedal: Seen 5 of 5", "t1")
    s.save()
    report.write(s)
    return s, Repository(str(tmp_path / "a")), tmp_path


def test_a_share_without_private_details_holds_none_of_them(full):
    s, repo, _ = full
    out = repo.share(s.id)
    with zipfile.ZipFile(out["path"]) as z:
        names = z.namelist()
        everything = b"".join(z.read(n) for n in names)
    for secret in (VIN, "XX 00 TEST", "Somebody", "Somewhere", "Someone", "Private words", "Trying out", "GPSDATA",
                   VIN[:8].encode().hex(" ").upper(), VIN[8:16].encode().hex(" ").upper(), VIN[:8].encode().hex()):
        assert secret.encode() not in everything, secret
    assert b"Seen 5 of 5" in everything and b"40241" in everything          # what it is for is still there
    assert any("Cluster" in n for n in names) and not any("VIN plate" in n for n in names)
    assert "0x500" in " ".join(out["left_out"]) and b"0120" in everything
    assert VIN in json.dumps(Session.open(s.folder).data)                   # and the session itself kept everything


def test_a_full_share_comes_back_as_the_same_session(full):
    s, repo, tmp = full
    out = repo.share(s.id, private=True)
    with pytest.raises(ValueError, match="already here"):
        repo.take_in(out["path"])
    other = Repository(str(tmp / "b"))
    got = Session.open(other.take_in(out["path"])["folder"])
    assert got.id == s.id and got.vehicle["vin"] == VIN and got.data["received"]
    part = got.data["parts"][0]
    path = got.inside("recordings", got.tap_folder(part["tap"]), part["file"])
    assert len(logstore.load(path, use_cache=False)) == 90
    assert [r["id"] for r in other.sessions()] == [s.id]
    assert not [d for d in os.listdir(tmp / "b") if d.startswith("_incoming")]


def test_a_shared_trace_still_opens_after_the_vin_frames_were_taken_out(full):
    s, repo, tmp = full
    other = Repository(str(tmp / "b"))
    got = Session.open(other.take_in(repo.share(s.id)["path"])["folder"])
    part = got.data["parts"][0]
    st = logstore.load(got.inside("recordings", got.tap_folder(part["tap"]), part["file"]), use_cache=False)
    assert set(st.ids) == {0x120} and len(st) == 30


def test_the_tests_only_share_says_that_the_recording_is_missing(full):
    s, repo, _ = full
    out = repo.share(s.id, recordings=False)
    with zipfile.ZipFile(out["path"]) as z:
        assert not [n for n in z.namelist() if n.startswith("recordings/")]
    assert any("whole recording" in x for x in out["left_out"])
    assert repo.shared()[0]["name"] == out["name"]
    with pytest.raises(ValueError):
        repo.shared_path("..\\session.zip")


@pytest.mark.parametrize("name", ["../outside.txt", "..\\outside.txt", "C:/outside.txt", "/outside.txt", "a/../../outside.txt"])
def test_a_zip_cannot_write_outside_its_folder(tmp_path, name):
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad, "w") as z:
        z.writestr("session.json", json.dumps({"id": "abcd", "vehicle": {"make": "X", "model": "Y"}}))
        z.writestr(zipfile.ZipInfo(name), "gotcha")
    repo = Repository(str(tmp_path / "repo"))
    with pytest.raises(ValueError, match="outside"):
        repo.take_in(str(bad))
    assert not list(tmp_path.rglob("outside.txt")) and not repo.sessions()


def test_what_is_not_a_session_is_named(tmp_path):
    repo = Repository(str(tmp_path / "repo"))
    plain = tmp_path / "x.zip"
    plain.write_bytes(b"not a zip")
    with pytest.raises(ValueError, match="not a zip"):
        repo.take_in(str(plain))
    with zipfile.ZipFile(plain, "w") as z:
        z.writestr("readme.txt", "hello")
    with pytest.raises(ValueError, match="not a Capture studio session"):
        repo.take_in(str(plain))
    with zipfile.ZipFile(plain, "w") as z:
        z.writestr("session.json", json.dumps({"id": "../../x", "vehicle": {}}))
    with pytest.raises(ValueError, match="cannot be read"):
        repo.take_in(str(plain))


def test_two_cars_of_one_model_are_compared_test_by_test(tmp_path):
    repo = Repository(str(tmp_path))
    ids = []
    for start in (17, 17, 40):
        s = a_session(str(tmp_path))
        s.set_tap({"name": "OBD"})["ids"] = ["120"]
        place = {"id": 0x120, "ext": False, "id_hex": "120", "start": start, "length": 1, "byte": start // 8, "bit": 7 - start % 8,
                 "kind": "switch", "size": 8, "order": "big_endian", "values": {}, "also": [], "cycles": 5}
        s.add_attempt({"n": 1, "test": "brake", "title": "Brake pedal", "state": "done", "text": "", "taps": ["t1"],
                       "results": {"t1": {"verdict": "done", "answers": [place]}}})
        ids.append(s.id)
    assert repo.compare(ids[0], ids[1])["rows"][0]["verdict"] == "same"
    assert repo.compare(ids[0], ids[2])["rows"][0]["verdict"] == "other"


# ----- the QR code, read back the way a phone does ----------------------------
def read_qr(m: list[list[int]]) -> str:
    """A reader written from the standard, not from the encoder: format bits, mask, zigzag, blocks."""
    n = len(m)
    version = (n - 17) // 4
    for r0, c0 in ((0, 0), (0, n - 7), (n - 7, 0)):
        assert [m[r0 + 3][c0 + i] for i in range(7)] == [1, 0, 1, 1, 1, 0, 1]
    fmt = 0
    for r, c in [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8), (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8)]:
        fmt = fmt << 1 | m[r][c]
    fmt ^= 0b101010000010010
    assert fmt >> 13 == 0, "not level M"
    mask = fmt >> 10 & 7
    rule = [lambda i, j: (i + j) % 2, lambda i, j: i % 2, lambda i, j: j % 3, lambda i, j: (i + j) % 3,
            lambda i, j: (i // 2 + j // 3) % 2, lambda i, j: (i * j) % 2 + (i * j) % 3,
            lambda i, j: ((i * j) % 2 + (i * j) % 3) % 2, lambda i, j: ((i + j) % 2 + (i * j) % 3) % 2][mask]
    centre = {1: 99, 2: 18, 3: 22, 4: 26, 5: 30, 6: 34}[version]

    def reserved(r, c):
        return (r < 9 and (c < 9 or c >= n - 8)) or (r >= n - 8 and c < 9) or r == 6 or c == 6 or \
            (abs(r - centre) <= 2 and abs(c - centre) <= 2)
    bits, c, up = [], n - 1, True
    while c > 0:
        if c == 6:
            c -= 1
        for r in (reversed(range(n)) if up else range(n)):
            for cc in (c, c - 1):
                if not reserved(r, cc):
                    bits.append(m[r][cc] ^ (rule(r, cc) == 0))
        c, up = c - 2, not up
    words = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits) - 7, 8)]
    sizes = {1: [16], 2: [28], 3: [44], 4: [32, 32], 5: [43, 43], 6: [27] * 4}[version]
    data = [w for k in range(len(sizes)) for w in words[k:sum(sizes):len(sizes)]]
    stream = "".join(f"{w:08b}" for w in data)
    assert stream[:4] == "0100"
    size = int(stream[4:12], 2)
    return bytes(int(stream[12 + 8 * i:20 + 8 * i], 2) for i in range(size)).decode()


@pytest.mark.parametrize("text", ["A", "http://192.168.1.4:8766/p/abcDEF123_-x", "http://192.168.137.1:8866/p/AAAAAAAAAAAA",
                                  "x" * 60, "y" * 84, "z" * 106])
def test_the_qr_code_reads_back(text):
    assert read_qr(qr.matrix(text)) == text


def test_the_qr_code_says_when_it_is_too_long():
    with pytest.raises(ValueError):
        qr.matrix("x" * 200)
