"""Which tests this vehicle needs, and the exact prompts of each.

The tests are data (``data/catalogue.json``): a new one is an edit, not code. A test names the
*capabilities* it needs (``when``), never a fuel, so nothing is written twice: petrol, diesel and
CNG cars share the engine group, a petrol + CNG car gets both fuels and the changeover, an electric
car gets the battery group. The capabilities come from the vehicle form.
"""

from __future__ import annotations

import json
import os
import re
from functools import lru_cache

_PATH = os.path.join(os.path.dirname(__file__), "data", "catalogue.json")

SETS = ("quick", "standard", "full")
SET_LABEL = {"quick": "Quick", "standard": "Standard", "full": "Full"}

FUELS = {
    "petrol": ("Petrol", {"engine", "petrol", "liquid_fuel"}),
    "diesel": ("Diesel", {"engine", "diesel", "liquid_fuel"}),
    "cng": ("CNG", {"engine", "cng"}),
    "petrol_cng": ("Petrol + CNG", {"engine", "petrol", "cng", "bifuel", "liquid_fuel"}),
    "ev": ("Electric", {"ev", "battery", "plug"}),
    "hybrid": ("Hybrid", {"engine", "petrol", "liquid_fuel", "battery"}),
    "plug_in": ("Plug-in hybrid", {"engine", "petrol", "liquid_fuel", "battery", "plug"}),
    "lpg": ("Petrol + LPG", {"engine", "petrol", "bifuel", "liquid_fuel"}),
}
GEARBOXES = {
    "manual": ("Manual", {"clutch", "manual"}, "N, 1, 2, 3, 4, 5, R"),
    "amt": ("AMT", {"selector"}, "N, D, R"),
    "automatic": ("Automatic", {"selector"}, "P, R, N, D"),
    "cvt": ("CVT", {"selector"}, "P, R, N, D"),
    "dct": ("Dual clutch", {"selector"}, "P, R, N, D"),
    "single": ("Single speed", {"selector"}, "R, N, D"),
}
_CAR = {"doors", "belts", "central_lock", "tailgate"}
BODIES = {
    "car": ("Car or SUV", _CAR), "van": ("Van", _CAR), "pickup": ("Pickup", _CAR - {"tailgate"}),
    "truck": ("Truck", {"doors", "belts", "heavy"}), "bus": ("Bus", {"doors", "belts", "heavy"}),
    "three": ("Three wheeler", set()), "two": ("Two wheeler", {"twowheel"}),
}
KEYS = {"key": ("Turn key", {"key"}), "keyless": ("Push button", {"keyless"})}
#: What a car may or may not have. The third value is what a new vehicle starts with.
EQUIPMENT = (
    ("rear_doors", "Rear doors", True), ("power_windows", "Power windows", True), ("ac", "Air conditioning", True),
    ("fog", "Fog lamps", False), ("rear_wiper", "Rear wiper", False), ("defogger", "Rear defogger", False),
    ("sunroof", "Sunroof", False), ("cruise", "Cruise control", False), ("drive_modes", "Drive modes", False),
    ("dc_charge", "DC charging", False),
)

#: Uneven on purpose: a bit that follows an uneven pattern is the signal. Clocks and counters are even.
HOLDS = (3.0, 5.0, 4.0, 3.0, 5.0)
REST_S, END_S = 10.0, 5.0
PACE = {"normal": 1.0, "slow": 1.6}

READINGS = (
    # key, label, unit, how it is written on the bus: (scales, offsets), needs
    ("odometer", "Odometer", "km", ""), ("trip", "Trip", "km", ""), ("speed", "Speed", "km/h", ""),
    ("rpm", "Engine speed", "rpm", "engine"), ("coolant", "Coolant temperature", "°C", "engine"),
    ("fuel_level", "Fuel level", "%", "liquid_fuel"), ("cng_level", "CNG level", "%", "cng"),
    ("soc", "SOC", "%", "battery"), ("range", "Range", "km", ""),
    ("pack_voltage", "Pack voltage", "V", "battery"), ("pack_current", "Pack current", "A", "battery"),
    ("charge_power", "Charge power", "kW", "plug"), ("battery_12v", "12 V battery, by meter", "V", ""),
    ("outside_temp", "Outside temperature", "°C", ""), ("air_pressure", "Air pressure", "bar", "heavy"),
    ("adblue", "AdBlue level", "%", "diesel"), ("dpf", "DPF soot", "%", "diesel"),
    ("engine_hours", "Engine hours", "h", "heavy"), ("other", "Other", "", ""),
)

