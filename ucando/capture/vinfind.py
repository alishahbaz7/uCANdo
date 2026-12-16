"""The VIN a car says by itself, and the maker a VIN names.

Several cars broadcast their VIN in plain text: in parts, with a part number in the first byte, or
spread over neighbouring IDs. It is the surest way to tell one car from another of the same model.
"""

from __future__ import annotations

import re

from ..vin import is_valid_format, normalise

_VIN = re.compile(r"[A-HJ-NPR-Z0-9]{17}")

#: First three characters -> maker. Only codes we are sure of; a suggestion, never a fact.
MAKERS = {
    "MA1": "Mahindra", "MA3": "Maruti Suzuki", "MA6": "Chevrolet", "MAJ": "Ford", "MAK": "Honda", "MAL": "Hyundai",
    "MAT": "Tata", "MB1": "Ashok Leyland", "MBJ": "Toyota", "MBR": "Mercedes-Benz", "MC2": "Eicher", "MDH": "Nissan",
    "MEE": "Renault", "MEX": "Volkswagen", "MZ7": "MG", "MZB": "Kia", "TMB": "Skoda", "WBA": "BMW", "WVW": "Volkswagen",
}


def maker(vin: str) -> str:
    return MAKERS.get(normalise(vin)[:3], "")


def _text(data: bytes) -> str:
    return "".join(chr(b) if 32 < b < 127 else " " for b in data)


def _plausible(v: str) -> bool:
    return is_valid_format(v) and v[0].isalpha() and sum(c.isdigit() for c in v) >= 3 and \
        sum(c.isalpha() for c in v) >= 3 and len(set(v)) >= 6


def find(seen: dict[str, list[bytes]]) -> list[dict]:
    """*seen*: ID text -> the distinct payloads it sent (a few). → [{vin, ids}]"""
    out: dict[str, set] = {}

    def look(text: str, ids: list[str]) -> None:
        for m in _VIN.finditer(text):
            if _plausible(m.group()):
                out.setdefault(m.group(), set()).update(ids)

    for fid, pays in seen.items():
        if not 1 < len(pays) <= 8:
            continue
        for skip in (1, 2, 0):                                # a part number in front, then the text
            rows = sorted(pays, key=lambda p: p[:skip]) if skip else pays
            if skip and len({p[:skip] for p in rows}) != len(rows):
                continue
            look("".join(_text(p[skip:]).strip() for p in rows), [fid])
    steady = [(int(f, 16), f, p[0]) for f, p in seen.items() if len(p) == 1 and p[0]]
    steady.sort()
    run: list = []
    for item in steady + [(1 << 40, "", b"")]:
        part = _text(item[2]).strip()
        if part and " " not in part and len(part) >= 3 and (not run or item[0] - run[-1][0] <= 8):
            run.append((item[0], item[1], part))
            continue
        if len(run) > 1:
            look("".join(r[2] for r in run), [r[1] for r in run])
        run = [(item[0], item[1], part)] if part and " " not in part and len(part) >= 3 else []
    return [{"vin": v, "maker": maker(v), "ids": sorted(i)} for v, i in out.items()]
