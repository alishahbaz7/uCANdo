"""Checks on a Signature JSON, and two definitions side by side."""

import json

import pytest

from ucando import convert as cv
from ucando import sigcheck
from ucando.fieldnames import HeaderList


def _sig(name="canSpeed", start=0, size=8, **kw):
    return {"fieldName": name, "reverse": 0, "startingBit": start, "size": size, "evData": 1,
            "multiplier": 1, "offset": 0, "signed": 0, **kw}


def _text(data):
    return json.dumps(data, indent=4)


def _levels(text, headers=None):
    return [(f["level"], f["area"]) for f in sigcheck.check_json(text, headers)["findings"]]


def _find(text, words, headers=None):
    hit = [f for f in sigcheck.check_json(text, headers)["findings"] if words in f["text"]]
    assert hit, f"no finding says {words!r}"
    return hit[0]


def test_a_right_file_has_nothing_to_correct():
    r = sigcheck.check_json(_text({"00000100": [_sig(), _sig("soc", 8)]}))
    assert r["findings"] == [] and (r["signals"], r["ids"]) == (2, 1)


def test_a_syntax_error_names_the_line():
    f = _find('{\n  "00000100": [\n    {"fieldName": "x" "size": 8}\n  ]\n}', "comma")
    assert (f["level"], f["fix"]) == ("bad", "Add") and f["text"].startswith("Line 3: ")


@pytest.mark.parametrize("text", ["[]", "{}", "3"])
def test_json_that_is_no_signature(text):
    assert _levels(text) == [("bad", "Format")]


def test_signed_offset_is_found_with_its_correction():
    f = _find(_text({"00000100": [_sig(offset=-40)]}), "has a sign")
    assert (f["level"], f["fix"], f["id"], f["signal"]) == ("warn", "40", "0x100", "canSpeed")


def test_name_rules():
    assert _find(_text({"00000100": [_sig("PackVolt")]}), "small letter")["fix"] == "packVolt"
    assert _find(_text({"00000100": [_sig("pack volt")]}), "no spaces")["fix"] == "packVolt"


def test_a_header_is_offered(tmp_path):
    h = HeaderList(tmp_path / "n.json")
    h.replace(json.dumps({"stateOfCharge": {"title": "State Of Charge", "unit": "%"}}), "h.json")
    f = _find(_text({"00000100": [_sig("soc"), _sig("wiper", 8)]}), "has a header", h)
    assert f["fix"] == "stateOfCharge"
    assert "wiper" in _find(_text({"00000100": [_sig("wiper")]}), "no header", h)["text"]


def test_layout_faults():
    two = {"00000100": [_sig("a", 0, 8), _sig("b", 4, 8)]}
    assert _find(_text(two), "Shares bits with a")["level"] == "bad"
    assert _find(_text({"00000100": [_sig("a", 60, 8)]}), "Runs to byte 9")["level"] == "warn"
    assert _find(_text({"00000100": [_sig(multiplier=0)]}), "multiplier is 0")["level"] == "bad"
    twice = _find(_text({"00000100": [_sig()], "00000200": [_sig()]}), "used 2 times")
    assert (twice["level"], twice["fix"]) == ("bad", "canSpeed_100, canSpeed_200")


def test_the_same_key_twice_is_not_read_away():
    # json.loads keeps the last one without a word; the file still holds both
    once = _text({"00000100": [_sig("temp3")]})
    same = once.replace('"fieldName": "temp3",', '"fieldName": "temp3",\n"fieldName": "temp3",')
    other = once.replace('"fieldName": "temp3",', '"fieldName": "temp2",\n"fieldName": "temp3",')
    assert _find(same, "written twice")["level"] == "warn"
    assert _find(other, "written twice")["level"] == "bad"
    ids = '{"00000100": [' + json.dumps(_sig("a")) + '], "00000100": [' + json.dumps(_sig("b")) + "]}"
    assert _find(ids, "in the file twice")["level"] == "bad"


def test_wrong_value_types():
    assert _find(_text({"00000100": [_sig(size="8")]}), "size is")["fix"] == "8"
    assert _find(_text({"00000100": [_sig(signed=2)]}), "it is 0 or 1")["level"] == "bad"


def test_a_dbc_is_not_held_to_the_json_names():
    dbc = ('VERSION ""\n\nBU_:\n\nBO_ 256 M: 8 X\n SG_ Speed : 7|8@0+ (1,0) [0|255] "" X\n'
           ' SG_ Year : 15|8@0+ (1,2010) [2010|2265] "" X\n')
    r = sigcheck.check_model(cv.parse(dbc, filename="x.dbc")["model"])
    assert r["counts"]["bad"] == 0
    warns = [f["text"] for f in r["findings"] if f["level"] == "warn"]
    assert len(warns) == 1 and "+2010" in warns[0]          # an added offset has no JSON form


def _model(*sigs, fid="00000100"):
    return cv.parse(_text({fid: list(sigs)}), filename="s.json")["model"]


def test_compare_pairs_by_place_then_by_name():
    a = _model(_sig("soc", 0), _sig("speed", 8), _sig("range", 16), _sig("gone", 40))
    b = _model(_sig("stateOfCharge", 0), _sig("speed", 8, multiplier=0.5), _sig("range", 24), _sig("new", 48))
    r = sigcheck.compare(a, b)
    assert {(x["a"], x["b"]): x["state"] for x in r["rows"]} == {
        ("soc", "stateOfCharge"): "renamed", ("speed", "speed"): "changed",
        ("range", "range"): "changed", ("gone", ""): "only_a", ("", "new"): "only_b"}
    speed = next(x for x in r["rows"] if x["a"] == "speed")
    assert speed["diffs"] == [{"key": "scale", "field": "Multiplier", "a": 1, "b": 0.5}]


