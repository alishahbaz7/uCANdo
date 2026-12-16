"""What a session found, with how sure we are of it - and that as a DBC.

Grades follow the pack rule (``.claude/skills/dbc-pack``):

* **A** - confirmed by something outside the test: two different readings typed from the cluster, or
  the car's own OBD answers.
* **B** - a guided test that went exactly as asked. Strong, but a side effect follows a test as
  faithfully as the cause does.
* **C** - seen, with something off: a missing cycle, a result kept by hand.

A candidate keeps the name of the *test* ("BrakePedal"), because that is all a test can say.
"""

from __future__ import annotations

import re
from typing import Optional

from . import catalogue, values
from .session import Session


def _cells(start: int, length: int, order: str = "big_endian") -> set[int]:
    return set(range(start, start + length))                # whole-byte fields cover the same bits both ways


def grade(attempt: dict, answer: dict) -> tuple[str, str]:
    res = attempt.get("result") or {}
    if answer.get("kind") == "follows" and answer.get("rival"):
        return "C", f"{answer['rival']} moves with this place as well: only one of the two can be right"
    if answer.get("kind") == "follows":
        return ("A", "Moves with the car's own OBD answer") if abs(answer.get("r", 0)) >= 0.97 else \
               ("B", "Follows the car's own OBD answer, not closely")
    if answer.get("kind") == "level":
        return ("B", "Rose with every level") if abs(answer.get("r", 0)) >= 0.97 else ("C", "Followed the levels, not closely")
    if answer.get("kind") == "states":
        full = answer.get("distinct") == res.get("asked")
        return ("B", "Different in every position") if full else ("C", "Some positions read the same")
    if answer.get("returned") and answer.get("cycles") == res.get("asked"):
        return "B", f"Changed {res.get('asked')} times, as asked"
    return "C", res.get("text", "")


