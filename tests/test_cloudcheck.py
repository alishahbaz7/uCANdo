"""Cloud check: a device's raw log, read against a definition and against the bus.

Every packet here is built by :func:`packet` with made-up values. The repository is
public: no real export, IMEI or position belongs in it.
"""

import io
import json
from datetime import datetime, timedelta, timezone

import openpyxl
import pytest

from ucando.cloudcheck import rawlog
from ucando.cloudcheck.check import CloudCheck, Reference
from ucando.cloudcheck.excel import workbook

IMEI = "000000000000001"
T0 = datetime(2026, 1, 5, 6, 0, 0, tzinfo=timezone.utc)
CAN = "00000100:0A00000000000000;00000120:0001195800000000;"


def packet(number=1, can=CAN, at=0, *, alert=1, status="L", fix="1", ignition="1", imei=IMEI, crc=None):
    """One ``$MMI`` packet sent ``at`` seconds after T0."""
    t = T0 + timedelta(seconds=at)
    fields = ["1.0", "FW1", "NR", str(alert), status, imei, "REG1", fix, t.strftime("%d%m%Y"),
              t.strftime("%H%M%S"), "10.000000", "N", "20.000000", "E", "0.0", "90", "12", "100", "1.0",
              "0.8", "OP", ignition, "1", "13.2", "4.1", "C", "25", "404", "10", "1A2B", "3C4D",
              "0000", "00", "0.0", "0.0"]
    body = f"$MMI,{','.join(fields)},{can},(),{number:06d}*"
    return f"{body}{rawlog.crc8(body.encode()) if crc is None else crc:02X}"


def export(*packets, delay=2, newest_first=True):
    """The platform's CSV, as it downloads: newest first, logged in IST."""
    rows = []
    for p in packets:
        sent = rawlog.parse_packet(p).sent
        when = (sent + timedelta(seconds=delay)).strftime("%a %b %d %H:%M:%S IST %Y")
        rows.append(f'"{when} | {IMEI} | {p} | null"')
    return "message\n" + "\n".join(rows[::-1] if newest_first else rows) + "\n"


def series(n, **kw):
    return [packet(i + 1, at=i * 10, **kw) for i in range(n)]


def check(*packets, definition=None, bus=None, **kw):
    c = CloudCheck()
    c.set_log(export(*packets, **kw), "cloud.csv")
    if definition:
        c.set_definition(json.dumps(definition), "sig.json")
    if bus:
        ref = Reference("bus.trc")
        for fid, data in bus:
            ref.add(fid, bytes.fromhex(data))
        c.add_reference(ref)
    return c


def sig(name, start=0, size=8, **kw):
    return {"fieldName": name, "reverse": 0, "startingBit": start, "size": size, "evData": 1,
            "multiplier": 1, "offset": 0, "signed": 0, **kw}


def said(c, words):
    hit = [f for f in c.findings() if words in f["text"]]
    assert hit, f"no finding says {words!r}: {[f['text'] for f in c.findings()]}"
    return hit[0]


# ---- reading packets --------------------------------------------------------------------
def test_crc8_check_value():
    assert rawlog.crc8(b"123456789") == 0xF4


def test_a_packet_reads_in_full():
    p = rawlog.parse_packet(packet(410, alert=12))
    assert (p.number, p.imei, p.crc_ok, p.problem) == (410, IMEI, True, "")
    assert p.can == [(0x100, bytes.fromhex("0A00000000000000")), (0x120, bytes.fromhex("0001195800000000"))]
    assert p.alert == "Over-the-air parameter change"
    assert p.sent == T0                                     # the device's clock is UTC
    assert p.sent.strftime("%H:%M") == "11:30"              # shown in IST, as the cloud logs


def test_a_wrong_checksum_and_unreadable_can_data():
    assert not rawlog.parse_packet(packet(crc=0x00)).crc_ok
    p = rawlog.parse_packet(packet(can="00000100:0A0;00000120:01;"))
    assert p.can_errors == ["00000100:0A0"] and p.can == [(0x120, b"\x01")]


def test_a_short_packet_is_said_not_raised():
    assert "fields" in rawlog.parse_packet("$MMI,1.0,FW1*00").problem
    assert rawlog.parse_packet("$MMI,1.0").problem


def test_the_export_comes_newest_first_and_is_turned_round():
    log = rawlog.read(export(*series(5)))
    assert [p.number for p in log.packets] == [1, 2, 3, 4, 5]
    assert [p.n for p in log.packets] == [1, 2, 3, 4, 5]
    assert log.packets[0].delay_s == 2


