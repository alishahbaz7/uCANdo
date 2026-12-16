"""Check a signal definition before it is used, and compare two of them.

``check_json`` reads the **file** - duplicate keys, missing fields and a signed offset
are only visible there, before a parser has made sense of them - and then its layout.
``check_model`` checks the layout alone, for a DBC or CSV and after an edit.

A finding is ``{area, level, id, signal, text, fix}``: ``bad`` will decode wrong or not
load, ``warn`` breaks a rule of the platform, ``info`` is a fact. ``fix`` is what it
becomes, where uCANdo can correct it by itself; without one a person has to.

``compare`` pairs signals by **where they sit in the frame**, then by name, because the
same signal is called different things in a DBC and a JSON - and a name compare would
report two signals missing instead of one renamed. ``merge`` then makes one definition out
of the two: add, delete, or take over a name, an ID or the values.
"""

from __future__ import annotations

import copy
import json
from collections import Counter

from . import convert, fieldnames, jsondecode, jsonrepair

LEVELS = ("bad", "warn", "info")
FIELDS = ("fieldName", "reverse", "startingBit", "size", "evData", "multiplier", "offset", "signed")
_WHOLE = ("reverse", "startingBit", "size", "evData", "signed")
_FLAGS = ("reverse", "evData", "signed")


def _hex(fid) -> str:
    return f"0x{fid:X}"


def _finding(area, level, text, fid=None, signal="", fix=None) -> dict:
    return {"area": area, "level": level, "id": _hex(fid) if isinstance(fid, int) else (fid or ""),
            "signal": signal, "text": text, "fix": fix}


def _result(found: list, signals: int, ids: int) -> dict:
    found.sort(key=lambda f: LEVELS.index(f["level"]))
    count = Counter(f["level"] for f in found)
    return {"findings": found, "signals": signals, "ids": ids,
            "counts": {k: count.get(k, 0) for k in LEVELS},
            "repairable": any(f["fix"] is not None for f in found)}


# --------------------------------------------------------------------------- #
# layout: what any format can get wrong
# --------------------------------------------------------------------------- #
def _cells(s: dict) -> list:
    """Occupied ``(byte, bit)`` cells, most significant first."""
    be = s["byte_order"] == "big_endian"
    cells = [tuple(c) for c in jsondecode.signal_cells(int(s["start_bit"]), int(s["length"]), be)]
    return cells if be else cells[::-1]


def _layout(model: dict, for_json: bool) -> list:
    out = []
    places = {}
    for m in model["messages"]:
        fid, owner, hit = m["frame_id"], {}, set()
        dlc = int(m.get("dlc") or 8)
        for s in m["signals"]:
            name, size = s["name"], int(s["length"])
            places.setdefault(name, []).append(fid)
            if size < 1 or size > 64 or int(s["start_bit"]) < 0:
                out.append(_finding("Layout", "bad", f"Starts at bit {s['start_bit']} and is {size} bits long.",
                                    fid, name))
                continue
            if not float(s.get("scale", 1) or 0):
                out.append(_finding("Value", "bad", "The multiplier is 0, so every value reads as the offset.",
                                    fid, name))
            cells = _cells(s)
            last = max(b for b, _ in cells) + 1
            if last > (8 if for_json else dlc):
                out.append(_finding("Layout", "warn", f"Runs to byte {last}; the frame has "
                                    f"{8 if for_json else dlc}.", fid, name))
            for c in cells:
                other = owner.setdefault(c, name)
                if other != name and (other, name) not in hit:
                    hit.add((other, name))
                    out.append(_finding("Layout", "bad", f"Shares bits with {other}.", fid, name))
    for name, ids in places.items():
        if len(ids) > 1:
            out.append(_finding("Name", "bad" if for_json else "info",
                                f"The same name is used {len(ids)} times: {', '.join(map(_hex, ids))}."
                                + ("" if for_json else " The JSON adds the message name to keep them apart."),
                                ids[0], name))
    lower = {}
    for name in places:
        lower.setdefault(name.lower(), []).append(name)
    for names in lower.values():
        if len(names) > 1:
            out.append(_finding("Name", "warn", f"Differs only in capitals from {', '.join(names[1:])}.",
                                places[names[0]][0], names[0]))
    return out