def _known(profile: Optional[dict], answer: dict) -> str:
    """The name an OEM profile already has for this place."""
    for m in (profile or {}).get("messages", []):
        if m["frame_id"] != answer["id"]:
            continue
        mine = _cells(answer["start"], answer["length"])
        for s in m["signals"]:
            if s["byte_order"] == "big_endian":
                a = s["start_bit"] // 8 * 8 + (7 - s["start_bit"] % 8)
                theirs = set(range(a, a + s["length"]))
            else:
                theirs = {(b // 8) * 8 + (7 - b % 8) for b in range(s["start_bit"], s["start_bit"] + s["length"])}
            if mine & theirs:
                return s["name"]
    return ""


def _series(session: Session) -> dict[str, dict[str, list]]:
    """reading -> connection -> [(value, payloads)]"""
    out: dict[str, dict[str, list]] = {}
    for r in session.data["readings"]:
        pays = session.reading_payloads(r["n"])
        for v in r["values"]:
            for tap, p in pays.items():
                key = v["key"] if v["key"] != "other" else "other:" + v["label"]
                out.setdefault(key, {}).setdefault(tap, []).append((v["value"], p))
    return out


def collect(session: Session, profile: Optional[dict] = None) -> list[dict]:
    """Every finding, best first inside its test. The readings come last: they cross tests."""
    out: list[dict] = []
    names = session.data["findings"]
    for a in session.data["tests"]:
        if a.get("replaced") or a["state"] in ("stopped", "absent", "skipped"):
            continue
        for tap, res in (a.get("results") or {}).items():
            answers = res.get("answers") or []
            if not answers:
                continue
            many = answers[0].get("kind") == "follows"
            picks = range(len(answers)) if many else [min(a.get("pick", {}).get(tap, 0), len(answers) - 1)]
            for i in picks:
                ans = answers[i]
                g, why = grade({"result": res}, ans)
                key = f"{a['test']}|{tap}" + (f"|{i}" if many else "")
                own = names.get(key, {})
                out.append({"key": key, "from": "test", "test": a["test"], "n": a["n"], "title": a["title"], "tap": tap,
                            "name": own.get("name") or (ans.get("label") if many else a.get("signal")) or "Signal",
                            "out": bool(own.get("out")), "grade": g, "why": why, "pick": i, "answers": [] if many else answers,
                            "known": _known(profile, ans), "answer": ans})
    for key, taps in _series(session).items():
        label = next((r[1] for r in catalogue.READINGS if r[0] == key), key.partition(":")[2] or key)
        unit = next((r[2] for r in catalogue.READINGS if r[0] == key), "")
        for tap, rows in taps.items():
            hits = values.match(key.partition(":")[0], rows)
            if not hits or hits[0]["grade"] == "C":
                continue
            h = hits[0]
            k = f"reading:{key}|{tap}"
            own = names.get(k, {})
            shown = ", ".join(f"{v:g}" for v in h["reads"])
            out.append({"key": k, "from": "reading", "test": "", "n": None, "title": f"{label}, as read", "tap": tap,
                        "name": own.get("name") or camel(label), "out": bool(own.get("out")), "grade": h["grade"],
                        "why": (f"Reads the same as the cluster at {h['different']} different values: {shown}" if h["different"] > 1 else
                                f"Reads the same as the cluster once: {shown}. A second, different reading would prove it"),
                        "pick": 0, "answers": [], "known": _known(profile, h),
                        "answer": {**h, "kind": "reading", "unit": unit, "values": {}}})
    return out


def camel(text: str) -> str:
    return "".join(w[:1].upper() + w[1:] for w in re.findall(r"[A-Za-z0-9]+", text)) or "Signal"


def _symbol(text: str) -> str:
    """A name a DBC allows: a letter first, 32 characters at most."""
    text = re.sub(r"[^A-Za-z0-9_]+", "", text) or "Signal"
    return ("S" + text if text[0].isdigit() else text)[:32]


def model(session: Session, found: list[dict], grades: str = "AB") -> tuple[dict, list[str]]:
    """The findings as a converter model (``convert.serialize``), and what was left out and why."""
    messages: dict[tuple, dict] = {}
    taken: dict[tuple, set] = {}
    names: set[str] = set()
    left: list[str] = []
    for f in sorted((f for f in found if not f["out"]), key=lambda f: (f["grade"], f["from"] == "test")):
        a = f["answer"]
        if f["grade"] not in grades:
            left.append(f"{f['name']}: grade {f['grade']}")
            continue
        key = (a["id"], a["ext"])
        cells = _cells(a["start"], a["length"])
        if cells & taken.get(key, set()):
            left.append(f"{f['name']}: the same bits already have a name")
            continue
        taken.setdefault(key, set()).update(cells)
        base = name = _symbol(f["name"])
        n = 2
        while name in names:
            name, n = f"{base[:29]}_{n}", n + 1
        names.add(name)
        order = a.get("order", "big_endian") if a["length"] > 8 else "big_endian"
        table = None
        if a["kind"] in ("switch", "states") and a.get("values"):
            table = {}
            for word, v in a["values"].items():
                table.setdefault(int(v), word)
        m = messages.setdefault(key, {"name": f"MSG_{a['id_hex']}", "frame_id": a["id"], "is_extended": a["ext"],
                                      "dlc": a["size"], "signals": []})
        rough = a["kind"] == "level"
        m["signals"].append({
            "name": name, "start_bit": a["start"], "length": a["length"], "byte_order": order,
            "is_signed": bool(a.get("signed")), "scale": a.get("scale", 1) or 1, "offset": a.get("offset", 0) or 0,
            "min": None, "max": None, "unit": a.get("unit", ""), "value_table": table, "ev_data": 1,
            "comment": f"Grade {f['grade']}. {f['title']}. {f['why']}" + (". The scale is rough" if rough else "")})
    return {"messages": sorted(messages.values(), key=lambda m: m["frame_id"]), "id_base": 16}, left


def dbc(session: Session, found: list[dict], grades: str = "AB") -> tuple[str, list[str]]:
    from .. import convert
    m, left = model(session, found, grades)
    if not m["messages"]:
        raise ValueError("Nothing is sure enough yet for a DBC")
    return convert.serialize(m, "dbc")["content"], left
