"""A QR code for the phone address, as an SVG. Byte mode, error level M, versions 1 to 6.

Written here because it is one short address: a library for it would be one more thing to ship.
ISO/IEC 18004; the numbers in the comments are its clauses.
"""

from __future__ import annotations

# version -> (error codewords per block, data codewords of each block)                      (table 9)
_BLOCKS = {1: (10, [16]), 2: (16, [28]), 3: (26, [44]), 4: (18, [32, 32]), 5: (24, [43, 43]), 6: (16, [27] * 4)}
_ALIGN = {1: None, 2: 18, 3: 22, 4: 26, 5: 30, 6: 34}

_EXP, _LOG = [0] * 512, [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i], _LOG[_x] = _x, _i
    _x = _x << 1 ^ (0x11D if _x & 0x80 else 0)
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _mul(a: int, b: int) -> int:
    return _EXP[_LOG[a] + _LOG[b]] if a and b else 0


def _rs(data: list[int], n: int) -> list[int]:
    gen = [1]
    for i in range(n):                                        # (x - a^0)(x - a^1)...
        gen = [a ^ b for a, b in zip(gen + [0], [0] + [_mul(g, _EXP[i]) for g in gen])]
    rem = data + [0] * n
    for i in range(len(data)):
        f = rem[i]
        if f:
            for j, g in enumerate(gen):
                rem[i + j] ^= _mul(g, f)
    return rem[-n:]


def _codewords(text: bytes) -> tuple[int, list[int]]:
    for version, (ec, blocks) in _BLOCKS.items():
        room = sum(blocks)
        if len(text) + 2 <= room:
            break
    else:
        raise ValueError("Too long for this QR code")
    bits = "0100" + f"{len(text):08b}" + "".join(f"{b:08b}" for b in text)
    bits += "0" * min(4, room * 8 - len(bits))
    bits += "0" * (-len(bits) % 8)
    data = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)]
    data += [(0xEC, 0x11)[i % 2] for i in range(room - len(data))]
    parts, at = [], 0
    for size in blocks:
        parts.append(data[at:at + size])
        at += size
    checks = [_rs(p, ec) for p in parts]
    out = [p[i] for i in range(max(blocks)) for p in parts if i < len(p)]
    return version, out + [c[i] for i in range(ec) for c in checks]


_MASKS = (lambda r, c: (r + c) % 2, lambda r, c: r % 2, lambda r, c: c % 3, lambda r, c: (r + c) % 3,
          lambda r, c: (r // 2 + c // 3) % 2, lambda r, c: r * c % 2 + r * c % 3,
          lambda r, c: (r * c % 2 + r * c % 3) % 2, lambda r, c: ((r + c) % 2 + r * c % 3) % 2)


def _format(mask: int) -> int:
    """Level M is 00, so the five bits are the mask. BCH(15,5), then the fixed pattern.  (7.9)"""
    v = mask << 10
    for i in range(14, 9, -1):
        if v >> i & 1:
            v ^= 0x537 << (i - 10)
    return (mask << 10 | v) ^ 0x5412


def _frame(version: int) -> tuple[list[list], list[list[bool]]]:
    n = 17 + 4 * version
    m = [[0] * n for _ in range(n)]
    fixed = [[False] * n for _ in range(n)]

    def put(r, c, v):
        if 0 <= r < n and 0 <= c < n:
            m[r][c], fixed[r][c] = int(v), True

    for r0, c0 in ((0, 0), (0, n - 7), (n - 7, 0)):            # finders with their white border
        for r in range(-1, 8):
            for c in range(-1, 8):
                ring = max(abs(r - 3), abs(c - 3))
                put(r0 + r, c0 + c, ring != 2 and ring != 4)
    for i in range(8, n - 8):                                  # timing
        put(6, i, i % 2 == 0)
        put(i, 6, i % 2 == 0)
    if _ALIGN[version]:
        a = _ALIGN[version]
        for r in range(-2, 3):
            for c in range(-2, 3):
                put(a + r, a + c, max(abs(r), abs(c)) != 1)
    for i in range(9):                                         # room for the format bits
        for r, c in ((8, i), (i, 8)):
            if not fixed[r][c]:
                put(r, c, 0)
    for i in range(8):
        put(8, n - 1 - i, 0)
        put(n - 1 - i, 8, 0)
    put(n - 8, 8, 1)                                           # always dark
    return m, fixed


def _format_cells(n: int) -> list[tuple]:
    """Where bit i (14 first) of the format goes, both copies.                           (figure 25)"""
    a = [(8, c) for c in (0, 1, 2, 3, 4, 5, 7, 8)] + [(r, 8) for r in (7, 5, 4, 3, 2, 1, 0)]
    b = [(n - 1 - i, 8) for i in range(7)] + [(8, n - 8 + i) for i in range(8)]
    return list(zip(a, b))


def _path(n: int):
    """The zigzag the data is laid in: two columns at a time, from the bottom right.      (7.7.3)"""
    up, c = True, n - 1
    while c > 0:
        if c == 6:
            c -= 1
        for r in (range(n - 1, -1, -1) if up else range(n)):
            yield r, c
            yield r, c - 1
        up, c = not up, c - 2


def _penalty(m: list[list[int]]) -> int:
    n, total = len(m), 0
    for lines in (m, [list(x) for x in zip(*m)]):
        for line in lines:
            run = 1
            for a, b in zip(line, line[1:] + [None]):
                if a == b:
                    run += 1
                    continue
                total += run - 2 if run >= 5 else 0
                run = 1
            s = "".join(map(str, line))
            total += 40 * sum(s.startswith(p, i) for i in range(n - 10) for p in ("10111010000", "00001011101"))
    total += 3 * sum(m[r][c] == m[r][c + 1] == m[r + 1][c] == m[r + 1][c + 1] for r in range(n - 1) for c in range(n - 1))
    dark = sum(map(sum, m)) * 100 / (n * n)
    return total + 10 * int(abs(dark - 50) // 5)


def matrix(text: str) -> list[list[int]]:
    version, words = _codewords(text.encode("utf-8"))
    base, fixed = _frame(version)
    n = len(base)
    bits = "".join(f"{w:08b}" for w in words)
    cells = [(r, c) for r, c in _path(n) if not fixed[r][c]]
    best = None
    for k, rule in enumerate(_MASKS):
        m = [row[:] for row in base]
        for i, (r, c) in enumerate(cells):
            m[r][c] = (int(bits[i]) if i < len(bits) else 0) ^ (rule(r, c) == 0)
        fmt = _format(k)
        for i, (a, b) in enumerate(_format_cells(n)):
            v = fmt >> (14 - i) & 1
            m[a[0]][a[1]] = m[b[0]][b[1]] = v
        p = _penalty(m)
        if best is None or p < best[0]:
            best = (p, m)
    return best[1]


def svg(text: str) -> str:
    """Dark on white with the four-module border scanners need, in both themes."""
    m = matrix(text)
    n = len(m) + 8
    d = "".join(f"M{c + 4} {r + 4}h1v1h-1z" for r, row in enumerate(m) for c, v in enumerate(row) if v)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {n} {n}" shape-rendering="crispEdges">'
            f'<path d="M0 0h{n}v{n}H0z" fill="white"/><path d="{d}" fill="black"/></svg>')