def test_plain_text_with_a_packet_a_line_reads_too():
    log = rawlog.read("\n".join(series(3)) + "\nsomething else\n")
    assert len(log.packets) == 3 and log.unread == 1


@pytest.mark.parametrize("text", ["", "message\n", "id,value\n1,2\n"])
def test_a_file_without_packets_is_refused(text):
    with pytest.raises(ValueError):
        rawlog.read(text)


# ---- what the packets say ----------------------------------------------------------------
def test_a_clean_log_has_nothing_wrong():
    c = check(*series(6))
    assert {f["level"] for f in c.findings()} == {"ok"}
    said(c, "No packet is missing: numbers 000001 to 000006")
    said(c, "A packet comes every 10 s")


def test_missing_repeated_and_out_of_order_packets():
    at = {1: 0, 2: 10, 3: 20, 6: 50, 7: 60, 9: 70, 8: 80}
    order = [1, 2, 3, 6, 6, 7, 9, 8]
    c = check(*[packet(n, at=at[n]) for n in order])
    assert "000004–000005" in said(c, "never arrived")["text"]
    assert said(c, "arrived twice")["level"] == "warn"
    assert said(c, "out of order")["level"] == "info"


def test_a_restarted_number_is_not_thousands_missing():
    c = check(*[packet(n, at=i * 10) for i, n in enumerate([900, 901, 1, 2, 3])])
    said(c, "No packet is missing")
    said(c, "started again 1 time")


def test_a_restart_after_a_few_packets_is_not_the_same_packet_twice():
    """The device restarted at packet 3, then at 4: numbers 1 to 3 came again, as new packets."""
    c = check(*[packet(n, at=i * 10) for i, n in enumerate([1, 2, 3, 1, 1, 2, 3, 4])])
    assert "started again 2 times: 11:30:32, 11:30:42" in said(c, "started again")["text"]
    assert "000001 to 000003, 000001 to 000004" in said(c, "No packet is missing")["text"]
    assert not any("twice" in f["text"] for f in c.findings())


def test_wrong_checksum_pause_late_and_no_fix():
    c = check(packet(1, at=0), packet(2, at=10, crc=0), packet(3, at=20, fix="0"), packet(4, at=30),
              packet(5, at=300))
    assert said(c, "checksum is wrong in 1 of 5")["filter"] == "crc"
    assert c.packets("crc")["rows"][0]["number"] == 2
    assert c.packets("gap")["rows"][0]["number"] == 5
    assert c.packets("nofix")["total"] == 1
    late = check(*series(4), delay=90)
    assert said(late, "more than 60 s")["level"] == "warn"


def test_an_id_missing_from_some_packets():
    c = check(*series(3), packet(4, can="00000100:0A00000000000000;", at=30))
    f = said(c, "0x120 is missing from 1 of 4")
    assert [r["number"] for r in c.packets(f["filter"])["rows"]] == [4]


def test_search_finds_bytes_and_numbers():
    c = check(*series(3), packet(4, can="00000100:BEEF000000000000;", at=30))
    assert [r["number"] for r in c.packets(q="beef")["rows"]] == [4]


# ---- against a definition ------------------------------------------------------------------
DEF = {"00000120": [sig("canOdometer", 0, 32, multiplier=0.01)],
       "00000100": [sig("temp1", offset=40)],
       "00000297": [sig("stateOfCharge"), sig("soh", 8)]}


def test_values_are_read_with_the_definition():
    c = check(*series(3), definition=DEF)
    rows = {r["name"]: r for r in c.signals()}
    assert rows["canOdometer"]["last"] == "720.24"
    assert rows["temp1"]["last"] == "-30"                  # 10 - 40: the cloud subtracts
    assert rows["stateOfCharge"]["state"] == "none"
    assert len(c.history(0x120, "canOdometer")["points"]) == 3


def test_ids_that_never_reach_the_cloud():
    c = check(*series(3), definition=DEF)
    f = said(c, "never reaches the cloud: 0x297")
    assert f["level"] == "bad" and "stateOfCharge, soh" in f["text"]
    assert "reference" not in f["text"]
    t = c.summary()["tiles"]
    assert (t["signals"], t["signals_total"]) == (2, 4)