PHOTOS = (
    # key, label, how much it is needed (1 needed, 0 optional), needs
    ("front", "Front", 1, ""), ("rear", "Rear", 1, ""), ("left", "Left side", 1, ""), ("right", "Right side", 1, ""),
    ("vin_plate", "VIN plate", 1, ""), ("cluster_start", "Cluster at the start", 1, ""),
    ("cluster_end", "Cluster at the end", 1, ""), ("tap_point", "Where the cable is connected", 1, ""),
    ("wires", "Connector pins and wires", 1, ""), ("adapter", "Adapter as connected", 1, ""),
    ("infotainment", "Infotainment screen", 0, ""), ("energy", "Charge or energy screen", 0, "battery"),
    ("app", "Maker's app", 0, ""), ("unit_label", "Telematics unit label", 0, ""),
    ("fuse_box", "Fuse box", 0, ""), ("other", "Other", 0, ""),
)


@lru_cache(maxsize=1)
def load() -> dict:
    with open(_PATH, encoding="utf-8") as f:
        return json.load(f)


def _names(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"[,;/]", text or "") if p.strip()]


def capabilities(vehicle: dict, requests: bool = False) -> set[str]:
    """What this vehicle can do, as the words the catalogue asks for."""
    caps: set[str] = set()
    for key, table in (("fuel", FUELS), ("gearbox", GEARBOXES), ("body", BODIES), ("key", KEYS)):
        caps |= set(table.get(vehicle.get(key) or ("car" if key == "body" else ""), ("", set()))[1])
    equip = vehicle.get("equipment")
    for name, _label, default in EQUIPMENT:
        if (equip or {}).get(name, default):
            caps.add(name)
    if "doors" not in caps:
        caps -= {"rear_doors", "power_windows", "ac", "defogger", "rear_wiper", "sunroof"}
    if "plug" not in caps:
        caps.discard("dc_charge")
    if requests:
        caps.add("requests")
    return caps


def _fits(when: list[str], caps: set[str]) -> bool:
    return all((w[4:] not in caps) if w.startswith("not ") else (w in caps) for w in when or ())


def for_vehicle(table: tuple, caps: set[str]) -> list[tuple]:
    """Photo slots and reading fields that make sense for this vehicle."""
    return [row for row in table if not row[-1] or row[-1] in caps]


def _resolve(test: dict, vehicle: dict, caps: set[str]) -> dict | None:
    """A catalogue entry for this car: the gears and drive modes it really has, its own words."""
    t = {k: v for k, v in test.items() if k != "when"}
    if t.get("from") == "gears":
        gears = _names(vehicle.get("gears") or GEARBOXES.get(vehicle.get("gearbox") or "", ("", set(), ""))[2])
        if len(gears) < 2:
            return None
        t["states"] = [{"name": g, "say": f"Select {g}"} for g in gears]
        order = list(range(len(gears)))
        if "manual" in caps and "N" in gears:             # through neutral, as a gearbox is used
            n = gears.index("N")
            order = [n] + [x for g in order if g != n for x in (g, n)]
            t["repeat"] = 1
        else:
            order += order[-2::-1]
        t["order"] = order
        if "manual" in caps and t.get("start_manual"):
            t["start"] = t["start_manual"]
    elif t.get("from") == "drive_modes":
        modes = _names(vehicle.get("drive_modes") or "") or ["Mode 1", "Mode 2", "Mode 3"]
        if len(modes) < 2:
            return None
        t["states"] = [{"name": m, "say": f"Select {m}"} for m in modes]
        t["order"] = list(range(len(modes)))
    if "ev" in caps and t.get("states"):
        t["states"] = [{**s, "say": s.get("say_ev", s["say"])} for s in t["states"]]
    t.setdefault("pace", "auto")
    if t["kind"] == "switch":
        t.setdefault("cycles", 5)
    return t


def plan(vehicle: dict, *, which: str = "standard", requests: bool = False, custom: list | None = None) -> list[dict]:
    """The groups and tests for a vehicle, in the order to do them.

    Every fitting test is returned with ``in_set``: the list shows the chosen set, and a person who
    has ten minutes left can still open the rest."""
    caps = capabilities(vehicle, requests)
    level = SETS.index(which) if which in SETS else 1
    out = []
    for g in load()["groups"]:
        if not _fits(g.get("when", []), caps):
            continue
        tests = []
        for raw in g["tests"]:
            if not _fits(raw.get("when", []), caps):
                continue
            t = _resolve(raw, vehicle, caps)
            if t:
                t["group"] = g["id"]
                t["in_set"] = SETS.index(t.get("set", "standard")) <= level
                t["seconds"] = round(duration(t))
                tests.append(t)
        if tests:
            out.append({"id": g["id"], "name": g["name"], "tests": tests})
    if custom:
        own = []
        for raw in custom:
            t = _resolve(raw, vehicle, caps)
            if t:
                t.update(group="own", in_set=True, seconds=round(duration(t)), own=True)
                own.append(t)
        out.append({"id": "own", "name": "Your own", "tests": own})
    return out


