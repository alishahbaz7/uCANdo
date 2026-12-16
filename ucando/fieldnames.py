"""Field names for the Signature JSON: the platform's own name where it has one.

The cloud shows a signal under the title it keeps for that ``fieldName`` in its
**header list** (``{"canSpeed": {"title": "CAN Speed", "unit": "km/h"}, ...}``). A
name that is not in the list arrives as data without a title, so the rules for the
JSON uCANdo writes are:

1. a header for the signal exists -> its key is the field name, **letter for
   letter** (the list itself holds ``PackCurrent`` and ``breakPedal``; correcting
   their spelling would miss the header);
2. no header -> the signal's own name, starting with a small letter, no spaces.

The list is the platform's, not uCANdo's: it is uploaded once and kept in the data
folder (:class:`HeaderList`), never in this repository. Without one, rule 2 applies
to every name.

How a header is found, strongest first: the same name; the same name in another
case; the title spelled out (``DriveMode`` = "Drive Mode"); a known other word for
the title (``soc`` = "State Of Charge"). A header whose unit contradicts the
signal's is not used: ``energy`` in kWh is not a header in Wh.
"""

from __future__ import annotations

import difflib
import json
import os
import re
from pathlib import Path

# Other words for a title, as signals are named in DBC files. Left: the signal name,
# letters and digits only. Right: the header title, the same way.
_ALIASES = {
    "soc": "stateofcharge", "socpercent": "stateofcharge", "batterysoc": "stateofcharge",
    "hvsoc": "stateofcharge", "soh": "stateofbatteryhealth", "sohpercent": "stateofbatteryhealth",
    "stateofhealth": "stateofbatteryhealth",
    "dte": "distancetoempty", "rangetoempty": "distancetoempty", "range": "distancetoempty",
    "odometer": "canodometer", "odo": "canodometer", "totalodometer": "canodometer",
    "vehiclespeed": "canspeed", "vehspeed": "canspeed",
    "handbrake": "parkingbrake", "parkbrake": "parkingbrake", "epb": "parkingbrake",
    "brake": "brakepedal", "brakesignal": "brakepedal", "breakpedal": "brakepedal",
    "accelpedal": "acceleratorpedal", "acceleratorpedalposition": "acceleratorpedal",
    "accelpedalposition": "acceleratorpedal",
    "seatbeltdriver": "driverseatbelt",
    "driverdoorajar": "driverdoor", "driverdooropen": "driverdoor", "doordriver": "driverdoor",
    "passengerdoorajar": "passengerdoor", "passengerdooropen": "passengerdoor",
    "doorpassenger": "passengerdoor",
    "celltempmax": "maxcelltemp", "celltempmin": "mincelltemp",
    "maxcelltemperature": "maxcelltemp", "mincelltemperature": "mincelltemp",
    "cellvoltagemax": "cellvoltmax", "cellvoltagemin": "cellvoltmin",
    "cellvoltageavg": "cellvoltavg", "cellvoltageaverage": "cellvoltavg",
    "packvoltage": "packvoltage1", "batterycurrent": "packcurrent", "hvcurrent": "packcurrent",
    "acmainsvoltage": "obcacvoltage", "acmainscurrent": "obcaccurrent",
    "gear": "gearselector", "gearposition": "gearselector",
    "enginespeed": "enginerpm", "rpm": "enginerpm", "accelpedalpos": "acceleratorpedal",
    # "#" stands for the number of a numbered family
    "batttemp#": "temp#", "batterytemp#": "temp#", "battemp#": "temp#",
}

# Units that say the same thing; a pair that is not here and not equal is a conflict.
_UNITS = {
    "a": "a", "amp": "a", "amps": "a", "v": "v", "volt": "v", "volts": "v",
    "c": "c", "degc": "c", "celsius": "c", "km/h": "kmh", "kmh": "kmh", "kph": "kmh",
    "km/hr": "kmh", "kw/h": "kwh", "kwh": "kwh", "%": "%", "percent": "%",
    "min": "min", "mins": "min", "minute": "min", "minutes": "min",
}


def _plain(s) -> str:
    """Letters and digits only; ``01`` counts as ``1``."""
    return re.sub(r"(?<!\d)0+(?=\d)", "", re.sub(r"[^a-z0-9]", "", str(s or "").lower()))


def _alias(plain: str) -> str | None:
    if plain in _ALIASES:
        return _ALIASES[plain]
    m = re.fullmatch(r"(\D+)(\d+)(\D*)", plain)
    to = _ALIASES.get(f"{m[1]}#{m[3]}") if m else None
    return to.replace("#", m[2]) if to else None


def _family(name: str) -> str | None:
    """``Cell07_Voltage`` -> ``cell#voltage``; None for a name without a number."""
    plain = re.sub(r"[^a-z0-9]", "", str(name).lower())
    return re.sub(r"\d+", "#", plain) if re.search(r"\d", plain) else None


def _unit(u) -> str:
    s = re.sub(r"[\s°�º]", "", str(u or "")).lower()
    return "" if s in ("", "none", "-") else _UNITS.get(s, s)


