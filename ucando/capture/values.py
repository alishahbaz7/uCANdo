"""Where on the bus is the number the cluster shows?

A typed reading ("odometer 40241") is stored with what every ID said at that moment. A field that
reads the same number is a candidate. One reading proves little: a bus carries thousands of fields,
and constants match by luck. **Two different readings are what proves a signal**, because no
constant can follow the display from one number to another. That is the only way a candidate gets
grade A here.
"""

from __future__ import annotations

from .check import DIAGNOSTIC, key_from

_PCT = ((1, 0), (0.5, 0), (0.4, 0), (100 / 255, 0), (0.25, 0), (0.1, 0), (0.01, 0))
_TEMP = ((1, -40), (1, 0), (0.5, -40), (0.5, 0), (0.75, -48), (0.1, 0), (0.1, -40))
#: reading -> ((scale, offset) the makers use, how far display and bus may differ: absolute, relative)
RULES: dict[str, tuple] = {
    "odometer": (((1, 0), (0.1, 0), (0.01, 0), (0.001, 0), (0.5, 0)), (0.0, 0.0)),
    "trip": (((0.1, 0), (0.01, 0), (1, 0)), (0.1, 0.0)),
    "speed": (((1, 0), (0.1, 0), (0.01, 0), (1 / 16, 0), (1 / 32, 0), (1 / 64, 0), (1 / 128, 0), (1 / 256, 0), (0.05625, 0)),
              (1.5, 0.06)),
    "rpm": (((1, 0), (0.25, 0), (0.125, 0), (0.5, 0), (4, 0), (8, 0), (16, 0), (32, 0)), (50, 0.04)),
    "coolant": (_TEMP, (3, 0.0)), "outside_temp": (_TEMP, (1, 0.0)),
    "fuel_level": (_PCT, (3, 0.0)), "cng_level": (_PCT, (4, 0.0)), "soc": (_PCT, (1, 0.0)),
    "adblue": (_PCT, (3, 0.0)), "dpf": (_PCT, (2, 0.0)),
    "range": (((1, 0), (0.1, 0), (0.5, 0)), (0.5, 0.0)),
    "pack_voltage": (((1, 0), (0.5, 0), (0.25, 0), (0.125, 0), (0.1, 0), (0.05, 0), (0.01, 0), (0.001, 0)), (0.5, 0.01)),
    "pack_current": (((0.1, 0), (0.01, 0), (1, 0), (0.1, -1000), (0.1, -500), (0.1, -400), (0.1, -1600), (0.05, -1600)),
                     (1, 0.05)),
    "battery_12v": (((0.1, 0), (0.01, 0), (0.001, 0), (0.05, 0), (0.0625, 0), (0.08, 0)), (0.2, 0.0)),
    "charge_power": (((0.1, 0), (0.01, 0), (1, 0)), (0.2, 0.03)),
    "air_pressure": (((0.08, 0), (0.1, 0), (0.05, 0), (0.01, 0)), (0.3, 0.0)),
}
_OTHER = (((1, 0), (0.1, 0), (0.01, 0), (0.5, 0)), (0.0, 0.0))
_SIGNED = ("pack_current", "outside_temp", "coolant", "other")


def resolution(text: str) -> float:
    """The last digit the person typed: 40241 -> 1, 12.4 -> 0.1. A display cuts, it does not round."""
    text = str(text).strip()
    return 10.0 ** -len(text.partition(".")[2]) if "." in text else 1.0


def _window(key: str, value: float, res: float) -> tuple[float, float]:
    absolute, relative = RULES.get(key, _OTHER)[1]
    slack = absolute + abs(value) * relative
    return value - slack - 0.6 * res, value + slack + 1.05 * res