def _names(model: dict, headers, for_json: bool) -> list:
    """The platform's naming rules, with the name the JSON will carry as the fix.

    Only a JSON can break them: a DBC's own names are right for a DBC, so there the one
    thing to say is how many change on the way to a JSON.
    """
    out, none = [], []
    names, changes = _json_names(model, headers)
    if not for_json and changes:
        out.append(_finding("Name", "info", f"{len(changes)} of {len(names)} signals have another "
                            "name in the JSON."))
    for m in model["messages"]:
        for s in m["signals"]:
            name, new = s["name"], names[(m["frame_id"], s["name"])]
            if headers and name in headers:
                continue
            if not for_json:
                pass
            elif headers and new in headers:
                out.append(_finding("Name", "warn", f"The platform has a header for it: “{headers.title(new)}”.",
                                    m["frame_id"], name, new))
            elif not fieldnames.follows_rule(name):
                why = ("A field name has no spaces." if any(c.isspace() for c in name)
                       else "A field name starts with a small letter.")
                out.append(_finding("Name", "warn", why, m["frame_id"], name, new))
            if headers and new not in headers:
                none.append(new)
    if none:
        one = len(none) == 1
        out.append(_finding("Name", "info", f"{len(none)} field name{'' if one else 's'} "
                            f"{'has' if one else 'have'} no header on the platform: {', '.join(none[:12])}"
                            f"{f' and {len(none) - 12} more' if len(none) > 12 else ''}."))
    return out


def _json_names(model: dict, headers):
    """The field names the JSON will carry, a repeated one told apart by its message."""
    return fieldnames.json_names(model, headers, convert._dedupe_signal_names(model)[0])


def repair_names(model: dict, headers=None) -> tuple[dict, int]:
    """``(model, how many changed)`` with every name as the JSON will write it."""
    names, changes = _json_names(model, headers)
    out = copy.deepcopy(model)
    for m in out["messages"]:
        for s in m["signals"]:
            s["name"] = names[(m["frame_id"], s["name"])]
    return out, len(changes)


def check_model(model: dict, headers=None, for_json: bool = False) -> dict:
    """Layout and names of a parsed definition, in any format."""
    found = _layout(model, for_json) + _names(model, headers, for_json)
    if for_json:
        names = _json_names(model, headers)[0]
        for f in found:
            if "The same name is used" in f["text"]:
                new = [v for (_, name), v in names.items() if name == f["signal"]]
                f["fix"] = ", ".join(new) if len(set(new)) > 1 else None
    if not for_json:
        for m in model["messages"]:
            for s in m["signals"]:
                if float(s.get("offset", 0) or 0) > 0:
                    found.append(_finding("Value", "warn", f"The offset +{convert._num(s['offset'])} is added. "
                                          "The cloud subtracts the JSON offset, so a JSON cannot hold it.",
                                          m["frame_id"], s["name"]))
    return _result(found, sum(len(m["signals"]) for m in model["messages"]), len(model["messages"]))


# --------------------------------------------------------------------------- #
# the JSON file itself
# --------------------------------------------------------------------------- #
def check_json(text: str, headers=None) -> dict:
    """A Signature JSON as it is on disk. Never raises: a file that cannot be read says why."""
    twice = []                          # [(the object, the key it holds twice, same value?)]

    def pairs(items):
        obj, seen = dict(items), Counter(k for k, _ in items)
        twice.extend((obj, k, all(v == obj[k] for kk, v in items if kk == k))
                     for k, n in seen.items() if n > 1)
        return obj

    try:
        data = json.loads(text.lstrip("﻿"), object_pairs_hook=pairs)
    except json.JSONDecodeError as exc:
        return _broken(text, exc)
    if not isinstance(data, dict) or not data:
        return _result([_finding("Format", "bad", "Not a Signature JSON: no CAN IDs in it.")], 0, 0)

    base = jsondecode.detect_id_base(data.keys())
    found = []
    for obj, k, same in twice:
        if obj is data:
            found.append(_finding("Format", "bad", "This CAN ID is in the file twice; only the last "
                                  "one is read.", k, fix="Join the two"))
        else:
            home = next((i for i, v in data.items() if isinstance(v, list) and any(x is obj for x in v)), "")
            try:
                home = jsondecode.parse_frame_id(home, base)
            except ValueError:
                pass
            found.append(_finding(
                "Format", "warn" if same else "bad", f"“{k}” is written twice in this signal" + (
                    ", with the same value." if same else "; only the last value is read."),
                home, str(obj.get("fieldName", "")), "Keep one" if same else f"Keep {json.dumps(obj[k])}"))
    if base == 10:
        k = next(iter(data))
        found.append(_finding("Format", "info", f"The CAN IDs are decimal: {k} is "
                              f"{_hex(int(k)) if str(k).isdigit() else 'not a number'}."))
    else:
        odd = [k for k in data if not (len(k) == 8 and k == k.upper())]
        if odd:
            found.append(_finding("Format", "warn", "CAN IDs are written as 8 capital hex digits; not so: "
                                  f"{', '.join(odd[:6])}{' …' if len(odd) > 6 else ''}.", fix="8 digits"))
    signals = 0
    for key, value in data.items():
        try:
            fid = jsondecode.parse_frame_id(key, base)
            sigs = jsondecode.signal_list(key, value)
        except ValueError as exc:
            found.append(_finding("Format", "bad", f"{exc}.", key))
            continue
        if not sigs:
            found.append(_finding("Format", "warn", "No signals under this ID.", fid))
        for s in sigs:
            signals += 1
            found += _entry(fid, s)
    try:
        model = convert.parse(text.lstrip("﻿"), from_fmt="json")["model"]
    except Exception as exc:                            # no layout to check until it reads
        if not any(f["level"] == "bad" for f in found):
            found.append(_finding("Format", "bad", f"{exc}."))
        return _result(found, signals, len(data))
    rest = check_model(model, headers, for_json=True)
    return _result(found + rest["findings"], signals, len(data))


