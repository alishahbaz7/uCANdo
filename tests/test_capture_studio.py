"""Capture studio, end to end: the practice car on the virtual bus, a person who follows the prompts,
and every button pressed over REST as the page does it.

A test that takes 55 seconds at the car takes about 6 here: the session clock runs faster. The
recordings therefore carry the time of arrival, not the virtual bus's own.
"""

from __future__ import annotations

import io
import json
import os
import socket
import time
import urllib.error
import urllib.request
import zipfile

import can
import cantools
import pytest
from conftest import wait_until
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ucando import logstore, txproject
from ucando.bus_manager import BusManager
from ucando.capture import buscheck, practice, recorder, requests
from ucando.capture.api import router
from ucando.capture.studio import Studio
from ucando.config import Config
from ucando.hal import can_listen_only, create_interface
from ucando.logger import CanLogger
from ucando.oem_db import OemDatabase
from ucando.replay import TxEngine

WEB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")
CAR = {"make": "Testa", "model": "Uno", "fuel": "petrol", "gearbox": "manual", "body": "car", "key": "key"}
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 40
RATE = 9.0


class Rig:
    """A studio of its own behind its own small server, and what it handed to the rest of the app."""

    def __init__(self, tmp_path, storage, channel):
        self.bus, self.channel, self.tmp = BusManager(), channel, tmp_path
        self.oem, self.config = OemDatabase(storage), Config(storage)
        self.clouds, self.viewed, self.counted = [], [], []
        self.studio = Studio(bus=self.bus, config=self.config, storage=storage, oem=self.oem, data_dir=str(tmp_path),
                             count=self.counted.append)
        self.studio.clock.rate = RATE
        app = FastAPI()
        app.include_router(router(self.studio, web_dir=WEB, to_cloud=lambda n, p: self.clouds.append((n, p)),
                                  to_viewer=lambda t, n: self.viewed.append((t, n))))
        self.http = TestClient(app)

    def post(self, path, **body):
        return self.http.post("/api/studio/" + path, json=body).json()

    def good(self, path, **body):
        r = self.post(path, **body)
        assert r["ok"], r
        return r

    def get(self, path):
        return self.http.get("/api/studio/" + path).json()

    def begin(self, connect=True, **car):
        sid = self.good("create", vehicle={**CAR, **car}, people={"person": "Somebody"})["id"]
        if connect:
            self.good("connect", hw="virtual", channel=self.channel, tap={"name": "OBD port"})
            self.studio.car.taps = True                       # in the app a person presses Done
            assert wait_until(lambda: len(self.rec.live) >= 8)
        return sid

    @property
    def rec(self):
        return self.studio.recs[1]

    def run(self, test, *, timeout=40):
        n = self.good("test/start", id=test)["n"]
        assert wait_until(lambda: not self.studio.runner.running, timeout), self.studio.runner.status()
        return self.studio.need().attempt(n)


@pytest.fixture
def rig(tmp_path, storage, vchannel, monkeypatch):
    monkeypatch.setattr(buscheck, "SECONDS", 0.6)
    monkeypatch.setattr(recorder.ClockMap, "map", lambda self, ts, arrival: arrival)
    r = Rig(tmp_path, storage, vchannel)
    yield r
    r.studio.runner.cancel()
    r.studio.close()
    r.bus.disconnect()