def find(plan_: list[dict], test_id: str) -> dict:
    for g in plan_:
        for t in g["tests"]:
            if t["id"] == test_id:
                return t
    raise KeyError(test_id)


def custom_test(data: dict, taken: set[str]) -> dict:
    """A test the person describes: a name, the two (or more) states, how often."""
    title = " ".join(str(data.get("title", "")).split())[:60]
    if not title:
        raise ValueError("Give the test a name")
    states = [s for s in (_names(data.get("states", "")) or ["Off", "On"])][:12]
    if len(states) < 2:
        raise ValueError("Give at least two states, such as Off, On")
    base = "own_" + (re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_") or "test")
    tid, n = base, 2
    while tid in taken:
        tid, n = f"{base}_{n}", n + 1
    signal = "".join(w[:1].upper() + w[1:] for w in re.findall(r"[A-Za-z0-9]+", title)) or "Signal"
    if signal[0].isdigit():
        signal = "S" + signal
    t = {"id": tid, "title": title, "set": "quick", "signal": signal[:32],
         "pace": "tap" if data.get("pace") == "tap" else "auto", "start": str(data.get("start", ""))[:160],
         "states": [{"name": s, "say": f"{title}: {s}"} for s in states]}
    if len(states) == 2:
        t.update(kind="switch", cycles=max(2, min(20, int(data.get("cycles") or 5))))
    else:
        t.update(kind="states", order=list(range(len(states))) + [0], repeat=max(1, min(5, int(data.get("cycles") or 2))))
    return t


# ----- the prompts, one after the other ----------------------------------------
def script(test: dict, pace: str = "normal") -> list[dict]:
    """The phases of a test. Each has what to say, which state it asks for, and either how long to
    hold it or that the person taps when it is done (then ``s`` is how long to keep it still)."""
    if test["kind"] == "guide":
        out = []
        for s in test["steps"]:
            out.append({"kind": "guide", "state": 0, "say": s["say"], "s": float(s.get("s", 0)),
                        "tap": bool(s.get("tap")), "until": s.get("until", "")})
        return out
    if test["kind"] == "request":
        return [{"kind": "request", "state": 0, "say": "Asking the car. Leave everything as it is",
                 "s": float(test.get("seconds", 20)), "tap": False, "until": ""}]
    factor = PACE["slow"] if pace == "slow" or test.get("pace") == "slow" else PACE.get(pace, 1.0)
    tap = test.get("pace") == "tap"
    states = test["states"]
    out = [{"kind": "rest", "state": 0, "say": states[0]["say"] + " and wait", "s": REST_S, "tap": False,
            "cycle": 0, "until": ""}]
    if test["kind"] == "switch":
        for c in range(test["cycles"]):
            for k, state in enumerate((1, 0)):
                hold = HOLDS[(2 * c + k) % len(HOLDS)]
                out.append({"kind": "act", "state": state, "say": states[state]["say"], "cycle": c + 1, "until": "",
                            "tap": tap, "s": round((3.0 if tap else hold) * (1.0 if tap else factor), 1)})
    else:
        order = test.get("order") or list(range(len(states)))
        walk = (order * test.get("repeat", 1))[1:] + ([order[0]] if order[-1] != order[0] else [])
        hold = float(test.get("hold", 4))
        prev = order[0]
        visits = 0
        for state in walk:
            if state == prev:
                continue
            visits += 1
            out.append({"kind": "act", "state": state, "say": states[state]["say"], "cycle": visits, "until": "",
                        "tap": tap, "s": round(hold if tap else (hold + HOLDS[visits % len(HOLDS)] - 4) * factor, 1)})
            prev = state
    out.append({"kind": "end", "state": out[-1]["state"], "say": "Leave it like this", "s": END_S, "tap": False,
                "cycle": out[-1].get("cycle", 0), "until": ""})
    return out


def duration(test: dict) -> float:
    """Seconds a test takes: a tapped step is counted with the time a person needs for it."""
    return sum(p["s"] + (6.0 if p["tap"] else 0.0) if p["until"] != "silent" else 120.0 for p in script(test))


def asked(test: dict) -> int:
    if test["kind"] == "switch":
        return test["cycles"]
    return len(test.get("states", []))