def test_the_device_is_named_only_when_the_reference_proves_it():
    bus = [(0x100, "0A00000000000000"), (0x120, "0001195800"), (0x297, "5300000000000000")]
    assert "the device leaves them out" in said(check(*series(3), definition=DEF, bus=bus), "0x297")["text"]
    other = [(0x100, "FF00000000000000"), *bus[1:]]         # another recording proves nothing
    assert "leaves them out" not in said(check(*series(3), definition=DEF, bus=other), "0x297")["text"]


def test_values_outside_the_range_of_a_dbc():
    c = check(*series(3))
    c.set_definition('VERSION ""\n\nBU_:\n\nBO_ 256 M: 8 X\n SG_ T : 7|8@0+ (1,0) [0|5] "C" X\n', "x.dbc")
    assert said(c, "outside the range")["filter"] == "outside"
    assert c.signals()[0]["state"] == "outside"


# ---- byte for byte against the bus -----------------------------------------------------------
BUS = [(0x100, "0A00000000000000"), (0x120, "0001195800")]


def test_a_short_frame_filled_with_zeros_is_the_same_report():
    c = check(*series(3), bus=BUS)
    assert (c.compare()["same"], c.compare()["differ"]) == (6, 0)
    assert "0x120 (5 bytes on the bus)" in said(c, "fills short frames")["text"]


def test_one_flipped_bit_is_found_beside_its_nearest():
    can = "00000100:0B00000000000000;00000120:0001195800000000;"
    c = check(*series(3), packet(4, can=can, at=30), bus=BUS, definition=DEF)
    r = c.compare()
    assert (r["same"], r["differ"], r["pct"]) == (7, 1, 87.5)
    row = r["rows"][0]
    assert (row["number"], row["cloud"], row["bus"], row["bytes"]) == (
        4, "0B00000000000000", "0A00000000000000", [0])
    assert row["signals"][0]["name"] == "temp1"
    assert said(c, "are not in “bus.trc”")["level"] == "bad"
    assert [p["number"] for p in c.packets("differ")["rows"]] == [4]
    states = {f["id_hex"]: f["state"] for f in c.packet(4)["frames"]}
    assert states == {"0x100": "differs", "0x120": "same"}


def test_one_wrong_frame_in_thousands_is_not_100_percent():
    bad = packet(3001, can="00000100:0B00000000000000;", at=30010)
    c = check(*series(3000, can="00000100:0A00000000000000;"), bad, bus=BUS)
    assert c.compare()["pct"] == 99.9


def test_an_id_the_reference_does_not_hold_is_not_a_difference():
    c = check(*series(2), bus=BUS[:1])
    assert c.compare()["differ"] == 0
    assert said(c, "not in the reference at all")["filter"] == "absent"


def test_removing_an_input_takes_its_findings_away():
    c = check(*series(3), bus=BUS, definition=DEF)
    c.remove("reference", "bus.trc")
    c.remove("definition")
    assert c.compare() is None and {f["area"] for f in c.findings()} == {"Packets", "CAN data"}
    c.clear()
    assert c.summary()["log"] is None


# ---- the matrix ------------------------------------------------------------------------------
def test_the_matrix_has_a_row_per_packet_and_a_column_per_signal():
    """What changed is against the packet before; what the packet lacks is None, never a zero."""
    d = {"00000100": [sig("a"), sig("b", start=8)], "00000300": [sig("never")]}
    c = check(packet(1, can="00000100:0A01;00000200:FF;", at=0), packet(2, can="00000100:0B01;", at=10),
              packet(3, can="", at=20), packet(4, can="00000100:0B02;00000200:FE;", at=30), definition=d)
    m = c.matrix()
    assert [(g["id_hex"], [x["name"] for x in g["cols"]], g["samples"]) for g in m["groups"]] == [
        ("0x100", ["a", "b"], 3), ("0x200", [""], 2), ("0x300", ["never"], 0)]
    assert [x["changing"] for g in m["groups"] for x in g["cols"]] == [True, True, True, False]
    no = False
    assert [r["cells"] for r in m["rows"]] == [
        [["10", no, no], ["1", no, no], ["FF", no, no], None],
        [["11", True, no], ["1", no, no], None, None],
        None,                                               # no CAN data at all
        [["11", no, no], ["2", True, no], ["FE", True, no], None]]


def test_the_matrix_in_bytes_names_the_bytes_that_changed():
    c = check(packet(1, can="00000100:0A01;", at=0), packet(2, can="00000100:0B0100;", at=10))
    m = c.matrix("bytes")
    assert [r["cells"] for r in m["rows"]] == [[["0A01", [], False]], [["0B0100", [0], False]]]
    assert m["groups"][0]["cols"][0]["size"] == 3
    with pytest.raises(ValueError):
        c.matrix("bits")