def small_letter(name: str) -> str:
    """``"Cell Volt Max"`` -> ``cellVoltMax``; ``DTE`` -> ``dte``; ``HVBatt`` -> ``hvBatt``.

    Only the start and the spaces change: an underscore or a digit further in is the
    author's own spelling.
    """
    words = str(name or "").split()
    if not words:
        return ""
    s = words[0] + "".join(w[:1].upper() + w[1:] for w in words[1:])
    # A leading run of capitals is one word: all of it goes small, up to the capital
    # that starts the next word.
    m = re.match(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]+(?![a-z])|[A-Z]", s)
    return s[:m.end()].lower() + s[m.end():] if m else s


def follows_rule(name: str) -> bool:
    """Small first letter and no spaces."""
    return bool(name) and not re.search(r"\s", name) and not name[0].isupper()


class HeaderList:
    """The platform's header list: ``{field name: {title, unit}}``, kept on disk."""

    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self.headers: dict[str, dict] = {}
        self.source = ""
        self._index()
        if self.path and self.path.exists():
            try:
                saved = json.loads(self.path.read_text(encoding="utf-8"))
                self.headers = {str(k): {"title": str(v.get("title") or ""), "unit": str(v.get("unit") or "")}
                                for k, v in saved["headers"].items()}
                self.source = str(saved.get("source") or "")
                self._index()
            except Exception:
                self.headers, self.source = {}, ""     # a damaged file is no list at all
                self._index()

    def __len__(self) -> int:
        return len(self.headers)

    def __contains__(self, name) -> bool:
        return name in self.headers

    @staticmethod
    def read(text: str) -> dict:
        """``{name: {title, unit}}`` from an uploaded list, or ``ValueError``."""
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise ValueError(f"not a JSON file ({exc})") from None
        if not isinstance(data, dict) or not data:
            raise ValueError("not a header list: expected {\"fieldName\": {\"title\": …}, …}")
        out = {str(k).strip(): {"title": re.sub(r"\s+", " ", str(v.get("title") or "")).strip(),
                                "unit": re.sub(r"\s+", " ", str(v.get("unit") or "")).strip()}
               for k, v in data.items() if isinstance(v, dict) and "title" in v}
        if len(out) < max(1, len(data) // 2):
            raise ValueError("not a header list: the entries carry no title")
        return out

    def replace(self, text: str, source: str = "") -> int:
        """Use this list from now on. The file is written whole before it counts."""
        self.headers, self.source = self.read(text), source
        self._index()
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"source": source, "headers": self.headers},
                                      ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self.path)
        return len(self.headers)

    def clear(self) -> None:
        self.headers, self.source = {}, ""
        self._index()
        if self.path:
            self.path.unlink(missing_ok=True)

    def _index(self) -> None:
        self._by_key: dict[str, list] = {}
        self._by_title: dict[str, list] = {}
        for k, h in self.headers.items():
            self._by_key.setdefault(k.lower(), []).append(k)
            self._by_title.setdefault(_plain(h["title"]), []).append(k)
        self._by_title.pop("", None)

    def info(self) -> dict:
        return {"count": len(self.headers), "source": self.source}

    def title(self, name: str) -> str:
        return self.headers.get(name, {}).get("title", "")

    def find(self, name: str, unit: str = "") -> str | None:
        """The header for a signal, or None. ``unit`` rules out a contradicting one."""
        if name in self.headers:
            return name
        plain = _plain(name)
        if not plain:
            return None

        def fits(key):
            have, want = _unit(unit), _unit(self.headers[key]["unit"])
            return not have or not want or have == want

        same = [k for k in self._by_key.get("".join(str(name).split()).lower(), []) if fits(k)]
        if same:
            return same[0]
        for title in (plain, _alias(plain)):
            keys = [k for k in self._by_title.get(title, []) if fits(k)] if title else []
            if keys:
                # Several headers can share a title ("Driver Door" = driverDoor and
                # doorDriver): the one spelled most like its title, then list order.
                return max(keys, key=lambda k: difflib.SequenceMatcher(
                    None, _plain(k), title).ratio())
        return None


def json_names(model: dict, headers: HeaderList | None = None, base_names: dict | None = None):
    """``({(frame_id, name): field name}, [(frame_id, name, field name, has header)])``.

    Field names are unique across the file, because the cloud keys on them. A header
    two signals ask for goes to the one already named so, else to the first; the
    other keeps its own name. A numbered family (``Cell1`` ... ``Cell36``) takes headers
    together or not at all: cells 10 to 23 under the platform's names and the rest under
    their own would read as two batteries. ``base_names`` are names already changed to keep them
    apart (see ``convert._dedupe_signal_names``).
    """
    headers = headers if headers is not None else HeaderList()
    base_names = base_names or {}
    sigs = [(m["frame_id"], s["name"], base_names.get((m["frame_id"], s["name"]), s["name"]),
             s.get("unit") or "") for m in model["messages"] for s in m["signals"]]
    taken = {cur for _, _, cur, _ in sigs if cur in headers}
    found = {cur: headers.find(cur, unit) for _, _, cur, unit in sigs}
    partial = {_family(cur) for cur, hit in found.items() if not hit} - {None}
    out, changes = {}, []
    for fid, name, cur, unit in sigs:
        if cur in headers:
            new = cur
        else:
            new = None if _family(cur) in partial else found[cur]
            if not new or new in taken:
                new = small_letter(cur)
                stem, n = new, 2
                while new in taken:
                    new, n = f"{stem}{n}", n + 1
        taken.add(new)
        out[(fid, name)] = new
        if new != name:
            changes.append((fid, name, new, new in headers))
    return out, changes
