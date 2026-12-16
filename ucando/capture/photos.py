"""What a photo says about itself, and how to take the place out of it before sharing.

A phone writes into every photo when it was taken, and usually *where*. The first is worth keeping
(a photo added in the evening still belongs to the morning's test); the second must not travel with
a session someone shares without private details.
"""

from __future__ import annotations

import struct
from typing import Optional


def kind(data: bytes) -> Optional[str]:
    """The type by its content, never by its name. None: not a photo we take."""
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[4:8] == b"ftyp" and data[8:12] in (b"heic", b"heix", b"mif1", b"heif", b"hevc", b"msf1"):
        return "heic"
    return None


def _segments(data: bytes):
    """JPEG header segments: (marker, start, end of the segment)."""
    i = 2
    while i + 4 <= len(data) and data[i] == 0xFF:
        marker = data[i + 1]
        if marker == 0xDA or 0xD0 <= marker <= 0xD9:            # the picture itself begins
            return
        size = int.from_bytes(data[i + 2:i + 4], "big")
        yield marker, i, min(len(data), i + 2 + size)
        i += 2 + size


def _exif(data: bytes) -> Optional[bytes]:
    if kind(data) != "jpg":
        return None
    for marker, a, b in _segments(data):
        if marker == 0xE1 and data[a + 4:a + 10] == b"Exif\0\0":
            return data[a + 10:b]
    return None


def _tags(tiff: bytes, at: int, order: str) -> dict[int, tuple]:
    out = {}
    n = struct.unpack_from(order + "H", tiff, at)[0]
    for i in range(min(n, 200)):
        tag, typ, count, value = struct.unpack_from(order + "HHI4s", tiff, at + 2 + 12 * i)
        out[tag] = (typ, count, value)
    return out


def _read(data: bytes) -> tuple[str, int]:
    """(taken "2026-12-16 10:30:00" or "", orientation 1-8)"""
    tiff = _exif(data)
    if not tiff:
        return "", 1
    try:
        order = "<" if tiff[:2] == b"II" else ">"
        tags = _tags(tiff, struct.unpack_from(order + "I", tiff, 4)[0], order)
        turn = struct.unpack(order + "H", tags[0x0112][2][:2])[0] if 0x0112 in tags else 1
        when = ""
        for table, tag in ((0x8769, 0x9003), (None, 0x0132)):
            t = tags
            if table:
                if table not in tags:
                    continue
                t = _tags(tiff, struct.unpack(order + "I", tags[table][2])[0], order)
            if tag in t:
                at = struct.unpack(order + "I", t[tag][2])[0]
                raw = tiff[at:at + 19].decode("ascii", "ignore")
                if len(raw) == 19 and raw[4] == ":":
                    when = raw[:10].replace(":", "-") + raw[10:]
                    break
        return when, turn if 1 <= turn <= 8 else 1
    except (struct.error, IndexError, KeyError):
        return "", 1


def taken(data: bytes) -> str:
    """When the camera says the photo was taken, in the camera's own local time."""
    return _read(data)[0]


def without_place(data: bytes) -> Optional[bytes]:
    """The same picture without anything the camera wrote into it, except which way is up.
    None when this type cannot be cleaned here: such a photo is then left out instead."""
    k = kind(data)
    if k == "jpg":
        turn = _read(data)[1]
        out = bytearray(b"\xff\xd8")
        if turn != 1:
            tiff = b"MM\0*\0\0\0\x08" + struct.pack(">HHHIHHI", 1, 0x0112, 3, 1, turn, 0, 0)
            out += b"\xff\xe1" + struct.pack(">H", 2 + 6 + len(tiff)) + b"Exif\0\0" + tiff
        end = 2
        for marker, a, b in _segments(data):
            end = b
            if not (0xE1 <= marker <= 0xEF or marker == 0xFE) or marker == 0xE2 or marker == 0xEE:   # keep colour
                out += data[a:b]
        return bytes(out) + data[end:]
    if k == "png":
        out, i = bytearray(data[:8]), 8
        while i + 8 <= len(data):
            n, name = struct.unpack_from(">I4s", data, i)
            if name not in (b"eXIf", b"tEXt", b"iTXt", b"zTXt", b"tIME"):
                out += data[i:i + 12 + n]
            i += 12 + n
        return bytes(out)
    return None
