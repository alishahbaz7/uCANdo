"""Which bits did what the person was asked to do?

A guided test is an experiment with a known input: the tool said *open*, then *close*, and it
knows when. A signal is a bit whose value followed those words. Everything else on a bus of
thousands of bits has to be ruled out, and there are four ways to do it:

1. **it followed the steps** - at the end of every step its value was the one that step asks for;
2. **it changed as often as asked**, holding each state - this still finds it when the person was
   slower than the prompts, which puts every step one late;
3. **it was at rest before**, and does not also move in the other tests - that removes counters,
   clocks and measurements, which move whatever anyone does;
4. **bits that move together are one answer** - a switch and the checksum over it are not two finds.

The answer is a *candidate*, never a name: the pump that runs when the brake is pressed follows the
test as faithfully as the brake does. A test alone therefore earns grade **B** (the pack rule,
``.claude/skills/dbc-pack``); A needs a reading, a screen or an OBD value that agrees.

Bit numbering is the project's own: bit 0 is the first byte's most significant bit.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Optional

#: Two changes closer than this are one contact bouncing, not two actions.
BOUNCE_S = 0.5
#: A state a person made is held at least this long; a counter bit is usually not.
HELD_S = 1.2
#: Edges kept per bit. A bit past this is a counter or a measurement, and only its count matters.
_KEEP = 400
#: A bit with more raw changes than this in a test is moving by itself.
_BUSY = 60
#: Requests and answers of a scan tool: never a signal of the car.
DIAGNOSTIC = frozenset(range(0x7DF, 0x7F0))

Key = tuple[int, bool]                       # (CAN ID, extended)


class _Id:
    __slots__ = ("first", "last", "width", "size", "count", "t0", "t1", "edges", "n", "recent", "seen")

    def __init__(self, value: int, width: int, size: int, t: float):
        self.first = self.last = value
        self.width = width                   # bits
        self.size = size                     # bytes the frame really has
        self.count = 0
        self.t0 = self.t1 = t
        self.edges: dict[int, list] = {}     # bit -> [(t, new value), ...] up to _KEEP
        self.n: dict[int, int] = {}          # bit -> every change counted
        self.recent: list = []               # last (t, value) pairs, for a level's plateau
        self.seen: set = set()               # distinct payloads, while there are few


class Tracker:
    """Follows every bit of a bus. Fed from the receive thread, so a frame that repeats the one
    before it costs one comparison."""

    RECENT = 24

    def __init__(self):
        self.ids: dict[Key, _Id] = {}
        self.frames = 0
        self.t0: Optional[float] = None
        self.t1: Optional[float] = None

    def feed(self, t: float, arb: int, ext: bool, data: bytes) -> None:
        self.frames += 1
        if self.t0 is None:
            self.t0 = t
        self.t1 = t
        size = len(data)
        width = 64 if size <= 8 else 512
        value = int.from_bytes(data.ljust(width // 8, b"\0"), "big")
        s = self.ids.get((arb, ext))
        if s is None or s.width != width:
            s = self.ids[(arb, ext)] = _Id(value, width, size, t)
            s.seen.add(value)
        s.count += 1
        s.t1 = t
        if size > s.size:
            s.size = size
        s.recent.append((t, value))
        if len(s.recent) > self.RECENT * 2:
            del s.recent[:self.RECENT]
        if value == s.last:
            return
        x = value ^ s.last
        s.last = value
        if len(s.seen) < 64:
            s.seen.add(value)
        top = s.width - 1
        while x:
            low = x & -x
            x ^= low
            pos = low.bit_length() - 1
            bit = top - pos
            s.n[bit] = s.n.get(bit, 0) + 1
            e = s.edges.get(bit)
            if e is None:
                e = s.edges[bit] = []
            if len(e) < _KEEP:
                e.append((t, (value >> pos) & 1))

    def tail(self, since: float) -> dict[Key, tuple]:
        """What every ID says right now: its payload, and the ones since *since* (a plateau)."""
        out = {}
        for k, s in list(self.ids.items()):
            out[k] = (s.last, tuple(v for t, v in s.recent[-self.RECENT:] if t >= since) or (s.last,), s.t1)
        return out

    def activity(self) -> dict[str, list[int]]:
        """The bits that moved more than once, per ID: what later tests compare against."""
        out = {}
        for (arb, ext), s in self.ids.items():
            bits = [b for b, n in s.n.items() if n > 6 or len(_settle(s.edges.get(b, ()))) >= 2]
            if bits:
                out[key_text(arb, ext)] = sorted(bits)
        return out


@dataclass
class Step:
    """One prompt of a test and what the bus said when it ended."""
    kind: str                                # rest | act | end
    state: int                               # index into the test's states
    t0: float
    t1: float = 0.0
    tail: dict = field(default_factory=dict)


def key_text(arb: int, ext: bool) -> str:
    return f"{arb:08X}" if ext else f"{arb:03X}"


def key_from(text: str) -> Key:
    return int(text, 16), len(text) > 3


def _settle(edges: Iterable[tuple]) -> list[tuple]:
    """The changes without contact bounce: a pair closer than BOUNCE_S never happened."""
    e = list(edges)
    i = 0
    while i + 1 < len(e):
        if e[i + 1][0] - e[i][0] < BOUNCE_S:
            del e[i:i + 2]
            i = max(0, i - 1)
        else:
            i += 1
    return e


def _regular(times: list[float]) -> bool:
    """Evenly spaced changes are a clock or a counter. People are not even, and the prompts are
    deliberately uneven so that they cannot be."""
    if len(times) < 5:
        return False
    gaps = [b - a for a, b in zip(times, times[1:])]
    pairs = [a + b for a, b in zip(gaps, gaps[1:])]          # a counter bit: on 1 s, off 7 s
    for seq in (gaps, pairs):
        mean = sum(seq) / len(seq)
        if mean and (max(seq) - min(seq)) / mean < 0.12:
            return True
    return False


@dataclass
class _Cand:
    key: Key
    bit: int
    cycles: float
    match: float
    times: list
    rest: int
    returned: bool
    kind: str = "switch"
    others: int = 0
    score: float = 0.0


def _elsewhere(others: list[dict], key: Key, bit: int) -> int:
    text = key_text(*key)
    return sum(1 for o in others if bit in o.get(text, ()))


def _moves_anyway(n_other: int, others: list) -> bool:
    return len(others) >= 3 and n_other > len(others) / 3


def find_switch(tr: Tracker, steps: list[Step], asked: int, others: list[dict]) -> list[_Cand]:
    """Bits that went on and off with the test. *steps* may be empty (an old recording, where
    nobody knows when the person acted): then only the count and the holding can tell."""
    t0, t1 = tr.t0 or 0.0, tr.t1 or 0.0
    rest = steps[0] if steps else None
    out: list[_Cand] = []
    for key, s in tr.ids.items():
        if key[0] in DIAGNOSTIC and not key[1]:
            continue
        top = s.width - 1
        for bit, edges in s.edges.items():
            if bit >= s.size * 8:
                continue
            raw = s.n[bit]
            if steps and raw > 2 * asked + 4:
                blink = _blinks(edges, steps, raw)
                if blink:
                    n_other = _elsewhere(others, key, bit)
                    if not _moves_anyway(n_other, others):
                        out.append(_Cand(key, bit, blink, 1.0, [e[0] for e in edges], 0, True,
                                         "blinks", n_other))
                    continue
            if raw > _BUSY:
                continue
            c = _settle(edges)
            if not c:
                continue
            cycles = len(c) / 2
            times = [e[0] for e in c]
            first = 1 - c[0][1]
            returned = c[-1][1] == first
            match = 0.0
            if steps:
                got = [((st.tail[key][0] >> (top - bit)) & 1, 1 if st.state else 0)
                       for st in steps if key in st.tail]
                if len(got) >= 3:
                    same = sum(1 for v, want in got if v == want)
                    match = max(same, len(got) - same) / len(got)
                if rest and sum(1 for t in times if rest.t0 + 1.0 < t < rest.t1 - 0.5) >= 2:
                    continue                                  # it moved while everything was still
            gaps = [b - a for a, b in zip(times, times[1:])]
            held = not gaps or min(gaps) >= HELD_S
            followed = match >= 0.8 and asked * 0.5 <= cycles <= asked + 1.5
            counted = (abs(cycles - asked) <= 1 and cycles >= 2 and held and raw - len(c) <= 2
                       and (not steps or match >= 0.55 or asked >= 3)
                       and (steps or (times[0] - t0 >= 3 and t1 - times[-1] >= 2)))
            if not (followed or counted):
                continue
            if _regular(times) and match < 0.95:
                continue
            n_other = _elsewhere(others, key, bit)
            if _moves_anyway(n_other, others):
                continue
            cand = _Cand(key, bit, cycles, match, times, first, returned, "switch", n_other)
            cand.score = (2 * match + (1.0 if cycles == asked else 0.5 - 0.1 * abs(cycles - asked))
                          + (0.3 if returned else 0.0) - 0.02 * (raw - len(c))
                          - (0.5 * n_other / len(others) if others else 0.0))
            out.append(cand)
    for c in out:
        if c.kind == "blinks":
            c.score = 3.2 - (0.5 * c.others / len(others) if others else 0.0)
    return out


def _blinks(edges: list, steps: list[Step], raw: int) -> float:
    """An indicator: busy while the switch is on, still while it is off. Returns the cycles seen."""
    if raw > _KEEP:
        return 0.0
    on = off = seen = 0
    for st in steps:
        inside = sum(1 for t, _ in edges if st.t0 + 1.5 <= t <= st.t1)
        if st.state:
            on += 1
            seen += inside >= 2
        else:
            off += 1
            if inside > 1:
                return 0.0
    return float(seen) if on and off and seen >= max(1, on - 1) else 0.0


def _group_switch(cands: list[_Cand]) -> list[list[_Cand]]:
    """Bits that changed at the same moments belong to one answer."""
    groups: list[list[_Cand]] = []
    for c in sorted(cands, key=lambda c: (-c.score, c.key, c.bit)):
        for g in groups:
            a = g[0]
            if a.kind == c.kind == "blinks" and a.cycles == c.cycles:
                g.append(c)
                break
            if a.kind == c.kind and len(a.times) == len(c.times) and all(
                    abs(x - y) < 0.35 for x, y in zip(a.times, c.times)):
                g.append(c)
                break
        else:
            groups.append([c])
    return groups


def _runs(bits: Iterable[int]) -> list[tuple[int, int]]:
    """Neighbouring bits as (start, length)."""
    out: list[list[int]] = []
    for b in sorted(set(bits)):
        if out and b == out[-1][0] + out[-1][1]:
            out[-1][1] += 1
        else:
            out.append([b, 1])
    return [(a, n) for a, n in out]


def _lead(tr: Tracker, places: dict[Key, list[int]], others: list[dict]) -> tuple[Key, int, int, list]:
    """The place to name first among bits that say the same: a lone bit rather than a checksum,
    which flips several and sits in the last byte of its frame."""
    ranked = []
    for key, bits in places.items():
        size = tr.ids[key].size
        for start, n in _runs(bits):
            last_byte = start // 8 == size - 1 and size > 1
            busy = sum(_elsewhere(others, key, b) for b in range(start, start + n))
            ranked.append(((last_byte, n if n > 1 else 0, busy, key, start), key, start, n))
    ranked.sort(key=lambda r: r[0])
    _, key, start, n = ranked[0]
    return key, start, n, [(k, s, m) for _, k, s, m in ranked[1:]]


def place(tr: Tracker, key: Key, start: int, length: int) -> dict:
    arb, ext = key
    return {"id": arb, "ext": ext, "id_hex": key_text(arb, ext), "start": start, "length": length,
            "byte": start // 8, "bit": 7 - start % 8, "size": tr.ids[key].size if key in tr.ids else 8}


def _field(value: int, width: int, start: int, length: int) -> int:
    return (value >> (width - start - length)) & ((1 << length) - 1)


def _state_values(tr: Tracker, steps: list[Step], key: Key, start: int, length: int, names: list[str]) -> dict:
    """What the field read in each state, as the person would say it: {"Open": 1, "Closed": 0}."""
    width = tr.ids[key].width
    got: dict[int, dict[int, int]] = {}
    for st in steps:
        if key in st.tail:
            v = _field(st.tail[key][0], width, start, length)
            got.setdefault(st.state, {}).setdefault(v, 0)
            got[st.state][v] += 1
    return {names[k]: max(v, key=v.get) for k, v in sorted(got.items()) if k < len(names)}


def check_switch(tr: Tracker, steps: list[Step], asked: int, names: list[str],
                 others: list[dict]) -> dict:
    """On / off tests. → {verdict, seen, asked, text, answers}"""
    cands = find_switch(tr, steps, asked, others)
    answers = []
    for g in _group_switch(cands)[:6]:
        places: dict[Key, list[int]] = {}
        for c in g:
            places.setdefault(c.key, []).append(c.bit)
        key, start, n, also = _lead(tr, places, others)
        head = next(c for c in g if c.key == key and c.bit == start)
        values = (_state_values(tr, steps, key, start, n, names) if steps and head.kind == "switch" else
                  {names[0]: head.rest, names[1]: 1 - head.rest} if len(names) > 1 and n == 1 and head.kind == "switch"
                  else {})
        answers.append({**place(tr, key, start, n), "kind": head.kind, "cycles": head.cycles,
                        "match": round(head.match, 2), "returned": head.returned, "values": values,
                        "score": round(max(c.score for c in g), 3),
                        "also": [place(tr, k, s, m) for k, s, m in also[:8]]})
    answers.sort(key=lambda a: -a["score"])
    if not answers:
        return {"verdict": "nochange", "seen": 0, "asked": asked, "answers": [],
                "text": "Nothing on this bus followed the test"}
    a = answers[0]
    seen = int(a["cycles"]) if a["cycles"] == int(a["cycles"]) else a["cycles"]
    if not a["returned"]:
        return {"verdict": "check", "seen": seen, "asked": asked, "answers": answers,
                "text": "It did not end in the state it started in"}
    if a["cycles"] != asked:
        return {"verdict": "check", "seen": seen, "asked": asked, "answers": answers,
                "text": f"Seen {seen:g} times, asked {asked}"}
    return {"verdict": "done", "seen": seen, "asked": asked, "answers": answers,
            "text": f"Seen {seen} of {asked}"}


def check_states(tr: Tracker, steps: list[Step], names: list[str], others: list[dict],
                 judge: bool = True) -> dict:
    """Selectors with several positions: gear, drive mode, ignition. A field is found when every
    visit to a position read the same, and different positions read differently."""
    visited = sorted({s.state for s in steps})
    asked = len(visited)
    found = []
    for key, s in tr.ids.items():
        if key[0] in DIAGNOSTIC and not key[1]:
            continue
        mine = [(st.state, st.tail[key][0]) for st in steps if key in st.tail]
        if len(mine) < max(3, asked):
            continue
        top = s.width - 1
        good = []
        for bit in s.edges:
            if bit >= s.size * 8 or s.n[bit] > max(_BUSY, 6 * len(steps)):
                continue
            by: dict[int, list[int]] = {}
            for state, v in mine:
                by.setdefault(state, []).append((v >> (top - bit)) & 1)
            odd = sum(min(sum(v), len(v) - sum(v)) for v in by.values())
            if odd > (1 if len(mine) >= 3 * asked else 0):
                continue
            if len({round(sum(v) / len(v)) for v in by.values()}) < 2:
                continue
            n_other = _elsewhere(others, key, bit)
            if _moves_anyway(n_other, others):
                continue
            rest = steps[0]
            if sum(1 for t, _ in s.edges[bit] if rest.t0 + 1.0 < t < rest.t1 - 0.5) >= 2:
                continue
            good.append(bit)
        # bits of one selector sit together: join neighbours, also over one constant bit
        runs: list[list[int]] = []
        for b in sorted(good):
            if runs and b - runs[-1][-1] <= 2 and b // 8 == runs[-1][0] // 8:
                runs[-1].append(b)
            else:
                runs.append([b])
        for r in runs:
            start, n = r[0], r[-1] - r[0] + 1
            values = _state_values(tr, steps, key, start, n, names)
            distinct = len(set(values.values()))
            last_byte = start // 8 == s.size - 1 and s.size > 1
            busy = sum(_elsewhere(others, key, b) for b in r)
            found.append(((-distinct, last_byte, busy, n, key, start),
                          {**place(tr, key, start, n), "kind": "states", "values": values,
                           "distinct": distinct, "cycles": distinct, "returned": True,
                           "match": 1.0, "score": distinct / asked, "also": []}))
    found.sort(key=lambda f: f[0])
    answers = [f[1] for f in found[:6]]
    if not answers:
        return {"verdict": "nochange" if judge else "recorded", "seen": 0, "asked": asked, "answers": [],
                "text": "Nothing on this bus followed the test" if judge else "Recorded"}
    best = answers[0]["distinct"]
    if not judge:
        return {"verdict": "recorded", "seen": best, "asked": asked, "answers": answers, "text": "Recorded"}
    if best < asked:
        return {"verdict": "check", "seen": best, "asked": asked, "answers": answers,
                "text": f"{best} of {asked} positions told apart"}
    return {"verdict": "done", "seen": best, "asked": asked, "answers": answers,
            "text": f"All {asked} positions seen"}


def _median(v) -> float:
    s = sorted(v)
    return float(s[len(s) // 2])


def _values(payload_ints, width: int, start: int, length: int, order: str) -> list[int]:
    out = []
    for p in payload_ints:
        v = _field(p, width, start, length)
        if order == "little_endian" and length > 8:
            v = int.from_bytes(v.to_bytes(length // 8, "big"), "little")
        out.append(v)
    return out


def _fine_byte(plateaus: list, width: int, start: int, order: str) -> bool:
    """Is the low byte of a 16-bit field really the fine part of the number? It must carry something,
    and it must not be a neighbour that does its own thing: a byte that runs through all its values
    while the high byte never takes a carry from it is noise, or a counter."""
    high, low = (start, start + 8) if order == "big_endian" else (start + 8, start)
    seen, alone = set(), 0
    for ps in plateaus:
        lows = [_field(p, width, low, 8) for p in ps]
        seen.update(lows)
        alone += len({_field(p, width, high, 8) for p in ps}) == 1 and max(lows) - min(lows) > 160
    return len(seen) > 4 and alone * 2 < len(plateaus)


def _fit(xs: list[float], ys: list[float]) -> tuple[float, float, float]:
    """(r, slope, intercept) of ys over xs; r = 0 when either does not vary."""
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if not sxx or not syy:
        return 0.0, 0.0, my
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return sxy / (sxx * syy) ** 0.5, sxy / sxx, my - sxy / sxx * mx


def check_levels(tr: Tracker, steps: list[Step], levels: list[float], others: list[dict],
                 unit: str = "") -> dict:
    """Pedals, rpm, speed: a number that stood still at each level and rose with it. The slope is
    reported as a *rough* scale: a person holds "half" at 40 %, so it never becomes a fact here."""
    asked = len({s.state for s in steps})
    found = []
    for key, s in tr.ids.items():
        if key[0] in DIAGNOSTIC and not key[1] or s.width != 64:
            continue
        mine = [(levels[st.state], st.tail[key][1]) for st in steps if key in st.tail and st.state < len(levels)]
        if len({lv for lv, _ in mine}) < asked or len(mine) < 3:
            continue
        for length in (8, 16):
            for start in range(0, s.size * 8 - length + 1, 8):
                for order in ("big_endian", "little_endian") if length > 8 else ("big_endian",):
                    pts = [(lv, _median(_values(p, s.width, start, length, order))) for lv, p in mine]
                    lo, hi = min(y for _, y in pts), max(y for _, y in pts)
                    if hi - lo < 8:
                        continue
                    by: dict[float, list[float]] = {}
                    for x, y in pts:
                        by.setdefault(x, []).append(y)
                    means = [sum(v) / len(v) for _, v in sorted(by.items())]
                    rising = all(b > a for a, b in zip(means, means[1:]))
                    if not rising and not all(b < a for a, b in zip(means, means[1:])):
                        continue
                    spread = max(max(v) - min(v) for v in by.values()) / (hi - lo)
                    if spread > 0.45:
                        continue
                    r, slope, icept = _fit([y for _, y in pts], [x for x, _ in pts])
                    if abs(r) < 0.9:
                        continue
                    n_other = max((_elsewhere(others, key, b) for b in range(start, start + min(4, length))), default=0)
                    if _moves_anyway(n_other, others):
                        continue
                    # a 16-bit field earns its place only when the low byte carries something
                    fine = length == 16 and _fine_byte([p for _, p in mine], s.width, start, order)
                    if length == 16 and not fine:
                        continue
                    found.append((round(abs(r) - 0.3 * spread, 4) + (0.01 if fine else 0.0),
                                  {**place(tr, key, start, length), "order": order, "kind": "level",
                                   "r": round(r, 3), "scale": float(f"{slope:.4g}"),
                                   "offset": float(f"{icept:.4g}"), "unit": unit,
                                   "values": {f"{lv:g}": round(sum(v) / len(v)) for lv, v in sorted(by.items())},
                                   "cycles": asked, "returned": True, "match": round(1 - spread, 2), "also": []}))
    found.sort(key=lambda f: -f[0])
    answers, taken = [], set()
    for score, a in found:
        cells = {(a["id_hex"], b) for b in range(a["byte"], a["byte"] + a["length"] // 8)}
        if cells & taken:
            continue                                     # the same bytes read another way
        taken |= cells
        answers.append({**a, "score": score})
        if len(answers) == 6:
            break
    if not answers:
        return {"verdict": "nochange", "seen": 0, "asked": asked, "answers": [],
                "text": "Nothing on this bus followed the levels"}
    best = abs(answers[0]["r"])
    if best < 0.97:
        return {"verdict": "check", "seen": asked, "asked": asked, "answers": answers,
                "text": "Something followed, but not cleanly"}
    return {"verdict": "done", "seen": asked, "asked": asked, "answers": answers,
            "text": f"All {asked} levels seen"}


def evaluate(test: dict, tr: Tracker, steps: list[Step], asked: int, others: list[dict]) -> dict:
    """The one door: the right check for this kind of test."""
    if not tr.frames:
        return {"verdict": "check", "seen": 0, "asked": asked, "answers": [],
                "text": "The bus was silent for the whole test"}
    names = [s["name"] for s in test.get("states", [])]
    kind = test.get("kind")
    if kind == "switch":
        return check_switch(tr, steps, asked, names or ["Off", "On"], others)
    if kind == "states":
        return check_states(tr, steps, names, others)
    if kind == "level":
        return check_levels(tr, steps, [float(s.get("level", i)) for i, s in enumerate(test["states"])],
                            others, test.get("unit", ""))
    if names and len({s.state for s in steps}) > 1:
        return check_states(tr, steps, names, others, judge=False)
    return {"verdict": "recorded", "seen": 0, "asked": 0, "answers": [], "text": "Recorded"}


def track_file(path: str, steps: Optional[list[Step]] = None) -> Tracker:
    """A recorded test followed again, with the steps' tails read at the same moments: what
    "Check again" and the tests use, so a file and the live bus are judged by the same code."""
    from .. import logstore
    st = logstore.load(path, use_cache=False)
    tr = Tracker()
    todo = sorted(steps or [], key=lambda s: s.t1)
    i = 0
    for n in range(len(st)):
        t = st.t[n]
        while i < len(todo) and t > todo[i].t1:
            todo[i].tail = tr.tail(todo[i].t1 - 1.0)
            i += 1
        if st.flags[n] & 2:                                   # a remote frame has no payload
            continue
        tr.feed(t, st.ids[n], bool(st.flags[n] & 1), st.payload(n))
    for s in todo[i:]:
        s.tail = tr.tail(s.t1 - 1.0)
    return tr
