"""Read the raw packets a telematics device sent, as the cloud stored them.

The input is the platform's raw-log export: a CSV with a ``message`` column, one
packet a row::

    Tue Dec 15 11:14:18 IST 2026 | <imei> | $MMI,...,00000155:0400007FC000FF42;...*CD | null

(a text file with one ``$...*CC`` packet a line reads the same way). The CAN data in
it is **raw frames** - ``<8-digit id>:<payload>`` - exactly as the device forwarded
them, which is what makes a byte-for-byte comparison with the bus possible. Nothing
here decodes a signal.

Packet layout (38 fields after the header, positions fixed, read from live packets):
version, firmware, type, alert id, live/history, IMEI, registration, GPS fix, date,
time (UTC), position, speed, ..., the CAN field, the over-the-air field in brackets,
the packet's own running number. The CAN field is found by its content, not its
position, so a field added in front of it does not break the reading.

The checksum is CRC-8 (polynomial 0x07, start 0) over everything from ``$`` to ``*``,
both included.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30), "IST")
_ZONES = {"IST": IST, "UTC": timezone.utc, "GMT": timezone.utc}

ALERTS = {
    1: "Location update", 2: "Location update (history)", 3: "Main battery disconnected",
    4: "Low battery", 5: "Low battery removed", 6: "Main battery connected",
    7: "Ignition on", 8: "Ignition off", 9: "GPS box opened", 10: "Emergency on",
    11: "Emergency off", 12: "Over-the-air parameter change", 13: "Harsh braking",
    14: "Harsh acceleration", 15: "Rash turning", 16: "Device tampered",
}

_PACKET = re.compile(r"\$[A-Za-z0-9_]+,[^$]*\*[0-9A-Fa-f]{2}(?![0-9A-Fa-f])")
_HEAD = re.compile(r"^\s*(?:\w{3} )?(\w{3} +\d{1,2} \d{2}:\d{2}:\d{2})(?: (\w+))? (\d{4})\s*\|\s*([^|]*)\|")
_CAN_FIELD = re.compile(r"^(?:[0-9A-Fa-f]{1,8}:[0-9A-Fa-f]*;?)+$")
_TAIL = re.compile(r",(\([^$]*\)),(\d+)$")          # over-the-air field, running number

#: Fields before the CAN data, by position after the header.
_FIELDS = ("version", "firmware", "type", "alert_id", "status", "imei", "registration", "gps_fix",
           "date", "time", "lat", "lat_dir", "lon", "lon_dir", "speed", "heading", "satellites",
           "altitude", "pdop", "hdop", "operator", "ignition", "main_power", "main_v", "battery_v",
           "tamper", "gsm", "mcc", "mnc", "lac", "cell", "di", "do", "ai1", "ai2")

#: What the packet window shows, in packet order: key, label, unit.
LABELS = (
    ("version", "Packet version", ""), ("firmware", "Firmware", ""), ("type", "Packet type", ""),
    ("alert_id", "Alert", ""), ("status", "Live or history", ""), ("imei", "IMEI", ""),
    ("registration", "Registration", ""), ("gps_fix", "GPS fix", ""), ("date", "Date (UTC)", ""),
    ("time", "Time (UTC)", ""), ("lat", "Latitude", ""), ("lon", "Longitude", ""),
    ("speed", "GPS speed", "km/h"), ("heading", "Heading", "°"), ("satellites", "Satellites", ""),
    ("altitude", "Altitude", "m"), ("pdop", "PDOP", ""), ("hdop", "HDOP", ""),
    ("operator", "Operator", ""), ("ignition", "Ignition", ""), ("main_power", "Main power", ""),
    ("main_v", "Main voltage", "V"), ("battery_v", "Battery voltage", "V"), ("tamper", "Tamper", ""),
    ("gsm", "GSM signal", ""), ("mcc", "MCC", ""), ("mnc", "MNC", ""), ("lac", "LAC", ""),
    ("cell", "Cell ID", ""), ("di", "Digital inputs", ""), ("do", "Digital outputs", ""),
    ("ai1", "Analogue input 1", "V"), ("ai2", "Analogue input 2", "V"),
)


def crc8(data: bytes) -> int:
    """CRC-8, polynomial 0x07, start 0. ``crc8(b"123456789") == 0xF4``."""
    crc = 0
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


@dataclass
class Packet:
    raw: str
    n: int = 0                              # place in the log, oldest first
    received: datetime | None = None        # when the cloud logged it
    sent: datetime | None = None            # the device's own clock, same zone
    imei: str = ""
    fields: dict = field(default_factory=dict)
    can: list = field(default_factory=list)          # [(id, payload bytes)]
    can_errors: list = field(default_factory=list)   # pieces of the CAN field not read
    ota: str = ""
    number: int | None = None               # the packet's running number
    crc_given: int | None = None
    crc_calc: int | None = None
    problem: str = ""                       # why the packet could not be read

    @property
    def crc_ok(self) -> bool:
        return self.crc_given is not None and self.crc_given == self.crc_calc

    @property
    def history(self) -> bool:
        return self.fields.get("status", "").upper() == "H"

    @property
    def alert_id(self) -> int | None:
        v = self.fields.get("alert_id", "")
        return int(v) if v.isdigit() else None

    @property
    def alert(self) -> str:
        a = self.alert_id
        return "" if a is None else ALERTS.get(a, f"Alert {a}")

    @property
    def delay_s(self) -> float | None:
        if self.received is None or self.sent is None:
            return None
        return (self.received - self.sent).total_seconds()


@dataclass
class RawLog:
    name: str
    packets: list
    rows: int = 0                           # rows in the file
    unread: int = 0                         # rows holding no packet


def parse_packet(raw: str) -> Packet:
    """One ``$...*CC`` packet. Never raises: what is wrong is said in ``problem``."""
    raw = raw.strip()
    p = Packet(raw=raw)
    star = raw.rfind("*")
    if star < 0:
        p.problem = "no checksum at the end"
        return p
    try:
        p.crc_given = int(raw[star + 1:star + 3], 16)
    except ValueError:
        p.problem = "no checksum at the end"
    p.crc_calc = crc8(raw[:star + 1].encode("latin-1", "replace"))

    body = raw[1:star]
    m = _TAIL.search(body)
    if m:
        p.ota, p.number, body = m.group(1), int(m.group(2)), body[:m.start()]
    tok = body.split(",")
    can_at = next((i for i in range(len(tok) - 1, 5, -1) if _CAN_FIELD.match(tok[i])), None)
    if can_at is not None:
        _read_can(p, tok[can_at])
    if len(tok) - 1 < len(_FIELDS):
        p.problem = p.problem or f"{len(tok) - 1} fields, {len(_FIELDS)} expected"
        for k, v in zip(_FIELDS, tok[1:]):      # what is there still reads
            p.fields[k] = v
        p.imei = p.fields.get("imei", "")
        return p
    p.fields = {k: v.strip() for k, v in zip(_FIELDS, tok[1:])}
    p.imei = p.fields["imei"]
    try:
        utc = datetime.strptime(p.fields["date"] + p.fields["time"], "%d%m%Y%H%M%S")
        p.sent = utc.replace(tzinfo=timezone.utc).astimezone(IST)
    except ValueError:
        p.sent = None                            # no clock yet (no fix since power-up)
    return p


def _read_can(p: Packet, text: str) -> None:
    for piece in text.split(";"):
        if not piece:
            continue
        fid, _, data = piece.partition(":")
        if not data or len(data) % 2 or len(data) > 128:
            p.can_errors.append(piece)
            continue
        p.can.append((int(fid, 16), bytes.fromhex(data)))


def _received(line: str):
    """``(time, imei)`` from the text the cloud puts in front of a packet."""
    m = _HEAD.match(line)
    if not m:
        return None, ""
    try:
        t = datetime.strptime(f"{' '.join(m.group(1).split())} {m.group(3)}", "%b %d %H:%M:%S %Y")
    except ValueError:
        return None, m.group(4).strip()
    zone = _ZONES.get((m.group(2) or "IST").upper())
    return (t.replace(tzinfo=zone).astimezone(IST) if zone else None), m.group(4).strip()


def is_raw_log(text: str) -> bool:
    return bool(_PACKET.search(text[:20000]))


def read(text: str, name: str = "") -> RawLog:
    """Every packet in an export, oldest first."""
    text = text.lstrip("﻿")
    if not text.strip():
        raise ValueError("the file is empty")
    lines = None
    head = text.split("\n", 1)[0]
    if "message" in head.lower() and "$" not in head:
        rows = csv.DictReader(io.StringIO(text))
        col = next((c for c in rows.fieldnames or [] if (c or "").strip().lower() == "message"), None)
        if col:
            lines = [r.get(col) or "" for r in rows]
    if lines is None:
        lines = [ln for ln in text.splitlines() if ln.strip()]

    packets, unread = [], 0
    for line in lines:
        found = _PACKET.findall(line)
        if not found:
            unread += 1
            continue
        when, imei = _received(line)
        for raw in found:
            p = parse_packet(raw)
            p.received = when
            p.imei = p.imei or imei
            packets.append(p)
    if not packets:
        raise ValueError("no device packets in it. A raw log export has a \"message\" column of "
                         "$...*CC packets")
    # Exports come newest first. Turn the file round before the stable sort, so packets
    # logged in the same second stay in the order they arrived.
    timed = [p.received for p in packets if p.received]
    if len(timed) > 1 and timed[0] > timed[-1]:
        packets.reverse()
    if len(timed) == len(packets):
        packets.sort(key=lambda p: p.received)
    for i, p in enumerate(packets):
        p.n = i + 1
    return RawLog(name=name, packets=packets, rows=len(lines), unread=unread)