def test_compare_of_a_file_with_itself():
    m = _model(_sig("a"), _sig("b", 8))
    assert {k: n for k, n in sigcheck.compare(m, m)["counts"].items() if n} == {"same": 2}


# ---- the same definition with the platform's own numbers for the frames
def _two_ways():
    a = cv.parse(_text({"0000012A": [_sig("door", 21, 1), _sig("window", 40, multiplier=0.5)],
                        "00000120": [_sig("odometer", 0, 32)]}), filename="a.json")["model"]
    b = cv.parse(_text({"902": [_sig("odometer", 0, 32)],
                        "903": [_sig("door", 21, 1), _sig("windowOpen", 40, multiplier=0.5)]}),
                 filename="b.json")["model"]
    return a, b


def test_a_frame_under_another_id_is_still_the_same_frame():
    rows = sigcheck.compare(*_two_ways())["rows"]
    assert [(r["id_text"], r["a"], r["b"], r["state"]) for r in rows] == [
        ("0x120", "odometer", "odometer", "moved"), ("0x12A", "door", "door", "moved"),
        ("0x12A", "window", "windowOpen", "moved")]
    assert rows[1]["diffs"] == [{"key": "frame_id", "field": "CAN ID", "a": "0x12A", "b": "903"}]


def test_frames_with_nothing_in_common_are_not_paired():
    a, b = _model(_sig("soc", 0), fid="00000100"), _model(_sig("torque", 0), fid="00000200")
    assert [r["state"] for r in sigcheck.compare(a, b)["rows"]] == ["only_a", "only_b"]


def _take(rows, *parts, states=None):
    return [{"do": "take", "at_a": r["at_a"], "at_b": r["at_b"], **({"parts": list(parts)} if parts else {})}
            for r in rows if r["at_a"] and r["at_b"] and (not states or r["state"] in states)]


def _json(model):
    return json.loads(cv.serialize(model, "json")["content"])


def test_replacing_everything_gives_the_second_file():
    a, b = _two_ways()
    out = sigcheck.merge(a, b, _take(sigcheck.compare(a, b)["rows"]))
    assert out["done"] == {"added": 0, "deleted": 0, "replaced": 3}
    assert _json(out["model"]) == _json(b) and list(_json(b)) == ["902", "903"]


def test_only_the_ids_are_taken_and_written_as_that_file_writes_them():
    a, b = _two_ways()
    back = sigcheck.merge(b, a, _take(sigcheck.compare(b, a)["rows"], "id"))["model"]
    got = _json(back)
    assert list(got) == ["00000120", "0000012A"]
    assert [s["fieldName"] for s in got["0000012A"]] == ["door", "windowOpen"]      # the names stayed


def test_add_and_delete_leave_both_files_alone():
    a, b = _model(_sig("soc", 0), _sig("gone", 40)), _model(_sig("soc", 0), _sig("new", 16), _sig("far", 56))
    before = json.dumps([a, b])
    rows = {r["a"] or r["b"]: r for r in sigcheck.compare(a, b)["rows"]}
    out = sigcheck.merge(a, b, [{"do": "add", "at_b": rows["new"]["at_b"]}, {"do": "add", "at_b": rows["far"]["at_b"]},
                                {"do": "delete", "at_a": rows["gone"]["at_a"]}])
    assert [s["name"] for s in out["model"]["messages"][0]["signals"]] == ["soc", "new", "far"]
    assert json.dumps([a, b]) == before


def test_a_new_frame_lands_in_id_order_and_an_emptied_one_goes():
    a = cv.parse(_text({"00000100": [_sig("a")], "00000300": [_sig("c")]}), filename="a.json")["model"]
    b = _model(_sig("b"), fid="00000200")
    out = sigcheck.merge(a, b, [{"do": "add", "at_b": [0, 0]}, {"do": "delete", "at_a": [0, 0]}])["model"]
    assert list(_json(out)) == ["00000200", "00000300"]


def test_what_a_json_does_not_hold_survives_taking_it():
    dbc = ('VERSION ""\n\nBU_:\n\nBO_ 256 Battery: 5 X\n SG_ Temp : 7|8@0+ (1,0) [-40|80] "degC" X\n')
    a = cv.parse(dbc, filename="x.dbc")["model"]
    b = _model(_sig("temp", 0, offset=40))
    r = sigcheck.compare(a, b)["rows"]
    s = sigcheck.merge(a, b, _take(r, "values"))["model"]["messages"][0]["signals"][0]
    assert (s["name"], s["offset"], s["unit"], s["min"], s["max"]) == ("Temp", -40, "degC", -40, 80)


def test_a_longer_frame_is_made_room_for():
    dbc = 'VERSION ""\n\nBU_:\n\nBO_ 256 Short: 5 X\n SG_ A : 7|8@0+ (1,0) [0|1] "" X\n'
    out = sigcheck.merge(cv.parse(dbc, filename="x.dbc")["model"], _model(_sig("b", 56)),
                         [{"do": "add", "at_b": [0, 0]}])["model"]
    assert out["messages"][0]["dlc"] == 8


def test_a_position_that_is_gone_is_refused():
    m = _model(_sig())
    for act in ({"do": "delete", "at_a": [0, 9]}, {"do": "add", "at_b": None}, {"do": "take", "at_a": [0, 0], "at_b": [-1, 0]}):
        with pytest.raises(ValueError, match="changed since"):
            sigcheck.merge(m, m, [act])
