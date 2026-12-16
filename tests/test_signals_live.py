"""The Signal viewer's Tiles / Bytes / Table: every signal on the bus is shown.

A signal with a value table (Closed / Open) used to be dropped by the live decoder, so a
door that was being reported read "not seen". Synthetic DBC and frames throughout."""

from __future__ import annotations

import time

import can
import pytest
from fastapi.testclient import TestClient

from ucando import server
from ucando.framedecode import _fmt_physical
from ucando.logger import CanLogger
from ucando.signals import SignalViewer

from tests.conftest import wait_until

DBC = '''VERSION ""

NS_ :

BS_:

BU_: ECU

BO_ 256 Doors: 8 ECU
 SG_ DoorAjar : 7|1@0+ (1,0) [0|1] "" ECU
 SG_ Window : 15|8@0+ (0.5,0) [0|100] "%" ECU

BO_ 512 Cells: 2 ECU
 SG_ CellMax : 7|16@0+ (0.001,0) [0|5] "V" ECU

BO_ 768 Charge: 1 ECU
 SG_ Level : 7|8@0+ (0.5,0) [0|127] "" ECU

VAL_ 256 DoorAjar 0 "Closed" 1 "Open" ;
VAL_ 768 Level 0 "Off" 3 "Fast" ;
'''


def _msg(fid, data, ts):
    return can.Message(arbitration_id=fid, data=bytes.fromhex(data), is_extended_id=False, timestamp=ts)


@pytest.fixture
def viewer():
    v = SignalViewer()
    v.load_dbc_string(DBC, "bench.dbc")
    return v


def _frames():
    return {(0x100, False): {"timestamps": [10.0, 10.1, 10.2],
                             "payloads": [bytes.fromhex(x) for x in
                                          ("0000000000000000", "8014000000000000", "0028000000000000")]},
            (0x7AA, False): {"timestamps": [10.05], "payloads": [b"\x01\x02"]}}


# ---------- value-table signals ----------
def test_a_signal_with_words_is_decoded_live(viewer):
    viewer.consume(_msg(0x100, "8014000000000000", 1.0))
    s = viewer.series(["Doors.DoorAjar", "Doors.Window"])["series"]
    assert s["Doors.DoorAjar"][-1][1] == 1 and s["Doors.Window"][-1][1] == 10


def test_a_signal_with_words_is_decoded_from_a_log(viewer):
    out = viewer.decode_frames_offline(
        [{"timestamp": ts, "id": fid, "data": p} for (fid, _), b in _frames().items()
         for ts, p in zip(b["timestamps"], b["payloads"])])
    assert [v for _, v in out["series"]["Doors.DoorAjar"]] == [0, 1, 0]
    assert out["t0"] == 10.0


def test_info_carries_the_words_by_the_value_the_series_hold(viewer):
    sigs = {s["signal"] if "signal" in s else s["name"]: s for s in viewer.info()["signals"]}
    assert sigs["DoorAjar"]["choices"] == [[0.0, "Closed"], [1.0, "Open"]]
    assert sigs["Level"]["choices"] == [[0.0, "Off"], [1.5, "Fast"]]      # raw 3 at 0.5 a bit
    assert sigs["Window"]["choices"] == []
    viewer.consume(_msg(0x300, "03", 1.0))
    assert viewer.series(["Charge.Level"])["series"]["Charge.Level"][-1][1] == 1.5


def test_a_rule_can_read_a_signal_with_words(viewer):
    got = []
    viewer.add_value_subscriber(lambda latest, *a: got.append(dict(latest)))
    viewer.consume(_msg(0x100, "8000000000000000", 1.0))
    assert got[-1]["Doors.DoorAjar"] == 1


# ---------- the open log at a playhead ----------
def test_log_rows_are_each_ids_latest_frame_at_the_playhead(viewer):
    viewer.open_log(_frames(), 10.0)
    assert viewer.log_rows(-1) == []
    rows = {r["id"]: r for r in viewer.log_rows(0.12)}
    assert rows[0x100]["data"] == "8014000000000000" and rows[0x100]["count"] == 2
    assert rows[0x100]["age_s"] == pytest.approx(0.02, abs=1e-3)
    assert rows[0x100]["period_ms"] == pytest.approx(100, abs=.2)
    assert rows[0x7AA]["period_ms"] is None                               # seen once: no rhythm
    viewer.close_log()
    assert viewer.log_rows(0.12) == []


# ---------- times with an adapter whose clock counts from boot ----------
class _Iface:
    """Frames stamped as PCAN does: seconds since the PC started."""
    def __init__(self, frames): self.frames = list(frames)

    def recv(self, timeout=None):
        if self.frames:
            return self.frames.pop(0)
        time.sleep(.01)

    def close(self): pass


def test_elapsed_and_age_are_right_when_the_adapter_counts_from_boot():
    log = CanLogger(_Iface([_msg(0x100, "00" * 8, 5000.0), _msg(0x100, "01" * 8, 5000.1)]))
    log.start()
    try:
        assert wait_until(lambda: log.snapshot()["total"] == 2)
        assert 0 <= log.snapshot()["elapsed_s"] < 5
        row, = log.live_rows()
        assert row["id_hex"] == "100" and row["count"] == 2 and row["data"] == "01" * 8
        assert 0 <= row["age_s"] < 5
    finally:
        log.stop()


# ---------- the endpoints the page polls ----------
@pytest.fixture
def client(monkeypatch, viewer):
    monkeypatch.setattr(server, "viewer", viewer)
    return TestClient(server.app)


def test_live_endpoints_follow_the_playhead(client, viewer):
    viewer.open_log(_frames(), 10.0)
    live = client.get("/api/signals/live", params={"t": .12}).json()
    assert live["definition"] == "bench.dbc" and live["def_ids"] == [0x100, 0x200, 0x300]
    assert [r["id"] for r in live["ids"]] == [0x100, 0x7AA] and live["frames"] == 3

    tiles = client.get("/api/signals/live/signals", params={"t": .12}).json()["messages"]
    assert [m["name"] for m in tiles] == ["Doors"]                        # 0x7AA is not in the DBC
    got = {s["name"]: s for s in tiles[0]["signals"]}
    assert got["DoorAjar"]["choice"] == "Open" and got["Window"]["physical"] == "10.0"

    one = client.get("/api/signals/live/decode", params={"frame_id": 0x100, "t": .05}).json()
    assert one["ok"] and one["signals"][0]["choice"] == "Closed"
    assert not client.get("/api/signals/live/decode", params={"frame_id": 0x200, "t": .05}).json()["ok"]

    client.post("/api/signals/log/close")
    assert client.get("/api/signals/live", params={"t": .12}).json()["ids"] == []


def test_live_endpoints_without_a_bus_or_a_dbc(client, monkeypatch):
    monkeypatch.setattr(server, "viewer", SignalViewer())
    live = client.get("/api/signals/live").json()
    assert live["ok"] and live["ids"] == [] and live["definition"] is None
    assert client.get("/api/signals/live/signals").json()["messages"] == []


# ---------- decimals ----------
@pytest.mark.parametrize("value,scale,text", [
    (3.324, 0.001, "3.324"), (3.325, 0.001, "3.325"),                     # 1 mV apart, shown apart
    (118.5, 0.1, "118.5"), (70, 1, "70"), (0.03125, 0.03125, "0.03"), (28.5673, 1e-6, "28.567300")])
def test_decimals_follow_the_scale(value, scale, text):
    assert _fmt_physical(value, scale) == text
