"""Repairing a Signature JSON edited by hand: restored exactly, or refused - never guessed."""

import json

import pytest

from ucando import jsonrepair as jr
from ucando import sigcheck


def _sig(name, start=0, size=8, **kw):
    return {"fieldName": name, "reverse": 0, "startingBit": start, "size": size, "evData": 1,
            "multiplier": 0.5, "offset": 40, "signed": 0, **kw}


GOOD = {"000000E1": [_sig("belt", 12, 1), _sig("belt two", 18, 1)], "00000120": [_sig("odometer", 0, 32)],
        "0000012A": [_sig("door", 21, 1), _sig("window", 40)]}
TEXT = json.dumps(GOOD, indent=4)


def _fixed(text):
    data, fixes = jr.repair(text)
    return data, [str(f) for f in fixes]


def test_a_right_file_is_left_alone():
    assert jr.repair(TEXT) == (GOOD, []) and jr.repair("\ufeff" + json.dumps(GOOD)) == (GOOD, [])


@pytest.mark.parametrize("how", ["left out", "written twice"])
def test_any_single_mark_wrong_comes_back_exactly(how):
    marks = [i for i, c in enumerate(TEXT) if c in '{}[]:,"']
    for i in marks:
        broken = TEXT[:i] + (TEXT[i] * 2 if how == "written twice" else "") + TEXT[i + 1:]
        data, fixes = jr.repair(broken)
        assert data == GOOD, (TEXT[max(0, i - 30):i + 20], fixes)
        assert fixes, f"changed without saying so: {TEXT[max(0, i - 30):i + 20]!r}"


def test_the_comma_after_the_last_signal_names_its_line():
    broken = TEXT.replace("        }\n    ],", "        },\n    ],", 1)
    line = broken[:broken.index("},\n    ]")].count("\n") + 1
    assert _fixed(broken) == (GOOD, [f"Line {line}: a comma after the last signal. Removed."])


def test_frames_pasted_where_the_list_was_still_open():
    # `},` of the last signal and then the next CAN ID: no `]` between them
    broken = TEXT.replace('    ],\n    "0000012A"', '    "0000012A"').replace('        }\n    "0000012A"', '        },\n    "0000012A"')
    assert broken != TEXT and _fixed(broken)[0] == GOOD


@pytest.mark.parametrize("joint", [",", "", "\n\n"])
def test_one_file_pasted_into_or_after_another(joint):
    more = {"000005B0": [_sig("cell1", 4, 12)]}
    inside = TEXT.rstrip("}").rstrip() + joint + json.dumps(more, indent=4) + "\n}"
    after = TEXT + joint + json.dumps(more, indent=4)
    for text in (inside, after):
        assert jr.repair(text)[0] == {**GOOD, **more}, text[-400:]


def test_a_can_id_written_twice_keeps_the_signals_of_both():
    a, b = json.dumps([_sig("a")]), json.dumps([_sig("a"), _sig("b", 8)])
    data, fixes = _fixed(f'{{"00000100": {a},\n"0x100": {b}}}')
    assert data == {"00000100": [_sig("a"), _sig("b", 8)]}
    assert fixes == ["Line 2: the CAN ID 0x100 is in the file twice. Joined, 1 signal added to the first."]


def test_the_habits_of_other_languages():
    text = ("// cells\n{ '000005B0': [ { fieldName: “cell1”, 'reverse': 0; \"startingBit\" = 4, \"size\": \"12\",\n"
            " /* mV */ \"evData\": 1, \"multiplier\": .001, \"offset\": +0, \"signed\": 0 } ] }")
    assert jr.repair(text)[0] == {"000005B0": [_sig("cell1", 4, 12, multiplier=0.001, offset=0)]}


@pytest.mark.parametrize("text,words", [
    ('{"00000100": [{"fieldName": "a",\n "size": ,\n "signed": 0}]}', "Line 2: “size” has no value"),
    ('{"00000100": [{"fieldName": "a",\n "size":\n "signed": 0}]}', "Line 2: “size” has no value"),
    ('{"00000100": [{"size": "eight"}]}', "not a number"),
    ('{"00000100": [{"multiplier": 0,5}]}', "does not belong here"),
    ('{"speed": [{"size": 8}]}', "is not a CAN ID"), ("", "empty"), ("[1, 2]", "does not start"), ("{}", "no CAN ID")])
def test_what_only_a_person_can_settle_is_refused(text, words):
    with pytest.raises(jr.CannotRepair, match="Line") as stop:
        jr.repair(text)
    assert words in str(stop.value)


# ---- in the checks
def test_every_mistake_is_listed_at_once():
    broken = TEXT.replace('"size": 1,', '"size": 1', 1).replace("        }\n    ],", "        },\n    ],", 1)
    r = sigcheck.check_json(broken)
    assert [(f["level"], f["fix"]) for f in r["findings"]] == [("bad", "Add"), ("bad", "Remove")]
    assert r["repairable"] and (r["signals"], r["ids"]) == (5, 3)


def test_a_file_that_cannot_be_repaired_says_where_to_look():
    r = sigcheck.check_json('{"00000100": [{"fieldName": "a" "x": 1,\n"size": ,}]}')
    assert not r["repairable"] and any("“size” has no value" in f["text"] for f in r["findings"])


def test_repair_over_the_wire(monkeypatch):
    from fastapi.testclient import TestClient

    from ucando import server
    client = TestClient(server.app)
    broken = TEXT.replace("belt two", "Belt two").replace('"offset": 40', '"offset": -40').replace("        }\n    ],", "        },\n    ],", 1)
    up = lambda path: client.post(path, files={"file": ("sig.json", broken)})
    first = up("/api/convert/parse")
    assert first.status_code == 400 and first.json()["checks"]["repairable"]
    r = up("/api/convert/repair").json()
    assert r["ok"] and r["source_name"] == "sig" and not r["checks"]["counts"]["bad"]
    assert "belt two" not in str(r["model"]) and len(r["repairs"]) == 3
    assert {s["offset"] for m in r["model"]["messages"] for s in m["signals"]} == {-40}
    assert "Belt two" in str(up("/api/convert/repair?names=false").json()["model"])
