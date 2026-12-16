"""Field names of the Signature JSON: the platform's own name where it has one."""

import json

import pytest

from ucando import convert as cv
from ucando.fieldnames import HeaderList, follows_rule, json_names, small_letter

# Made up for the tests, in the platform's shape. Two headers break the small-letter
# rule on purpose: the real list does too, and its spelling wins.
HEADERS = {
    "canSpeed": {"title": "CAN Speed", "unit": "km/h"},
    "PackCurrent": {"title": "Pack Current", "unit": "Amp"},
    "breakPedal": {"title": "Brake Pedal", "unit": "None"},
    "stateOfCharge": {"title": "State Of Charge", "unit": "%"},
    "energyWh": {"title": "Energy", "unit": "Wh"},
    "driverDoor": {"title": "Driver Door", "unit": "None"},
    "doorDriver": {"title": "Driver Door", "unit": "None"},
    "Cell1": {"title": "Cell 1", "unit": "V"},
    "Cell2": {"title": "Cell 2", "unit": "V"},
}


@pytest.fixture
def headers(tmp_path):
    h = HeaderList(tmp_path / "names.json")
    h.replace(json.dumps(HEADERS), "header.json")
    return h


def _model(*names, fid=0x100):
    """One 8-bit signal a byte; ``"name"`` or ``("name", "unit")``."""
    sigs = []
    for i, n in enumerate(names):
        name, unit = n if isinstance(n, tuple) else (n, "")
        sigs.append({"name": name, "start_bit": i * 8, "length": 8, "byte_order": "big_endian",
                     "is_signed": False, "scale": 1, "offset": 0, "unit": unit})
    return {"messages": [{"frame_id": fid, "name": "M", "dlc": 8, "signals": sigs}]}


def _names(model, headers=None):
    return list(json_names(model, headers)[0].values())


@pytest.mark.parametrize("name, want", [
    ("Cell Volt Max", "cellVoltMax"), ("DTE", "dte"), ("HVBatt", "hvBatt"), ("Rpm", "rpm"),
    ("Checksum_Pack", "checksum_Pack"), ("canSpeed", "canSpeed"), ("drive mode", "driveMode"),
])
def test_small_letter(name, want):
    assert small_letter(name) == want
    assert follows_rule(want)


def test_without_a_list_only_the_spelling_rule_applies():
    assert _names(_model("PackCurrent", "Brake Pedal")) == ["packCurrent", "brakePedal"]


@pytest.mark.parametrize("name, want", [
    ("PackCurrent", "PackCurrent"),       # in the list: letter for letter, capital and all
    ("packCurrent", "PackCurrent"),       # another case
    ("Brake Pedal", "breakPedal"),        # by its title
    ("SOC", "stateOfCharge"),             # a known other word for the title
    ("DriverDoorAjar", "driverDoor"),     # two headers share the title: the closest spelling
    ("WiperStatus", "wiperStatus"),       # no header: the rule
])
def test_the_header_wins_over_the_rule(headers, name, want):
    assert _names(_model(name), headers) == [want]


def test_a_contradicting_unit_is_not_the_same_signal(headers):
    assert _names(_model(("Energy", "kWh")), headers) == ["energy"]
    assert _names(_model(("Energy", "Wh")), headers) == ["energyWh"]


def test_numbered_family_takes_headers_together_or_not_at_all(headers):
    assert _names(_model("Cell01", "Cell02"), headers) == ["Cell1", "Cell2"]
    # no header for the third: none of them, or they would read as two batteries
    assert _names(_model("Cell01", "Cell02", "Cell03"), headers) == ["cell01", "cell02", "cell03"]


def test_names_stay_unique_and_the_exact_one_keeps_the_header(headers):
    assert _names(_model("SOC", "stateOfCharge"), headers) == ["soc", "stateOfCharge"]


def test_the_list_is_kept_on_disk_and_can_be_removed(headers):
    again = HeaderList(headers.path)
    assert len(again) == len(HEADERS) and again.source == "header.json"
    assert again.title("canSpeed") == "CAN Speed"
    again.clear()
    assert not HeaderList(headers.path)


@pytest.mark.parametrize("text", ["", "[1, 2]", "{}", "not json"])
def test_a_file_that_is_no_list_is_refused_and_the_old_one_stays(headers, text):
    with pytest.raises(ValueError):
        headers.replace(text, "bad.json")
    assert len(headers) == len(HEADERS)


def test_a_damaged_saved_list_is_no_list(tmp_path):
    p = tmp_path / "names.json"
    p.write_text("{ half", encoding="utf-8")
    assert len(HeaderList(p)) == 0


def test_converter_uses_the_list_and_says_so(headers):
    r = cv.serialize(_model("SOC", "WiperStatus"), "json", headers)
    names = [s["fieldName"] for v in json.loads(r["content"]).values() for s in v]
    assert names == ["stateOfCharge", "wiperStatus"]
    assert any("SOC" in w and "stateOfCharge" in w for w in r["warnings"])