# ----- the whole day ----------------------------------------------------------
def test_a_session_from_the_first_click_to_the_shared_file(rig):
    sid = rig.begin()
    assert wait_until(lambda: rig.rec.tap.get("check", {}).get("level") == "ok", 5), rig.rec.tap.get("check")
    assert rig.get("state")["plan"][0]["tests"] and rig.studio.badge()["title"] == "Testa Uno"

    a = rig.run("brake")
    assert (a["state"], a["text"]) == ("done", "Seen 5 of 5")
    f = next(f for f in rig.get("findings")["findings"] if f["test"] == "brake")
    assert (f["name"], f["grade"], f["where"]) == ("BrakePedal", "B", "0x120 byte 2 bit 6")

    # the test's own file holds the test: judged again from disk it says the same
    path = rig.studio.need().path("tests", "1 OBD port", a["files"]["t1"])
    st = logstore.load(path, use_cache=False)
    assert a["t0"] - 0.5 <= st.t[0] and st.t[len(st) - 1] <= a["t1"] + 0.5
    again = rig.good("test/recheck", n=a["n"]) and rig.studio.need().attempt(a["n"])
    assert again["state"] == "done" and again["results"]["t1"]["answers"][0]["id_hex"] == "120"

    # two odometer readings, kilometres apart: the only way to a grade A without asking the car
    for _ in range(2):
        key = rig.good("reading/begin")["key"]
        rig.good("reading", key=key, values={"odometer": str(int(rig.studio.car.s["odo"] / 10))}, source="Cluster")
        rig.studio.car.s["odo"] += 57
        time.sleep(0.4)
    odo = next(f for f in rig.get("findings")["findings"] if f["test"] == "")
    assert (odo["name"], odo["grade"], odo["where"]) == ("Odometer", "A", "0x300 byte 0 to 2")

    r = rig.http.post("/api/studio/photo", data={"slot": "front"}, files={"file": ("a.png", PNG)}).json()
    assert r["ok"] and rig.http.get("/api/studio/photo/1").content == PNG

    db = cantools.database.load_string(rig.http.get("/api/studio/dbc").text, "dbc")
    assert db.get_message_by_frame_id(0x120).decode(bytes([0, 0, 0x40, 0, 0, 0, 0, 0]))["BrakePedal"] == "Pressed"
    assert rig.good("to/signals") and "BrakePedal" in rig.viewed[0][0]
    assert rig.http.get("/api/studio/report.xlsx").content[:2] == b"PK"
    page = rig.http.get("/api/studio/report.html").text
    assert "Brake pedal" in page and "/api/studio/photo/1" in page
    pid = rig.good("profile")["profile_id"]
    assert rig.oem.profile_signals(pid)["messages"]

    rig.good("stop")
    assert rig.good("to/replay", what="tests")["name"] and rig.good("to/replay", what="recording")
    assert rig.good("to/cloud", what="recording") and os.path.exists(rig.clouds[0][1][0])
    rig.good("close")
    assert not rig.bus.connected and rig.studio.car is None and rig.studio.badge() is None
    row = rig.get("sessions")["sessions"][0]
    assert row["id"] == sid and row["tests"] == 1 and row["photos"] == 1 and row["person"] == "Somebody"
    folder = rig.studio.repo.find(sid)
    assert {"session.json", "events.csv", "readings.csv"} <= set(os.listdir(folder))
    assert any(x.startswith("Session report") for x in os.listdir(folder))

    out = rig.good("share", id=sid)
    data = rig.http.get("/api/studio/shared", params={"name": out["name"]}).content
    assert b"Somebody" not in b"".join(z.read(n) for z in [zipfile.ZipFile(io.BytesIO(data))] for n in z.namelist())
    assert rig.http.post("/api/studio/upload", files={"file": ("x.zip", data)}).json()["error"].startswith("This session is already here")
    rig.good("remove", id=sid)
    assert rig.http.post("/api/studio/upload", files={"file": ("x.zip", data)}).json()["id"] == sid
    assert {"captureSessions", "captureTests", "capturePhotos", "captureRecordings"} <= set(rig.counted)


# ----- the car again, on the bench ---------------------------------------------
def _play(storage, name, speed):
    """A saved scenario through the real TX engine. → ([(when it went out, id, bytes)], plan)"""
    out, tx = [], TxEngine()
    meta = tx.set_plan(txproject.load_saved(storage, name), name)
    tx.play(lambda m: out.append((time.perf_counter(), m.arbitration_id, m.is_extended_id, bytes(m.data))), speed=speed)
    assert wait_until(lambda: tx.status()["state"] == "done", 60), tx.status()
    tx.stop()
    return out, meta