def _broken(text: str, exc) -> dict:
    """Every place a file that does not open is wrong, not only where the reader gave up."""
    try:
        data, fixes = jsonrepair.repair(text)
    except jsonrepair.CannotRepair as stop:
        found = [_finding("Format", "bad", f"Not valid JSON. Line {exc.lineno}, column {exc.colno}: "
                                           f"{exc.msg[:1].lower() + exc.msg[1:]}.")]
        if stop.line != exc.lineno:
            found.append(_finding("Format", "bad", f"Cannot be repaired by itself. {stop}"))
        else:
            found[0]["text"] = f"Not valid JSON, and it cannot be repaired by itself. {stop}"
        return _result(found, 0, 0)
    return _result([_finding("Format", "bad", f"Line {f.line}: {f.text}", fix=f.plan) for f in fixes],
                   sum(map(len, data.values())), len(data))


def _entry(fid: int, s: dict) -> list:
    out, name = [], str(s.get("fieldName", ""))
    if not name.strip():
        out.append(_finding("Format", "bad", "A signal has no field name.", fid))
    missing = [k for k in FIELDS if k not in s]
    if missing:
        out.append(_finding("Format", "warn", f"Left out: {', '.join(missing)}.", fid, name))
    for k in (*_WHOLE, "multiplier", "offset"):
        v = s.get(k, 0)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            number = isinstance(v, str) and jsonrepair.is_number(v)
            out.append(_finding("Format", "bad", f"{k} is {json.dumps(v)}, not a number.", fid, name,
                                v.strip() if number else None))
        elif k in _FLAGS and v not in (0, 1):
            out.append(_finding("Format", "bad", f"{k} is {v}; it is 0 or 1.", fid, name))
        elif k in _WHOLE and v != int(v):
            out.append(_finding("Format", "bad", f"{k} is {v}; it is a whole number.", fid, name))
    if s.get("multiplier", 1) == 0:              # the readers take 0 as 1, so only the file shows it
        out.append(_finding("Value", "bad", "The multiplier is 0. uCANdo reads it as 1.", fid, name, "1"))
    off = s.get("offset", 0)
    if isinstance(off, (int, float)) and off < 0:
        out.append(_finding("Value", "warn", f"The offset {convert._num(off)} has a sign. It is written "
                            "without one, and the cloud subtracts it.", fid, name, str(convert._num(abs(off)))))
    return out


# --------------------------------------------------------------------------- #
# two definitions side by side
# --------------------------------------------------------------------------- #
_LAYOUT = (("start_bit", "Start bit"), ("length", "Length"), ("byte_order", "Byte order"))
_VALUE = (("scale", "Multiplier"), ("offset", "Offset"), ("is_signed", "Signed"))
STATES = ("same", "renamed", "moved", "changed", "only_a", "only_b")

#: What ``merge`` can take over from the second definition, and the fields each part covers.
PARTS = {"name": ("name",), "id": ("frame_id",),
         "values": tuple(k for k, _ in _LAYOUT + _VALUE)}


def _same_name(a: str, b: str, headers) -> bool:
    return bool(_name_keys(a, headers) & _name_keys(b, headers))