def _fields(size: int):
    """(start bit, length, order): whole bytes both ways round, and 12 bits on a nibble."""
    for n in (8, 16, 24, 32):
        for b in range(0, size - n // 8 + 1):
            yield b * 8, n, "big_endian"
            if n > 8:
                yield b * 8, n, "little_endian"
    for s in range(0, size * 8 - 11, 4):
        yield s, 12, "big_endian"


def read(data: bytes, start: int, length: int, order: str, signed: bool = False) -> int:
    v = (int.from_bytes(data, "big") >> (len(data) * 8 - start - length)) & ((1 << length) - 1)
    if order == "little_endian" and length % 8 == 0:
        v = int.from_bytes(v.to_bytes(length // 8, "big"), "little")
    if signed and v >> (length - 1):
        v -= 1 << length
    return v


#: Scales makers use. A fit to a moving engine gives 0.2501; the car means 0.25.
_USUAL = sorted({*(2.0 ** -k for k in range(0, 9)), *(2.0 ** k for k in range(1, 6)), 100 / 255, 0.4, 0.1, 0.2, 0.05, 0.02, 0.01, 0.001})


def trim(pays: list[bytes], start: int, length: int, order: str, scale: float, offset: float) -> tuple:
    """A 16-bit fit that really is one byte: the other one never moved, or does something of its own.
    Taking it along would claim the bits of another signal. -> (start, length, order, scale, offset)"""
    if length != 16 or start % 8:
        return start, length, order, scale, offset
    high, low = (start, start + 8) if order == "big_endian" else (start + 8, start)
    hs, ls = [p[high // 8] for p in pays], [p[low // 8] for p in pays]
    if len(set(hs)) == 1:
        return low, 8, "big_endian", scale, offset + scale * 256 * hs[0]
    # the fine part of a number makes its curve smoother than the coarse part alone; a stranger makes it rougher
    def rough(vs: list[int]) -> float:
        return sum(abs(c - 2 * b + a) for a, b, c in zip(vs, vs[1:], vs[2:])) / max(1, len(vs) - 2)
    whole = rough([256 * h + v for h, v in zip(hs, ls)])
    if len(set(ls)) == 1 or whole > 48 and whole > 256 * rough(hs):
        return high, 8, "big_endian", scale * 256, offset + scale * sum(ls) / len(ls)
    return start, length, order, scale, offset


def usual(scale: float, offset: float, raws: list[int]) -> tuple[float, float]:
    """The scale and offset the fit is close to, when it is close to one a maker would choose."""
    near = min(_USUAL, key=lambda u: abs(abs(scale) / u - 1))
    if abs(abs(scale) / near - 1) > 0.01:
        return float(f"{scale:.4g}"), float(f"{offset:.4g}")
    near = near if scale > 0 else -near
    offset += (scale - near) * sum(raws) / len(raws)
    slack = abs(near) * (max(raws) - min(raws)) * 0.01
    whole = min((0, -40, -50, -100, round(offset)), key=lambda o: (abs(offset - o) > slack, o != 0, abs(offset - o)))
    return near, float(whole) if abs(offset - whole) <= slack else float(f"{offset:.4g}")


def match(key: str, readings: list[tuple[str, dict[str, str]]], limit: int = 5) -> list[dict]:
    """*readings*: (typed value, {ID: payload hex}) for one kind of number, on one connection."""
    rows = []
    for text, pays in readings:
        try:
            rows.append((float(text), resolution(text), pays))
        except (TypeError, ValueError):
            continue
    rows = [r for r in rows if r[2]]
    if not rows or max(abs(r[0]) for r in rows) < 2:          # zero is everywhere
        return []
    rows.sort(key=lambda r: -abs(r[0]))
    first = rows[0]
    scales = RULES.get(key, _OTHER)[0]
    tries, found = 0, []
    for fid, hexa in first[2].items():
        arb, ext = key_from(fid)
        if not ext and arb in DIAGNOSTIC:
            continue
        data = bytes.fromhex(hexa)
        for start, length, order in _fields(min(8, len(data))):
            for signed in ((False, True) if key in _SIGNED and length > 8 else (False,)):
                raw = read(data, start, length, order, signed)
                for scale, offset in scales:
                    tries += 1
                    lo, hi = _window(key, first[0], first[1])
                    if not lo <= raw * scale + offset <= hi:
                        continue
                    chance = min(1.0, max(1.0, (hi - lo) / scale) / (1 << length))
                    got = [raw * scale + offset]
                    used = {first[0]}
                    for value, res, pays in rows[1:]:
                        if fid not in pays:
                            continue
                        d = bytes.fromhex(pays[fid])
                        if len(d) != len(data):
                            break
                        v = read(d, start, length, order, signed) * scale + offset
                        a, b = _window(key, value, res)
                        if not a <= v <= b:
                            break
                        got.append(v)
                        if all(abs(value - u) > (b - a) for u in used):
                            # a field that moves by the size of this change still has to land here
                            chance *= (b - a) / (2 * min(abs(value - u) for u in used) + (b - a))
                            used.add(value)
                    else:
                        found.append({"id": arb, "ext": ext, "id_hex": fid, "start": start, "length": length,
                                      "byte": start // 8, "bit": 7 - start % 8, "size": len(data), "order": order,
                                      "signed": signed, "scale": scale, "offset": offset, "chance": chance,
                                      "different": len(used), "reads": [round(v, 4) for v in got]})
    found.sort(key=lambda f: (-f["different"], f["chance"], f["start"] % 8, abs(1 - f["scale"])))
    out: list[dict] = []
    for f in found:
        span = range(f["start"], f["start"] + f["length"])
        if any(o["id_hex"] == f["id_hex"] and (o["start"] in span or f["start"] in range(o["start"], o["start"] + o["length"]))
               for o in out):
            continue                                          # the same bits read another way
        f["luck"] = float(f"{f['chance'] * tries:.2g}")       # fields that would fit by accident
        out.append(f)
    proven = [f for f in out if f["different"] >= 2 and f["luck"] < 0.2]
    for f in out:
        f["grade"] = "A" if f in proven and len(proven) <= 3 else "B" if f["luck"] < 1 else "C"
    return out[:limit]