def test_a_finished_session_plays_back_as_the_car(rig, storage, monkeypatch):
    """Every frame the car sent, in its order, with its bytes and its spacing, across the parts of the
    recording: judged against a witness on the bus, not against the files."""
    monkeypatch.setattr(recorder, "PART_S", 2.5 * RATE)
    heard = []
    rig.bus.add_tap(lambda m: heard.append((m.arbitration_id, m.is_extended_id, bytes(m.data))))
    sid = rig.begin()
    a = rig.run("door_driver")
    rig.good("stop")
    parts = [p for p in rig.studio.need().data["parts"]]
    frames = sum(p["frames"] for p in parts)
    rig.good("close")
    assert len(parts) >= 3 and rig.get("state")["open"] is False

    r = rig.good("to/replay", what="recording", id=sid)                # from the list: no session is open
    assert r["unfinished"] is False
    out, meta = _play(storage, r["name"], RATE)
    played = [x[1:] for x in out]
    assert len(played) == frames and meta["item_count"] == len(parts)
    start = next(i for i in range(len(heard)) if heard[i:i + 40] == played[:40])
    assert heard[start:start + len(played)] == played

    folder = os.path.join(rig.studio.repo.find(sid), "recordings", "1 OBD port")
    t = [x for p in parts for x in logstore.load(os.path.join(folder, p["file"]), use_cache=False).t]
    late = sorted(abs((o[0] - out[0][0]) - (x - t[0]) / RATE) for o, x in zip(out, t))
    assert late[len(late) // 2] < 0.02 and late[int(len(late) * 0.95)] < 0.1

    # one test alone: its own file, its own frames
    out, meta = _play(storage, rig.good("to/replay", what="tests", id=sid)["name"], 60)
    st = logstore.load(os.path.join(os.path.dirname(os.path.dirname(folder)), "tests", "1 OBD port", a["files"]["t1"]), use_cache=False)
    assert meta["item_count"] == 1 and len(out) == len(st) > 100


def test_a_replay_while_recording_says_what_is_left_out(rig, monkeypatch):
    monkeypatch.setattr(recorder, "PART_S", 1.0 * RATE)
    rig.begin()
    assert wait_until(lambda: sum(1 for p in rig.studio.need().data["parts"] if p["t1"]) >= 1, 10)
    assert rig.good("to/replay", what="recording")["unfinished"] is True
    assert rig.post("to/replay", what="recording", id="gone")["ok"] is False


def test_a_make_that_is_not_in_the_list_is_taken_and_offered_next_time(rig):
    assert "Vayve Mobility" not in rig.get("sessions")["options"]["makes"]
    sid = rig.begin(connect=False, make="  Vayve   Mobility ", model="Eva")
    assert rig.get("state")["vehicle"]["make"] == "Vayve Mobility"
    rig.good("close")
    assert "Vayve Mobility" in rig.get("sessions")["options"]["makes"]
    # a make we know is one name, however it was typed; a spelling of one's own can be put right
    rig.good("open", id=sid)
    rig.good("vehicle", vehicle={"make": "vayve mobility"}, people={})
    rig.good("vehicle", vehicle={"make": "Vayve Mobility"}, people={})
    assert rig.get("state")["vehicle"]["make"] == "Vayve Mobility"
    rig.good("vehicle", vehicle={"make": "tata"}, people={})
    assert rig.get("state")["vehicle"]["make"] == "Tata"
    assert [m for m in rig.get("sessions")["options"]["makes"] if m.lower() == "tata"] == ["Tata"]


# ----- one test ---------------------------------------------------------------
def test_a_forgotten_cycle_is_a_check_and_the_person_may_keep_it_or_do_it_again(rig):
    rig.begin()
    rig.studio.car.miss = "door_driver"
    a = rig.run("door_driver")
    assert a["state"] == "check" and a["text"] == "Seen 4 times, asked 5"
    assert rig.get("live")["last"]["state"] == "check"
    rig.good("test/result", n=a["n"], what="keep")
    assert a["state"] == "kept" and rig.get("findings")["findings"][0]["grade"] == "C"
    rig.studio.car.miss = ""
    b = rig.run("door_driver")
    assert b["state"] == "done" and a["replaced"] and "(2)" in b["files"]["t1"]
    assert [t["state"] for t in rig.get("state")["tests"]] == ["kept", "done"]


def test_stop_cancel_and_skip(rig):
    rig.begin()
    rig.good("test/start", id="brake")
    assert "A test is running" in rig.post("test/start", id="door_driver")["error"]
    assert "A test is running" in rig.post("disconnect")["error"]
    rig.good("test/cancel")
    assert wait_until(lambda: not rig.studio.runner.running)
    assert rig.get("state")["states"] == {} and rig.studio.need().attempt(1)["text"] == "Cancelled"

    rig.good("test/start", id="brake")
    assert wait_until(lambda: rig.studio.runner.status().get("cycle") == 4, 20)
    rig.good("test/stop")
    assert wait_until(lambda: not rig.studio.runner.running)
    a = rig.studio.need().attempt(2)
    assert a["asked"] == 3 and a["text"].endswith("Stopped early") and a["results"]["t1"]["seen"] >= 3

    assert rig.post("test/skip", id="horn")["error"] == "Say why"
    rig.good("test/skip", id="horn", reason="Not fitted")
    assert rig.get("state")["states"]["horn"]["reason"] == "Not fitted"


def test_a_bus_that_goes_to_sleep_ends_the_waiting(rig):
    rig.begin()
    t0 = time.perf_counter()
    a = rig.run("sleep", timeout=60)
    assert a["state"] == "recorded" and time.perf_counter() - t0 < 50
    assert any(e["kind"] == "silent" for e in rig.get("state")["events"])


def test_a_test_needs_a_recording(rig):
    rig.begin(connect=False)
    assert "Connect to the bus first" in rig.post("test/start", id="brake")["error"]
    assert "not here any more" in rig.post("test/start", id="no_such_test")["error"]


def test_a_test_of_ones_own_runs_like_any_other(rig):
    rig.begin()
    tid = rig.good("test/add", title="Cup holder", states="Shut, Open", cycles=3)["id"]
    practice.FOLLOWS[tid] = ("boot", (0, 1))
    try:
        a = rig.run(tid)
    finally:
        del practice.FOLLOWS[tid]
    assert a["state"] == "done" and a["results"]["t1"]["answers"][0]["values"] == {"Shut": 0, "Open": 1}
    rig.good("test/remove", id=tid)
    assert "own" not in {g["id"] for g in rig.get("state")["plan"]}


# ----- the connection ---------------------------------------------------------
def test_the_car_is_only_listened_to(rig):
    rig.begin()
    assert rig.bus.conn["listen_only"] and rig.get("live")["slots"][0]["listen_only"]
    with pytest.raises(RuntimeError, match="Listen-only"):
        rig.bus.send(can.Message(arbitration_id=0x123, data=b"\x01"))


def test_a_lost_adapter_is_said_and_taken_up_again(rig):
    rig.begin()
    frames = rig.rec.frames
    stuck = rig.bus.logger
    stuck.stop()                                              # nothing arrives any more, as with a pulled plug
    stuck.read_error = "The PCAN hardware was pulled"
    assert wait_until(lambda: rig.get("live")["slots"][0]["lost"], 5)
    assert "The adapter is not connected" in rig.post("test/start", id="brake")["error"]
    assert wait_until(lambda: not rig.get("live")["slots"][0]["lost"], 15)        # opened again by itself
    assert rig.bus.logger is not stuck and wait_until(lambda: rig.rec.frames > frames + 50, 5)
    kinds = [e["text"] for e in rig.get("state")["events"] if e["kind"] == "adapter"]
    assert "lost" in kinds[1] and "back after" in kinds[0]


def test_two_connections_are_judged_apart(rig):
    rig.begin()
    other = create_interface("virtual", rig.channel + "-2")
    r = rig.good("connect", slot=2, hw="virtual", channel=rig.channel + "-2", tap={"name": "Gateway"})
    assert r["tap"] == "t2"
    stop = [False]

    def second_bus():                                         # a bus on which nothing follows the brake
        n = 0
        while not stop[0]:
            other.send(can.Message(arbitration_id=0x700 + n % 5, data=bytes([n & 255, 0]), is_extended_id=False))
            n += 1
            time.sleep(0.01)
    import threading
    t = threading.Thread(target=second_bus, daemon=True)
    t.start()
    try:
        a = rig.run("brake")
    finally:
        stop[0] = True
        t.join()
        other.close()
    assert a["state"] == "done" and a["results"]["t1"]["verdict"] == "done" and a["results"]["t2"]["verdict"] == "nochange"
    assert set(a["files"]) == {"t1", "t2"}
    rig.good("disconnect", slot=2)
    assert [s["slot"] for s in rig.get("live")["slots"]] == [1] and rig.studio.car is not None


def test_the_bus_another_view_opened_can_be_recorded_as_it_is(rig):
    rig.bus.connect("virtual", rig.channel, bitrate=250_000, simulate=True)
    rig.begin(connect=False)
    assert not rig.good("record", tap={"name": "Bench"})["listen_only"]
    assert wait_until(lambda: rig.rec.frames > 50, 5)
    rig.good("close")
    assert rig.bus.connected                                  # it was not ours to close


def test_the_bitrate_is_only_searched_by_an_adapter_that_cannot_disturb(rig):
    assert "cannot listen without taking part" in rig.post("bitrate", hw="neovi", channel="1")["error"]
    assert not can_listen_only("neovi") and can_listen_only("pcan")


def test_listen_only_reaches_the_driver(monkeypatch):
    from ucando import hal
    seen = {}

    class FakeBus:
        def __init__(self, **kw):
            seen.clear()
            seen.update(kw)
    monkeypatch.setattr(hal.can, "Bus", FakeBus)
    assert hal.create_interface("pcan", "PCAN_USBBUS1", listen_only=True).listen_only
    assert seen["state"] == can.BusState.PASSIVE
    assert hal.create_interface("microchip", "COM3", listen_only=True).listen_only and seen["listen_only"] is True
    assert not hal.create_interface("pcan", "PCAN_USBBUS1").listen_only and "state" not in seen
    assert not hal.create_interface("neovi", "1", listen_only=True).listen_only      # asked for, not possible: said


def test_error_frames_are_counted_and_are_not_a_can_id():
    class Iface:
        def __init__(self):
            self.msgs = [can.Message(is_error_frame=True), can.Message(arbitration_id=0x120, data=b"\x01", is_extended_id=False)]

        def recv(self, timeout=None):
            if self.msgs:
                return self.msgs.pop(0)
            time.sleep(0.01)
            return None
    log = CanLogger(Iface())
    log.start()
    try:
        assert wait_until(lambda: log.snapshot()["total"] == 1)
        s = log.snapshot()
        assert s["error_frames"] == 1 and s["unique_ids"] == 1
    finally:
        log.stop()


# ----- asking the car ---------------------------------------------------------
def test_nothing_is_asked_until_someone_allowed_it(rig):
    rig.begin()
    assert "not here any more" in rig.post("test/start", id="obd_snapshot")["error"]     # not even in the list
    assert rig.post("requests", allowed=True)["error"] == "Write down who allowed it"


def test_the_car_answers_and_the_adapter_goes_back_to_listening(rig):
    rig.begin()
    rig.good("requests", allowed=True, by="The owner")
    a = rig.run("obd_snapshot", timeout=40)
    x = a["asked_values"]
    assert a["state"] == "recorded", a["text"]
    assert x["vin"] == practice.VIN and x["vin_ids"] == ["7E8"] and x["fuel_type"] == "Petrol"
    assert {v["pid"] for v in x["values"]} >= {"05", "0C", "0D", "11"} and [c["code"] for c in x["codes"]] == ["P0171"]
    assert next(v["value"] for v in x["values"] if v["pid"] == "05") == 88
    assert rig.bus.conn["listen_only"] and rig.studio.need().vehicle["vin"] == practice.VIN
    kinds = [e["text"] for e in rig.get("state")["events"] if e["kind"] == "send"]
    assert kinds == ["No more questions", "Questions are sent on the bus from here"]


def test_the_cars_answers_name_the_signals_that_move_with_them(rig):
    rig.begin()
    rig.good("requests", allowed=True, by="The owner")
    a = rig.run("obd_compare", timeout=60)
    assert a["state"] == "recorded", a["text"]
    assert wait_until(lambda: a["results"] and not rig.studio.job["running"], 20), rig.studio.job
    found = {f["name"]: f for f in rig.get("findings")["findings"]}
    rpm, pedal = found["EngineRPM"], found["ThrottlePos"]
    assert (rpm["grade"], rpm["where"], rpm["answer"]["scale"]) == ("A", "0x130 byte 0 to 1", 0.25)
    assert (pedal["grade"], pedal["where"]) == ("A", "0x120 byte 3")        # and not the brake's byte beside it
    assert pedal["answer"]["scale"] == pytest.approx(100 / 255) and rig.get("live")["last"]["text"].endswith("found on the bus")
    assert rig.bus.conn["listen_only"]


def test_a_car_that_does_not_answer_is_said(rig):
    rig.begin()
    rig.good("requests", allowed=True, by="The owner")
    rig.studio.car.answer = lambda d: None
    a = rig.run("obd_snapshot", timeout=30)
    assert a["state"] == "check" and "did not answer" in a["text"] and rig.bus.conn["listen_only"]


class Wire:
    """An ISO-TP partner without a bus: what is sent goes to *ecu*, its answers come straight back."""

    def __init__(self, ecu):
        self.sent, self.ecu = [], ecu
        self.asker = requests.Asker(self.send)

    def send(self, m):
        self.sent.append((m.arbitration_id, bytes(m.data)))
        for arb, data in self.ecu(m.arbitration_id, bytes(m.data)) or []:
            self.asker.consume(can.Message(arbitration_id=arb, is_extended_id=arb > 0x7FF, data=data))


def test_iso_tp_sends_the_go_ahead_and_refuses_half_an_answer():
    full = b"\x62\xf1\x90" + practice.VIN.encode()

    def ecu(arb, d, lose=()):
        if d[0] == 3:
            return [(0x7E8, bytes([0x10, len(full)]) + full[:6])]
        if d[0] == 0x30:
            return [(0x7E8, (bytes([0x21 + i]) + full[6 + 7 * i:13 + 7 * i]).ljust(8, b"\xAA")) for i in range(2) if i not in lose]
    w = Wire(ecu)
    assert w.asker.ask(b"\x22\xf1\x90", to=0x7E0)[0x7E8] == full
    assert w.sent[1] == (0x7E0, b"\x30\x00\x05\0\0\0\0\0")                   # to the one that answered, not to all
    w = Wire(lambda a, d: ecu(a, d, lose=(0,)))
    with pytest.raises(requests.NoAnswer):
        w.asker.ask(b"\x22\xf1\x90", to=0x7E0, timeout=0.2)


def test_a_refusal_is_not_silence_and_please_wait_is_waited_for():
    w = Wire(lambda a, d: [(0x7E8, b"\x03\x7f\x22\x31\0\0\0\0")])
    with pytest.raises(requests.Refused, match="31"):
        w.asker.ask(b"\x22\xf1\x90", to=0x7E0)
    w = Wire(lambda a, d: [(0x7E8, b"\x03\x7f\x22\x78\0\0\0\0"), (0x7E8, b"\x04\x62\xf1\x90\x31\0\0\0")])
    assert w.asker.ask(b"\x22\xf1\x90", to=0x7E0)[0x7E8] == b"\x62\xf1\x90\x31"


def test_a_car_with_long_ids_is_found_too():
    def ecu(arb, d):
        if arb == 0x18DB33F1 and d[1:3] == b"\x01\x00":
            return [(0x18DAF110, b"\x06\x41\x00\x18\0\0\0\xAA")]
    w = Wire(ecu)
    assert w.asker.supported() == {0x18DAF110: {0x04, 0x05}} and w.asker.ext


def test_only_questions_are_ever_sent(rig):
    """No service that changes anything: no clearing of codes (04, 14), no write (2E, 31, 11, 27)."""
    asked = []
    rig.begin()
    rig.good("requests", allowed=True, by="The owner")
    real = rig.studio.car.answer
    rig.studio.car.answer = lambda d: (asked.append(d), real(d))[1]
    rig.run("obd_snapshot", timeout=40)
    assert asked and {d[1] for d in asked if d[0] >> 4 == 0} <= {0x01, 0x03, 0x07, 0x0A, 0x09, 0x22}


# ----- the repository ---------------------------------------------------------
def test_the_folder_can_be_anywhere_that_can_be_written(rig):
    place = rig.tmp / "shared drive" / "sessions"
    rig.good("folder", text=str(place))
    sid = rig.begin(connect=False)
    assert (place / "Testa" / "Uno").is_dir() and rig.get("sessions")["own_folder"]
    assert rig.post("folder", text="")["error"] == "Close the session first"
    rig.good("close")
    rig.good("folder", text="")
    assert not rig.get("sessions")["sessions"] and "not here" in rig.post("open", id=sid)["error"]
    blocked = rig.tmp / "a file"
    blocked.write_text("x")
    assert "cannot write" in rig.post("folder", text=str(blocked))["error"]


def test_a_session_goes_on_the_next_day(rig):
    sid = rig.begin()
    rig.run("brake")
    rig.good("close")
    rig.good("open", id=sid)
    s = rig.get("state")
    assert s["states"]["brake"]["state"] == "done" and s["taps"][0]["name"] == "OBD port"
    rig.good("connect", hw="virtual", channel=rig.channel, tap={"id": "t1"})
    assert len(rig.get("state")["taps"]) == 1
    assert rig.post("create", vehicle=CAR, people={})["error"] == "Another session is open. Close it first"


def test_what_is_missing_is_named(rig):
    assert rig.post("create", vehicle={"make": "Testa"}, people={})["error"] == "Still needed: model, fuel"
    assert rig.post("mark")["error"] == "Open a session first"
    rig.begin(connect=False)
    assert "not a photo" in rig.http.post("/api/studio/photo", files={"file": ("a.jpg", b"MZ\x90")}).json()["error"]
    key = rig.good("reading/begin")["key"]
    assert rig.post("reading", key=key, values={"odometer": "many"})["error"] == "Odometer must be a number"
    texts = " ".join(m["text"] for m in rig.get("state")["missing"])
    assert "odometer" in texts and "photos missing" in texts and "VIN" in texts


# ----- the phone --------------------------------------------------------------
def test_the_phone_sees_only_what_it_needs_and_only_with_its_address(rig, monkeypatch):
    from ucando.capture import phone as phone_mod
    monkeypatch.setattr(phone_mod, "addresses", lambda: ["127.0.0.1"])
    with socket.socket() as s:                                # another copy has the first port: the next one is taken
        s.bind(("0.0.0.0", 0))
        s.listen()
        rig.studio.phone._first = s.getsockname()[1]
        assert rig.post("phone", on=True)["error"] == "Open a session first"
        rig.begin(vin=practice.VIN)
        info = rig.good("phone", on=True)
        assert info["port"] > rig.studio.phone._first
    # the PC joins the phone's hotspot: the same page under the new address, nothing to switch on again
    monkeypatch.setattr(phone_mod, "addresses", lambda: ["192.168.43.77"])
    assert rig.get("phone")["urls"] == [info["urls"][0].replace("127.0.0.1", "192.168.43.77")]
    monkeypatch.setattr(phone_mod, "addresses", lambda: ["127.0.0.1"])
    url = info["urls"][0]
    assert rig.http.get("/api/studio/phone/qr.svg").text.startswith("<svg")

    def ask(u, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(u, data, {"Content-Type": "application/json"} if data else {})
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.read().decode()
    assert wait_until(lambda: _up(url), 5)
    assert "<title>" in ask(url)
    state = ask(url + "/state")
    assert practice.VIN not in state and "Somebody" not in state and str(rig.tmp) not in state
    for wrong in (url[:-1], url.rsplit("/", 1)[0] + "/guess/state", url.split("/p/")[0] + "/", url.split("/p/")[0] + "/docs"):
        with pytest.raises(urllib.error.HTTPError, match="404"):
            ask(wrong)
    assert json.loads(ask(url + "/act", {"do": "start", "test": "brake"}))["ok"] and rig.studio.runner.running
    assert "already running" in ask(url + "/act", {"do": "start", "test": "brake"}) or rig.studio.runner.running
    ask(url + "/act", {"do": "mark"})
    assert "Unknown action" in ask(url + "/act", {"do": "share"})           # what a phone cannot do
    rig.good("test/cancel")
    assert rig.get("live")["phone"]["here"]
    rig.studio.runner.wait(5)
    rig.good("close")
    assert not rig.studio.phone.on and wait_until(lambda: not _up(url), 5)


def _up(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=1):
            return True
    except OSError:
        return False


# ----- inside the app ---------------------------------------------------------
def test_the_app_serves_it_and_the_updater_asks_first():
    from ucando import server
    c = TestClient(server.app)
    assert c.get("/api/studio/sessions").json()["ok"] and c.get("/api/studio/live").json()["open"] is False
    assert server.studio.interrupts() == []
    with c.websocket_connect("/ws/live") as ws:
        assert ws.receive_json()["studio"] is None


def test_a_bus_that_only_listens_is_not_sent_on(vchannel, tmp_path):
    """A replay into a listen-only bus used to wait for a bus that would never take it."""
    from ucando import server
    c = TestClient(server.app)
    log = tmp_path / "a.asc"
    with can.ASCWriter(str(log)) as w:
        for i in range(20):
            w.on_message_received(can.Message(arbitration_id=0x100, is_extended_id=False, data=[i], timestamp=1000 + i / 100))
    assert c.post("/api/replay/load", json={"path": str(log)}).json()["ok"]
    try:
        server.bus.connect("virtual", vchannel, listen_only=True)
        for path, body in (("replay/play", {}), ("replay/step", None), ("replay/resume", None), ("tx/start", None), ("restbus/start", None)):
            r = c.post("/api/" + path, json=body).json()
            assert r["ok"] is False and "listen only" in r["error"], (path, r)
        assert server.replayer.status()["state"] not in ("playing", "recovering")
        server.bus.connect("virtual", vchannel)
        assert c.post("/api/replay/play", json={}).json()["ok"]
        assert wait_until(lambda: server.replayer.status()["state"] == "done", 10)
    finally:
        c.post("/api/replay/unload")
        server.bus.disconnect()


def test_a_car_being_recorded_does_not_get_its_own_frames_back(monkeypatch):
    from ucando import server
    monkeypatch.setitem(server.studio.recs, 1, object())
    assert "recording this bus" in server._cannot_send(replaying=True) and server._cannot_send() == ""


def test_a_loaded_scenario_keeps_its_gaps_and_names(tmp_path):
    from ucando import server
    c = TestClient(server.app)
    log = tmp_path / "a.asc"
    with can.ASCWriter(str(log)) as w:
        for i in range(5):
            w.on_message_received(can.Message(arbitration_id=0x100, is_extended_id=False, data=[i], timestamp=1000 + i / 100))
    txproject.save(server.storage, "kept", [txproject.TxItem(path=str(log), label="Door", gap_before_ms=1000.0, baud=250_000)])
    try:
        r = c.post("/api/tx/load", json={"name": "kept"}).json()
        it = r["items"][0]
        assert (it["label"], it["gap_before_ms"], it["baud"]) == ("Door", 1000.0, 250_000)
    finally:
        c.post("/api/replay/unload")
        txproject.delete_saved(server.storage, "kept")