def test_a_later_page_of_the_matrix_still_knows_the_packet_before_it():
    c = check(*[packet(i + 1, can=f"00000100:{i // 2:02X};", at=i * 10) for i in range(6)])
    whole = [r["cells"] for r in c.matrix("bytes")["rows"]]
    parts = [r["cells"] for at in (0, 2, 4) for r in c.matrix("bytes", at, 2)["rows"]]
    assert parts == whole and whole[2] == [["01", [0], False]]


def test_two_devices_in_one_matrix_are_not_compared_with_each_other():
    other = "000000000000002"
    c = check(packet(1, can="00000100:01;", at=0), packet(1, can="00000100:02;", at=1, imei=other),
              packet(2, can="00000100:01;", at=10), packet(2, can="00000100:03;", at=11, imei=other))
    assert [r["cells"][0][1] for r in c.matrix("bytes")["rows"]] == [[], [], [], [0]]


def test_the_workbook_holds_every_sheet():
    c = check(*series(3), packet(4, can="00000100:0B00000000000000;", at=30), bus=BUS, definition=DEF)
    wb = openpyxl.load_workbook(io.BytesIO(workbook(c)))
    assert {"Findings", "Packets", "Signals", "Values", "Bytes", "CAN frames", "Compare", "Differences"} <= set(wb.sheetnames)
    assert wb["Values"].max_row == wb["Bytes"].max_row == 5     # the same rows on both
    assert wb["Packets"].max_row == 5
    imei = [c.value for row in wb["Packets"].iter_rows(min_row=2) for c in row if str(c.value) == IMEI]
    assert all(isinstance(v, str) for v in imei)            # never a number Excel would round


# ---- the endpoints -----------------------------------------------------------------------------
@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from ucando.server import app
    c = TestClient(app)
    c.post("/api/cloud/clear")
    yield c
    c.post("/api/cloud/clear")


def test_the_view_end_to_end(client):
    up = lambda path, name, body: client.post(path, files={"file": (name, body)})   # noqa: E731
    r = up("/api/cloud/log", "cloud.csv", export(*series(5)).encode()).json()
    assert r["ok"] and r["tiles"]["packets"] == 5
    r = up("/api/cloud/definition", "sig.json", json.dumps(DEF).encode()).json()
    assert r["definition"]["signals"] == 4
    asc = ("date Mon Jan 5 11:30:00.000 am 2026\nbase hex  timestamps absolute\ninternal events logged\n"
           "Begin Triggerblock\n 0.100000 1  100             Rx   d 8 0A 00 00 00 00 00 00 00\n"
           " 0.200000 1  120             Rx   d 5 00 01 19 58 00\nEnd TriggerBlock\n")
    r = up("/api/cloud/reference", "bus.asc", asc.encode()).json()
    assert r["ok"], r
    assert (r["tiles"]["same"], r["tiles"]["compared"]) == (10, 10)
    assert client.get("/api/cloud/packets?filter=all").json()["total"] == 5
    assert len(client.get("/api/cloud/packet/1").json()["packet"]["frames"]) == 2
    assert client.get("/api/cloud/packet/99").json()["ok"] is False
    assert len(client.get("/api/cloud/signals").json()["rows"]) == 4
    assert len(client.get("/api/cloud/matrix?mode=bytes&limit=2").json()["rows"]) == 2
    assert client.get("/api/cloud/matrix?mode=x").json()["ok"] is False
    assert client.get("/api/cloud/signal?id=288&name=canOdometer").json()["points"]
    assert len(client.get("/api/cloud/compare").json()["ids"]) == 2
    x = client.get("/api/cloud/xlsx")
    assert x.status_code == 200 and x.content[:2] == b"PK"


def test_a_wrong_upload_says_why_and_keeps_what_was_open(client):
    client.post("/api/cloud/log", files={"file": ("cloud.csv", export(*series(2)).encode())})
    r = client.post("/api/cloud/log", files={"file": ("x.csv", b"a,b\n1,2\n")}).json()
    assert r["ok"] is False and "packets" in r["error"]
    assert client.get("/api/cloud").json()["tiles"]["packets"] == 2


def test_the_converter_answers_a_broken_json_with_its_checks(client):
    r = client.post("/api/convert/parse", files={"file": ("x.json", b'{"100": [{"fieldName" "a"}]}')}).json()
    assert r["ok"] is False and "Line 1" in r["checks"]["findings"][0]["text"]