def _name_keys(name: str, headers) -> set:
    """Two names mean one signal when they share a key: spelled alike, or under one header."""
    head = headers.find(name) if headers else None
    return {fieldnames._plain(name)} | ({("header", head)} if head else set())


def _id_text(model: dict, fid: int) -> str:
    """An ID as its own file writes it: the platform's "903" is not looked for as 0x387."""
    return str(fid) if model.get("id_base") == 10 else _hex(fid)


def _frames(model: dict) -> dict:
    """``{id: [(position, signal)]}``; the position is what ``merge`` finds it by."""
    out = {}
    for mi, m in enumerate(model["messages"]):
        out.setdefault(m["frame_id"], []).extend(((mi, si), s) for si, s in enumerate(m["signals"]))
    return out


def _other_ids(fa: dict, fb: dict, headers) -> dict:
    """``{id in a: id in b}`` for a frame that is in both files under another ID.

    The platform numbers frames its own way ("903" for 0x12A), so by ID alone two copies of
    one definition share nothing. Half the names must agree; where none does, the layout must
    be the same and the only one of its kind.
    """
    def read(frames, other):
        return {fid: ([_name_keys(s["name"], headers) for _, s in sigs],
                      tuple(sorted(tuple(_cells(s)) for _, s in sigs)))
                for fid, sigs in frames.items() if fid not in other and sigs}

    left, right = read(fa, fb), read(fb, fa)
    shapes = [Counter(shape for _, shape in side.values()) for side in (left, right)]
    scored = []
    for x, (names_a, shape_a) in left.items():
        for y, (names_b, shape_b) in right.items():
            names = sum(any(k & n for n in names_b) for k in names_a)
            alike = shape_a == shape_b
            if names * 2 >= min(len(names_a), len(names_b)) or (
                    alike and len(shape_a) > 1 and shapes[0][shape_a] == shapes[1][shape_a] == 1):
                scored.append((-names, not alike, x, y))
    pairs = {}
    for _, _, x, y in sorted(scored):
        if x not in pairs and y not in pairs.values():
            pairs[x] = y
    return pairs


def _pair(a: dict, b: dict, ids=None) -> dict:
    """What differs between two entries for the same signal. ``ids``: both IDs, if they do."""
    diffs = []
    if ids:
        diffs.append({"key": "frame_id", "field": "CAN ID", "a": ids[0], "b": ids[1]})
    if a["name"] != b["name"]:
        diffs.append({"key": "name", "field": "Name", "a": a["name"], "b": b["name"]})
    if _cells(a) != _cells(b) or a["byte_order"] != b["byte_order"] and int(a["length"]) > 1:
        word = {"big_endian": "Motorola", "little_endian": "Intel"}
        diffs += [{"key": key, "field": label, "a": word.get(a[key], a[key]), "b": word.get(b[key], b[key])}
                  for key, label in _LAYOUT if a[key] != b[key]]
    for key, label in _VALUE:
        x, y = a.get(key) or 0, b.get(key) or 0
        if key == "is_signed":
            if bool(x) != bool(y):
                diffs.append({"key": key, "field": label, "a": "Yes" if x else "No", "b": "Yes" if y else "No"})
        elif abs(float(x) - float(y)) > 1e-9:
            diffs.append({"key": key, "field": label, "a": convert._num(x), "b": convert._num(y)})
    keys = {d["key"] for d in diffs}
    return {"state": ("same" if not keys else "renamed" if keys == {"name"}
                      else "moved" if keys <= {"name", "frame_id"} else "changed"), "diffs": diffs}


def compare(a: dict, b: dict, headers=None) -> dict:
    """Every signal of two models, paired. ``state`` is one of ``STATES``; ``at_a`` and
    ``at_b`` are the positions ``merge`` takes."""
    fa, fb = _frames(a), _frames(b)
    other = _other_ids(fa, fb, headers)
    rows = []

    def row(fid, state, pa=None, sa=None, pb=None, sb=None, diffs=()):
        return {"id": fid, "id_text": _id_text(a if sa else b, fid), "start": (sa or sb)["start_bit"],
                "a": sa["name"] if sa else "", "b": sb["name"] if sb else "",
                "at_a": pa, "at_b": pb, "state": state, "diffs": list(diffs)}

    for fid in sorted(set(fa) | (set(fb) - set(other.values()))):
        there = other.get(fid, fid)
        left, right = list(fa.get(fid, [])), list(fb.get(there, []))
        ids = None if there == fid else (_id_text(a, fid), _id_text(b, there))
        # Where it sits first: the surest sign that two entries mean one signal.
        for by_place in (True, False):
            for x in list(left):
                s = x[1]
                y = next((y for y in right if (_cells(y[1]) == _cells(s) if by_place
                                               else _same_name(s["name"], y[1]["name"], headers))), None)
                if y is not None:
                    left.remove(x)
                    right.remove(y)
                    got = _pair(s, y[1], ids)
                    rows.append(row(fid, got["state"], *x, *y, got["diffs"]))
        rows += [row(fid, "only_a", *x) for x in left]
        rows += [row(there, "only_b", pb=p, sb=s) for p, s in right]
    rows.sort(key=lambda r: (r["id"], r["start"]))
    count = Counter(r["state"] for r in rows)
    return {"rows": rows, "counts": {k: count.get(k, 0) for k in STATES}}


# --------------------------------------------------------------------------- #
# one definition out of two
# --------------------------------------------------------------------------- #
def merge(a: dict, b: dict, actions: list) -> dict:
    """``a`` with what was picked out of ``b``; neither is changed.

    An action is ``{"do": "add", "at_b"}``, ``{"do": "delete", "at_a"}`` or ``{"do": "take",
    "at_a", "at_b", "parts"}``, positions as ``compare`` gives them. ``take`` replaces only
    the fields that were compared, so a unit, range or comment that only ``a`` has survives
    merging a JSON, which holds none of them.
    """
    out = copy.deepcopy(a)
    msgs = out["messages"]
    id_order = _ascending(m["frame_id"] for m in msgs)
    bit_order = {id(m) for m in msgs if _ascending(s["start_bit"] for s in m["signals"])}
    came_from, touched = {}, set()

    def at(model, where):
        try:
            mi, si = where
            if mi < 0 or si < 0:
                raise IndexError
            m = model["messages"][mi]
            return m, m["signals"][si]
        except (TypeError, ValueError, IndexError):
            raise ValueError("The definitions changed since they were compared") from None

    def drop(m, s):
        m["signals"] = [x for x in m["signals"] if x is not s]
        touched.add(id(m))

    def put(s, like, old=None):
        m = next((m for m in msgs if m["frame_id"] == like["frame_id"]), None)
        if m is None:
            m = {**{k: copy.deepcopy(v) for k, v in like.items() if k != "signals"}, "signals": []}
            msgs.insert(next((i for i, x in enumerate(msgs) if x is old), len(msgs)), m)
            bit_order.add(id(m))
            if old is not None:
                came_from[id(m)] = old
        m["signals"].append(s)
        fit(m, s)
        if id(m) in bit_order:
            m["signals"].sort(key=lambda x: x["start_bit"])

    def fit(m, s):
        m["dlc"] = max(int(m.get("dlc") or 8), max((c[0] for c in _cells(s)), default=0) + 1)

    # Every position is looked up before the first one moves.
    todo = [(x["do"], at(out, x["at_a"]) if x["do"] != "add" else None,
             at(b, x["at_b"]) if x["do"] != "delete" else None,
             x.get("parts") or tuple(PARTS)) for x in actions]
    done = Counter()
    for do, mine, theirs, parts in todo:
        if do == "delete":
            drop(*mine)
            done["deleted"] += 1
        elif do == "add":
            put(copy.deepcopy(theirs[1]), theirs[0])
            done["added"] += 1
        elif do == "take":
            (m, s), (bm, bs) = mine, theirs
            for part in parts:
                s.update({k: copy.deepcopy(bs[k]) for k in PARTS[part] if k in bs})
            if "id" in parts and m["frame_id"] != bm["frame_id"]:
                drop(m, s)
                put(s, bm, m)
                if "id_base" in b:                  # the number is right only as that file writes it
                    out["id_base"] = b["id_base"]
            else:
                fit(m, s)
            done["replaced"] += 1
        else:
            raise ValueError(f"Cannot {do} a signal")
    for m in msgs:                                  # a frame that moved whole keeps its own name
        old = came_from.get(id(m))
        if old is not None and not old["signals"] and not str(old["name"]).startswith("MSG_"):
            m["name"] = old["name"]
    out["messages"] = [m for m in msgs if m["signals"] or id(m) not in touched]
    if id_order:
        out["messages"].sort(key=lambda m: m["frame_id"])
    return {"model": out, "done": {k: done[k] for k in ("added", "deleted", "replaced")}}


def _ascending(numbers) -> bool:
    numbers = list(numbers)
    return numbers == sorted(numbers)
