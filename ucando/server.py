"""FastAPI application: REST control plane + live WebSocket + static UI.

Holds one instance of every subsystem and the single :class:`BusManager`.
Subsystems that observe live traffic (Signal Viewer, Protocol monitor) register
a tap on the bus manager so they survive reconnects; subsystems that transmit
(Replay, TX Scheduler) call ``bus.send``.
"""

from __future__ import annotations

import asyncio
import hashlib
from contextlib import asynccontextmanager
import io
import logging
import mimetypes
import os
import threading
from collections import deque

from fastapi import FastAPI, UploadFile, File, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, PlainTextResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import __app_name__, __version__
from . import applog
from . import install
from .update.service import UpdateService
from .bus_manager import BusManager
import can

from .config import Config
from .dashboard import Dashboard
from .device_enum import enumerate_all
from .dbc_builder import DbcModel
from .drivers import DriverAssistant
from .dtc import DtcMonitor
from .jobs import JobRunner
from . import preflight
from .derived import EV_SIGNAL_HINTS, detect_ev_keys, ev_charge_channels
from .oem_db import TARGET_OEMS, OemDatabase, fingerprint_from_id_stats
from .vin import (is_valid_format as vin_is_valid, normalise as vin_normalise,
                  split as vin_split)
from .protocol import ProtocolDecoder
from .rules import RulesEngine
from .scripting import ScriptContext, run_script
from .simulation import RestbusSimulator
from .registry import RE_ENGINES, describe_all, load_plugins
from .replay import LogReplayer
from .re_engines.diff import StateSniffer, compare_logs
from .re_engines.correlate import correlate_log
from .resession import RESession, populate_from_log
from .guided import list_protocols
from .reverse import analyze_log
from .scheduler import TxScheduler
from .signals import SignalViewer
from .storage import Storage, adopt_legacy_db
from . import txproject
from . import txpatch
from . import txverify
from . import framedecode, jsondecode
from . import fieldnames, logstore, sigcheck
from .cloudcheck import CloudCheck
from .cloudcheck.check import Reference
from .cloudcheck.excel import workbook as _cloud_workbook
from .capture.api import router as _studio_router
from .capture.studio import Studio
from . import usage as usage_mod
from . import channel

import sys

# Path resolution works both from source and from a PyInstaller bundle:
#  • BUNDLE   = read-only assets (web/, packaged data). Frozen → sys._MEIPASS.
#  • APP_HOME = writable area for logs/recordings/db. Frozen → next to the .exe,
#               so user data persists across runs (the onefile temp dir is wiped).
if getattr(sys, "frozen", False):
    BUNDLE = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
else:
    BUNDLE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Writable state (DB, logs, uploads): channel.app_home() — beside the exe, or the
# repo root, relocatable with UCANDO_HOME (tests) and its pre-v1.4.1 name
# CANFORGE_HOME. main.py reads the same rule to place the app window's profile.
APP_HOME = channel.app_home()
ROOT = BUNDLE
WEB_DIR = os.path.join(BUNDLE, "web")
DATA_DIR = os.path.join(APP_HOME, "data")
LOG_DIR = os.path.join(DATA_DIR, "logs")
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
DRIVER_DIR = os.path.join(DATA_DIR, "drivers")
for d in (LOG_DIR, UPLOAD_DIR, DRIVER_DIR):
    os.makedirs(d, exist_ok=True)

# Rotating error/activity log → data/ucando.log (captures crashes for diagnosis).
applog.setup_logging(os.path.join(DATA_DIR, "ucando.log"))
log = logging.getLogger("ucando.server")
log.info("uCANdo %s starting up", __version__)

#: "release" for the packaged exe, "dev" for a run from source. The banner marks
#: a dev copy so a source run is never mistaken for the build someone was handed,
#: and only a release copy reports usage (ucando/usage.py).
BUILD = channel.CHANNEL

# Usage reporting (user skill app-control): one reporter, started with the app.
usage = usage_mod.create(DATA_DIR, BUILD)

# Self-update (user skill app-updates; ucando/update): a launcher install checks the public release
# channel on start, offers a newer version once and installs it beside this one. Release builds
# only (a source run checks only when UCANDO_UPDATE_MANIFEST_URL points it at a test channel).
updates: UpdateService | None = None


def _update_interrupts() -> list[str]:
    """What restarting into a new version stops, in words — the offer says so before Update."""
    out: list[str] = []
    try:
        st = replayer.status().get("state")
        if st in ("playing", "recovering"):
            out.append("TX replay is playing: it stops")
        elif st == "paused":
            out.append("TX replay is paused: it is unloaded")
    except Exception:
        pass
    try:
        if bus.logger is not None and bus.logger.snapshot(0).get("recording"):
            out.append("A recording is running: it is saved and stops")
    except Exception:
        pass
    try:
        out += studio.interrupts()
    except Exception:
        pass
    try:
        if restbus.status().get("running"):
            out.append("The restbus simulation stops")
    except Exception:
        pass
    if bus.connected:
        out.append("The bus disconnects: connect again after the restart")
    return out


@asynccontextmanager
async def _lifespan(_app):
    global updates
    # Silent by design: a reporter or an updater that cannot start must never stop uCANdo.
    try:
        usage.start()
    except Exception:
        log.exception("usage reporting did not start")
    try:
        updates = UpdateService(data_dir=DATA_DIR, root=install.launcher_root() if install.FROZEN else None,
                                on_event=usage.record, busy_with=_update_interrupts)
        updates.start()
    except Exception:
        log.exception("updates did not start")
    yield
    try:
        studio.close()                   # a session left open: its recording is finished and its report written
    except Exception:
        log.exception("the capture session did not close cleanly")
    try:
        usage.stop()
    except Exception:
        log.exception("usage reporting did not stop cleanly")


app = FastAPI(title=f"{__app_name__} API", version=__version__, lifespan=_lifespan)


@app.exception_handler(Exception)
async def _log_unhandled(request, exc):
    """Last-resort handler: log the full traceback, return a graceful 500."""
    log.exception("Unhandled error on %s %s", request.method, request.url.path)
    try:
        usage.record_error(exc)        # counted in the report: the type and message, never request data
    except Exception:
        pass
    return JSONResponse(status_code=500,
                        content={"ok": False, "error": "internal error (logged to data/ucando.log)"})

# ----- foundation rails (persistence, config, plugins) ---------------------
DB_PATH = os.path.join(DATA_DIR, "ucando.db")            # writable app home (frozen-safe)
try:
    _adopted = adopt_legacy_db(DB_PATH)                  # pre-v1.4.1 data lived in canforge.db
    if _adopted:
        log.info("Adopted pre-rename database %s → %s", _adopted, DB_PATH)
except Exception:
    # Never let a migration failure stop the app from starting — a locked or
    # corrupt legacy file should cost the old data, not the whole session.
    log.exception("Could not adopt the pre-rename database; starting a fresh one")
storage = Storage(DB_PATH)
config = Config(storage)
oem = OemDatabase(storage)
OEM_PACKS_DIR = os.path.join(BUNDLE, "oem_packs")
oem.prune_blank()                                 # drop content-free rows left by older builds
# demo profile + every vehicle in oem_packs/ (idempotent)
oem.seed_builtins(packs_dir=OEM_PACKS_DIR)
driver_assistant = DriverAssistant(DRIVER_DIR)
loaded_plugins = load_plugins()   # auto-imports ucando/plugins/* (self-register)

# ----- subsystems ----------------------------------------------------------
bus = BusManager()
replayer = LogReplayer()
# TX replay waits out a bus that stops taking frames (no ACK / bus-off) instead of stopping:
# this is how it resets or reopens the adapter while it waits.
replayer.set_recover(bus.recover)
scheduler = TxScheduler()
dbc = DbcModel()
viewer = SignalViewer()
dashboard = Dashboard()
dtc = DtcMonitor()
sniffer = StateSniffer()

# ----- automation & simulation (Phase 4, Pillar C) -------------------------
restbus = RestbusSimulator(bus.send)
auto_session = RESession()        # current Auto-RE identification session (A/B/C)
jobs_runner = JobRunner(storage)
rules = RulesEngine(storage, send=bus.send, trigger_job=jobs_runner.run_now)
viewer.add_value_subscriber(rules.on_values)   # rules see decoded signal values

# Protocol monitor: a decoder + bounded buffer fed by a live tap.
proto_decoder = ProtocolDecoder()
proto_recent: deque = deque(maxlen=300)


def _proto_tap(msg):
    res = proto_decoder.decode(msg.arbitration_id, bytes(msg.data), bool(msg.is_extended_id))
    res = {"ts": round(msg.timestamp, 4), "id_hex":
           f"{msg.arbitration_id:0{8 if msg.is_extended_id else 3}X}", **res}
    proto_recent.appendleft(res)


# Live observers registered once; BusManager re-applies them on every connect.
bus.add_tap(viewer.consume)
bus.add_tap(_proto_tap)
bus.add_tap(dashboard.consume)
bus.add_tap(dtc.consume)
bus.add_tap(sniffer.consume)


# ----- job handlers (dispatched by JobRunner by `kind`) --------------------
def _dtc_scan_send() -> dict:
    """Transmit the standard DTC requests (shared by /api/dtc/scan and the job)."""
    bus.send(can.Message(arbitration_id=0x7DF, is_extended_id=False,
                         data=bytes([0x01, 0x03, 0, 0, 0, 0, 0, 0])))
    bus.send(can.Message(arbitration_id=0x7DF, is_extended_id=False,
                         data=bytes([0x01, 0x07, 0, 0, 0, 0, 0, 0])))
    req_id = (6 << 26) | (0xEA << 16) | (0xFF << 8) | 0xF9
    bus.send(can.Message(arbitration_id=req_id, is_extended_id=True,
                         data=bytes([0xCA, 0xFE, 0x00])))
    return {"ok": True, "sent": 3}


def _job_scan(spec):
    if not bus.connected:
        return {"ok": False, "error": "not connected"}
    return _dtc_scan_send()


def _job_record(spec):
    """Pulse a recording for spec['duration_s'] seconds (non-blocking)."""
    if not bus.logger:
        return {"ok": False, "error": "not connected"}
    name = spec.get("name", "job-capture")
    fmt = spec.get("format", "asc")
    dur = float(spec.get("duration_s", 5))
    bus.logger.start_recording(fmt, os.path.join(LOG_DIR, name))
    threading.Timer(dur, lambda: bus.logger and bus.logger.stop_recording()).start()
    return {"ok": True, "recording_s": dur}


jobs_runner.register_handler("scan", _job_scan)
jobs_runner.register_handler("record", _job_record)
jobs_runner.start()


# ----- request models ------------------------------------------------------
class ConnectReq(BaseModel):
    hw: str
    channel: str
    bitrate: int = 500_000
    fd: bool = False
    simulate: bool = True
    #: Watch only: no acknowledge, nothing sent (Capture studio's default on a car).
    listen_only: bool = False
    #: Loop our own TX back into the receive path, so the logger witnesses what
    #: actually reached the wire (TX-vs-cloud verification).
    echo_tx: bool = False


class RecordReq(BaseModel):
    format: str = "asc"
    name: str | None = None


class PathReq(BaseModel):
    path: str


class PlayReq(BaseModel):
    speed: float = 1.0
    loop: bool = False
    filter_ids: list[int] | None = None
    #: passes to transmit — 1 = once, n = limited count, 0 = endless
    repeat: int | None = None


class ReplayLoadReq(BaseModel):
    path: str
    network: str | None = None
    #: Bitrate the log was captured at, when the operator knows it and the file
    #: does not (.trc records none). Overrides the reader's assumption.
    baud: int | None = None


class ReplaySelectReq(BaseModel):
    network: str | None = None
    filter_ids: list[int] | None = None
    skip_tx: bool | None = None


class TxPlanReq(BaseModel):
    """A playlist: ordered items, each a log file with its own repeat/gap."""
    items: list[dict] = []
    name: str = ""


class TxScenarioReq(BaseModel):
    name: str


class TxPatchDbcReq(BaseModel):
    path: str | None = None            # an uploaded/absolute .dbc path
    use_viewer: bool = False           # reuse the DBC already in the Signal Viewer
    oem_profile_id: int | None = None  # or an OEM Database profile


class TxOverrideReq(BaseModel):
    message: str
    signal: str
    value: float | None = None         # None (or remove) clears the override
    remove: bool = False


class TxSeamReq(BaseModel):
    """Signals whose continuity must survive a loop seam."""
    monotonic: list[list[str]] = []    # [[message, signal], ...]
    counters: list[list[str]] = []
    checksums: list[dict] = []         # [{message, signal, algorithm}]


class DbcModelReq(BaseModel):
    messages: list = []


class TxAddReq(BaseModel):
    id: int
    data: str = ""
    cycle_ms: int = 100
    mode: str = "cyclic"
    is_extended: bool = False
    name: str = ""


class TxUpdateReq(BaseModel):
    uid: int
    patch: dict


class DecodeReq(BaseModel):
    id: int
    data: str
    is_extended: bool = False


def _err(msg: str, code: int = 400):
    return JSONResponse(status_code=code, content={"ok": False, "error": msg})


def _save_upload(file: UploadFile) -> str:
    """Save an upload under data/uploads/, never over a different file.

    Logs arrive in batches now (TX replay takes many at once), and capture tools
    reuse names across sessions — Vehicle Spy's buffer files, PCAN-View's
    "Trace.trc". Overwriting by name would silently swap the log a saved
    playlist points at. The same file again (byte-identical) reuses its copy; a
    different file with a taken name becomes "name (2).ext".
    """
    name = os.path.basename(file.filename or "upload") or "upload"
    data = file.file.read()
    stem, ext = os.path.splitext(name)
    dest, n = os.path.join(UPLOAD_DIR, name), 2
    while os.path.exists(dest):
        try:
            if os.path.getsize(dest) == len(data):
                with open(dest, "rb") as fh:
                    if fh.read() == data:
                        return dest
        except OSError:
            pass
        dest = os.path.join(UPLOAD_DIR, f"{stem} ({n}){ext}")
        n += 1
    with open(dest, "wb") as fh:
        fh.write(data)
    return dest


# ===========================================================================
# Core / hardware
# ===========================================================================
class UsageNameReq(BaseModel):
    name: str


class UsageViewReq(BaseModel):
    view: str


@app.get("/api/usage")
def usage_status():
    """Settings → Usage reporting, the first-start name prompt and the banner greeting."""
    return usage_mod.status(usage, BUILD)


@app.post("/api/usage/name")
def usage_set_name(req: UsageNameReq):
    """The name the person gave: saved at once, sent in the background — never awaited."""
    name = req.name.strip()
    if not name or len(name) > 80:
        return _err("Enter a name of 1 to 80 characters")
    usage.set_name(name)
    return usage_mod.status(usage, BUILD)


@app.post("/api/usage/send")
def usage_send():
    """Settings → Send now. Answers at once; the send runs on its own thread."""
    if usage.enabled and not usage.sending:
        threading.Thread(target=usage.flush, daemon=True, name="usage-send").start()
    return {**usage_mod.status(usage, BUILD), "sending": usage.enabled}


def _upd():
    """The updater, or an error while uCANdo is still starting."""
    return updates if updates is not None else _err("Updates are starting", 503)


@app.get("/api/update")
def update_status():
    """The update state the page shows: the offer, the banner chip, Settings → Updates."""
    u = _upd()
    return u.status() if isinstance(u, UpdateService) else u


@app.post("/api/update/check")
def update_check():
    """Settings → Check now. Answers at once; the check runs on its own thread (60 s at most)."""
    u = _upd()
    if not isinstance(u, UpdateService):
        return u
    u.check_async()
    return {**u.status(), "stage": "checking" if u.stage != "disabled" else "disabled"}


@app.post("/api/update/offered")
def update_offered():
    """The offer was shown — once per run, whichever view the person is on."""
    u = _upd()
    if not isinstance(u, UpdateService):
        return u
    u.mark_offered()
    return u.status()


@app.post("/api/update/later")
def update_later():
    u = _upd()
    if not isinstance(u, UpdateService):
        return u
    u.postpone()
    return u.status()


@app.post("/api/update/install")
def update_install():
    """Download, verify, install beside this version, restart through the launcher. A copy that
    is not a launcher install gets the release page to open instead ("open")."""
    u = _upd()
    return u.install_async() if isinstance(u, UpdateService) else u


@app.post("/api/usage/view")
def usage_view(req: UsageViewReq):
    """A view was opened. The single page swaps views client-side, so the server
    never sees a page load — the page says so here. Only known view ids count."""
    if req.view in usage_mod.VIEWS:
        usage.page(req.view)
    return {"ok": True}


_CODE_DIR = os.path.dirname(os.path.abspath(__file__))


def _code_stamp() -> float:
    """The newest mtime of uCANdo's own Python files."""
    newest = 0.0
    for root, _dirs, files in os.walk(_CODE_DIR):
        for f in files:
            if f.endswith(".py"):
                try:
                    newest = max(newest, os.path.getmtime(os.path.join(root, f)))
                except OSError:
                    pass
    return newest


_CODE_AT_START = _code_stamp()


@app.get("/api/info")
def info():
    # code_stale (source runs only): the Python on disk is newer than what this
    # process runs. The page is static and always fresh, so a stale server shows
    # new buttons whose routes do not exist yet ("Could not remove the logs") —
    # the banner says "Restart to load new code" instead (user skill utility-ui §12).
    stale = BUILD == "dev" and _code_stamp() > _CODE_AT_START + 1.0
    return {"app": __app_name__, "version": __version__, "build": BUILD,
            "data_dir": DATA_DIR, "plugins_loaded": len(loaded_plugins), "code_stale": stale}


@app.get("/api/plugins")
def plugins():
    """Every registered plugin (RE engines, decoders, exporters, OEM packs)."""
    return describe_all()


@app.get("/api/config")
def config_get():
    return config.all()


class ConfigSetReq(BaseModel):
    key: str
    value: object


@app.post("/api/config")
def config_set(req: ConfigSetReq):
    config.set(req.key, req.value)
    return {"ok": True, "config": config.all()}


@app.get("/api/devices")
def devices():
    return {"devices": enumerate_all()}


# ----- hardware preflight & driver assistant -------------------------------
@app.get("/api/drivers/status")
def drivers_status():
    """Per-adapter readiness; attaches live download progress where relevant."""
    backends = preflight.check_all()
    for b in backends:
        if b.get("remedy", {}).get("type") == "installer":
            b["download"] = driver_assistant.status(b["hw"])
    return {"backends": backends}


@app.post("/api/drivers/download")
def drivers_download(hw: str):
    try:
        return {"ok": True, **driver_assistant.start_download(hw)}
    except Exception as exc:
        return _err(str(exc))


@app.get("/api/drivers/download/status")
def drivers_download_status(hw: str):
    return driver_assistant.status(hw)


@app.post("/api/drivers/launch")
def drivers_launch(hw: str):
    """Extract (if a zip) and launch the vendor installer for an elevated install."""
    try:
        return driver_assistant.prepare_and_launch(hw)
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/connect")
def connect(req: ConnectReq):
    usage_mod.count("busConnects")
    usage_mod.count("connects" + "".join(w.capitalize() for w in str(req.hw).split("_")))  # adapter type only
    try:
        conn = bus.connect(req.hw, req.channel, req.bitrate, req.fd, req.simulate,
                           req.echo_tx, req.listen_only)
        log.info("connected: hw=%s channel=%s bitrate=%s sim=%s echo_tx=%s",
                 req.hw, req.channel, req.bitrate, req.simulate, req.echo_tx)
        return {"ok": True, "connection": conn}
    except Exception as exc:
        log.error("connect failed (hw=%s channel=%s): %s", req.hw, req.channel, exc)
        return _err(str(exc))


@app.post("/api/disconnect")
def disconnect():
    log.info("disconnect requested")
    return {"ok": True, **bus.disconnect()}


@app.get("/api/status")
def status():
    return {**bus.status(), "health": bus.health()}


# ===========================================================================
# CAN Logger
# ===========================================================================
@app.post("/api/logger/clear")
def logger_clear():
    if not bus.logger:
        return _err("Not connected")
    bus.logger.clear()
    return {"ok": True}


def _active_log_dir() -> str:
    """Configured log folder, or the default data/logs."""
    d = config.get("log_dir") or LOG_DIR
    os.makedirs(d, exist_ok=True)
    return d


@app.post("/api/logger/record/start")
def record_start(req: RecordReq):
    if not bus.logger:
        return _err("Not connected")
    usage_mod.count("recordings")
    path = os.path.join(_active_log_dir(), req.name or "capture")
    try:
        return {"ok": True, **bus.logger.start_recording(req.format, path)}
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/logger/record/stop")
def record_stop():
    if not bus.logger:
        return _err("Not connected")
    return {"ok": True, **bus.logger.stop_recording()}


@app.get("/api/logger/log-dir")
def get_log_dir():
    return {"dir": _active_log_dir(), "default": LOG_DIR,
            "custom": bool(config.get("log_dir"))}


class LogDirReq(BaseModel):
    dir: str = ""        # absolute folder; "" resets to the default data/logs


@app.post("/api/logger/log-dir")
def set_log_dir(req: LogDirReq):
    d = req.dir.strip()
    if d:
        try:
            os.makedirs(d, exist_ok=True)
            if not os.path.isdir(d):
                return _err("not a folder")
        except Exception as exc:
            return _err(f"cannot use folder: {exc}")
    config.set("log_dir", d)
    return {"ok": True, "dir": _active_log_dir()}


#: Depth of sub-folders scanned under the log/upload dirs. Real captures arrive
#: as a folder per session ("MG Commute 01Aug26/Moving Data/*.csv"), so a flat
#: listdir hides most of them; the cap keeps a deep tree from stalling the UI.
_LOG_SCAN_DEPTH = 4
_LOG_SCAN_MAX = 2000


# TX replay → Source → Remove takes logs off the list WITHOUT deleting them: an
# upload folder can hold the only copy of a capture session (the Dzire set lives
# in data/uploads), so the list hides, and "Show all" brings them back.
_HIDDEN_LOGS_KEY = "tx_hidden_logs"


def _norm(p: str) -> str:
    return os.path.normcase(os.path.abspath(p))


def _hidden_logs() -> set[str]:
    return {_norm(p) for p in (config.get(_HIDDEN_LOGS_KEY) or []) if isinstance(p, str)}


class LogsHideReq(BaseModel):
    paths: list[str]


@app.post("/api/logs/hide")
def logs_hide(req: LogsHideReq):
    hidden = _hidden_logs() | {_norm(p) for p in req.paths}
    config.set(_HIDDEN_LOGS_KEY, sorted(hidden))
    return {"ok": True, "hidden": len(hidden)}


@app.post("/api/logs/unhide")
def logs_unhide():
    config.set(_HIDDEN_LOGS_KEY, [])
    return {"ok": True, "hidden": 0}


@app.get("/api/logs")
def list_logs():
    out = []
    hidden = _hidden_logs()
    n_hidden = 0
    dirs = [UPLOAD_DIR, _active_log_dir()]
    seen = set()
    for base in dirs:
        if base in seen or not os.path.isdir(base):
            continue
        seen.add(base)
        for root, subdirs, files in os.walk(base):
            depth = root[len(base):].count(os.sep)
            if depth >= _LOG_SCAN_DEPTH:
                subdirs[:] = []
            subdirs.sort()
            for name in sorted(files):
                if not name.lower().endswith((".asc", ".blf", ".csv", ".log", ".trc")):
                    continue
                p = os.path.join(root, name)
                if _norm(p) in hidden:
                    n_hidden += 1
                    continue
                rel = os.path.relpath(p, base).replace(os.sep, "/")
                out.append({"name": rel, "path": p, "size": os.path.getsize(p)})
                if len(out) >= _LOG_SCAN_MAX:
                    return {"logs": out, "truncated": True, "hidden": n_hidden}
    return {"logs": out, "hidden": n_hidden}


@app.post("/api/upload")
async def upload(file: UploadFile = File(...)):
    path = _save_upload(file)
    hidden = _hidden_logs()
    if _norm(path) in hidden:          # uploading a removed log again means "I want it back"
        config.set(_HIDDEN_LOGS_KEY, sorted(hidden - {_norm(path)}))
    return {"ok": True, "path": path}


# ===========================================================================
# TX Replay
# ===========================================================================
def _replay_warnings(meta: dict) -> list[str]:
    """Pre-flight notes shown under the file picker — bench-safety, not errors."""
    # Plan-level notes first (mixed bitrates, overlapping files, dead filters),
    # then the live-bus checks that only the server can make.
    out: list[str] = list(replayer.warnings())
    carrying = [n for n in meta.get("networks", []) if n["frames"]]
    if len(carrying) > 1:
        others = ", ".join(f"{n['name']} ({n['frames']:,} frames)"
                           for n in carrying if n["name"] != meta.get("network"))
        out.append(f"log holds {len(carrying)} networks — transmitting "
                   f"{meta.get('network')} only, not {others}")
    # Bitrate, with its provenance. A format that records no bitrate (.trc, at
    # every version) gets an assumed one so bus load can be estimated at all —
    # but an assumption must never be reported in the words used for a fact,
    # because the operator's next action depends on which it is.
    baud = meta.get("baud")
    src = meta.get("baud_source") or ("log" if baud else "none")
    floor = meta.get("min_baud")
    conn = bus.conn or {}
    connected = int(conn["bitrate"]) if conn.get("bitrate") else None
    if baud and connected and connected != int(baud):
        if src == "assumed":
            out.append(f"assuming {baud:,} bit/s (this log format records no bitrate) but "
                       f"the bus is connected at {connected:,} — declare the capture "
                       f"bitrate, or reconnect")
        else:
            out.append(f"log was captured at {baud:,} bit/s but the bus is connected at "
                       f"{connected:,} — reconnect before transmitting")
    elif baud and src == "assumed" and not connected:
        # Connected at the very bitrate assumed, there is nothing to act on — the meta line
        # still says "assumed". Before connecting, it is what to connect at.
        out.append(f"{baud:,} bit/s assumed — this log format records no bitrate; declare "
                   f"it if this vehicle's bus runs at something else")
    if not baud:
        out.append("log does not record its bitrate — set it yourself on connect")
    # The one bitrate statement that needs nobody's word for it: these frames
    # exist and they took this long, so a slower bus could not have carried them.
    if floor and connected and connected < floor:
        out.append(f"the bus is connected at {connected:,} bit/s but this capture carries "
                   f"{floor:,} bit/s of traffic — it cannot go out in real time that slowly")
    if meta.get("load_pct") and meta["load_pct"] > 70:
        out.append(f"~{meta['load_pct']}% estimated bus load at 1× "
                   f"(excludes bit stuffing) — a busy bus may drop frames")
    if meta.get("tx_frames_skipped"):
        out.append(f"skipping {meta['tx_frames_skipped']:,} frames the capture tool "
                   f"transmitted itself (not vehicle traffic)")
    return out


@app.post("/api/replay/load")
def replay_load(req: ReplayLoadReq):
    try:
        meta = replayer.load(req.path, req.network, req.baud)
        return {"ok": True, "meta": meta, "warnings": _replay_warnings(meta)}
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/replay/select")
def replay_select(req: ReplaySelectReq):
    """Re-target playback (network / ID filter) without re-parsing the log."""
    try:
        meta = replayer.select(req.network, req.filter_ids, req.skip_tx)
        return {"ok": True, "meta": meta, "warnings": _replay_warnings(meta)}
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/tx/plan")
def tx_plan(req: TxPlanReq):
    """Install a playlist: several logs, in order, each with its own repeat/gap."""
    try:
        meta = replayer.set_plan(req.items, req.name)
        return {"ok": True, "meta": meta, "warnings": _replay_warnings(meta)}
    except Exception as exc:
        return _err(str(exc))


@app.get("/api/tx/scenarios")
def tx_scenarios():
    return {"scenarios": txproject.list_saved(storage), "current": replayer.meta().get("name", "")}


@app.post("/api/tx/save")
def tx_save(req: TxScenarioReq):
    """Persist the current playlist under a name (reproducible bench test)."""
    plan = replayer.plan()
    if plan is None:
        return _err("Build a playlist before saving it")
    if not req.name.strip():
        return _err("Give the scenario a name")
    txproject.save(storage, req.name.strip(), [s.item for s in plan.segments])
    return {"ok": True, "scenarios": txproject.list_saved(storage)}


@app.post("/api/tx/load")
def tx_load(req: TxScenarioReq):
    try:
        items = txproject.load_saved(storage, req.name)
        meta = replayer.set_plan(items, req.name)
        # The items as saved, so editing a loaded scenario keeps its gaps, trims, names and bitrate.
        return {"ok": True, "meta": meta, "warnings": _replay_warnings(meta), "items": [i.to_dict() for i in items]}
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/tx/delete")
def tx_delete(req: TxScenarioReq):
    txproject.delete_saved(storage, req.name)
    return {"ok": True, "scenarios": txproject.list_saved(storage)}


# ----- TX signal patching (overrides + loop-seam continuity) ---------------
#: One patcher lives alongside the replayer; it is installed on the engine as
#: soon as a DBC is loaded and stays installed across plays.
tx_patcher: txpatch.FramePatcher | None = None

#: Playlist items sampled by /api/tx/patch/analyze. Spread across the playlist so
#: a long drive is judged end-to-end, while bounding the scan cost.
_ANALYZE_SEGMENTS = 6


def _patch_state(extra: dict | None = None) -> dict:
    base = {"ok": True, "loaded": tx_patcher is not None}
    if tx_patcher is not None:
        base.update(tx_patcher.config())
    return {**base, **(extra or {})}


@app.post("/api/tx/patch/dbc")
def tx_patch_dbc(req: TxPatchDbcReq):
    """Load the DBC used to name and locate signals for patching."""
    global tx_patcher
    import cantools                       # noqa: E402  (local to this feature)
    try:
        if req.use_viewer:
            db = viewer.db()
            if db is None:
                return _err("the Signal Viewer has no DBC loaded")
            name = viewer.info().get("dbc") or "Signal Viewer DBC"
        elif req.oem_profile_id is not None:
            prof = oem.get_profile(req.oem_profile_id)
            if not prof or not prof.get("dbc"):
                return _err("that OEM profile has no DBC")
            db = cantools.database.load_string(prof["dbc"], database_format="dbc")
            name = prof.get("name") or f"profile {req.oem_profile_id}"
        elif req.path:
            db = cantools.database.load_file(req.path)
            name = os.path.basename(req.path)
        else:
            return _err("give a path, an OEM profile, or use the Signal Viewer's DBC")
        tx_patcher = txpatch.FramePatcher(db, name)
        replayer.set_patcher(tx_patcher)
        return _patch_state({"messages": tx_patcher.messages()})
    except Exception as exc:
        return _err(str(exc))


@app.get("/api/tx/patch")
def tx_patch_get():
    if tx_patcher is None:
        return {"ok": True, "loaded": False, "rules": [], "checksums": [], "messages": []}
    return _patch_state({"messages": tx_patcher.messages()})


@app.post("/api/tx/patch/override")
def tx_patch_override(req: TxOverrideReq):
    """Force a signal to a value — applies to the very next frame transmitted."""
    if tx_patcher is None:
        return _err("load a DBC for patching first")
    try:
        if req.remove or req.value is None:
            tx_patcher.clear(req.message, req.signal)
        else:
            tx_patcher.set_override(req.message, req.signal, req.value)
        return _patch_state()
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/tx/patch/seam")
def tx_patch_seam(req: TxSeamReq):
    if tx_patcher is None:
        return _err("load a DBC for patching first")
    try:
        tx_patcher.set_monotonic([(m, s) for m, s in req.monotonic])
        tx_patcher.set_counters([(m, s) for m, s in req.counters])
        for c in req.checksums:
            tx_patcher.set_checksum(c["message"], c["signal"], c.get("algorithm", "none"))
        return _patch_state()
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/tx/patch/clear")
def tx_patch_clear():
    if tx_patcher is not None:
        tx_patcher.clear_all()
    return _patch_state()


@app.post("/api/tx/patch/analyze")
def tx_patch_analyze():
    """Scan the loaded playlist for signals that behave monotonically / as counters."""
    if tx_patcher is None or tx_patcher.db is None:
        return _err("load a DBC for patching first")
    plan = replayer.plan()
    if plan is None or not plan.segments:
        return _err("load a log or playlist first")
    # Sample evenly across the playlist, not just the first file: the MG Windsor
    # drive's odometer never moves in its opening 41 s chunk, so scanning item 1
    # alone would report no odometer to keep continuous.
    segs = plan.segments
    step = max(1, len(segs) // _ANALYZE_SEGMENTS)
    sampled = segs[::step][:_ANALYZE_SEGMENTS]
    found = txpatch.analyze_many([(s.store, s.sel) for s in sampled], tx_patcher.db)
    return {"ok": True,
            "scanned": ", ".join(os.path.basename(s.item.path) for s in sampled),
            "scanned_count": len(sampled), "of_items": len(segs), **found}


# ----- TX verification: what we sent vs what the cloud received ------------
tx_recorder = txverify.TxRecorder()
replayer.set_tx_tap(tx_recorder.consume)
#: Signature JSON / DBC used to show what a payload *should* mean on the cloud UI.
_tx_view_json: dict | None = None
_tx_view_db = None
_tx_view_name = ""
_tx_report: dict | None = None


class TxViewReq(BaseModel):
    frame_id: int | None = None
    limit: int = 60


@app.get("/api/tx/live")
def tx_live(frame_id: int | None = None, limit: int = 60):
    """What is on the wire right now: latest payload per ID + a recent window.

    ``def_ids`` is which of those IDs the loaded definition can actually decode.
    A partially reverse-engineered DBC covers a fraction of a real bus (the MG
    pack describes 54 of the 116 IDs this capture transmits), so without this the
    UI cannot tell "no signals" from "this ID isn't in your file".
    """
    return {"ok": True, **tx_recorder.status(),
            "definition": _tx_view_name,
            "def_ids": _wire_ids(_tx_view_json, _tx_view_db),
            "ids": tx_recorder.ids(),
            "recent": tx_recorder.recent(limit, frame_id)}


@app.get("/api/tx/live/decode")
def tx_live_decode(frame_id: int, data: str | None = None):
    """Decode a transmitted payload against the loaded definition.

    Same output shape from either source, so the UI renders the byte view, the
    signal table and the bit grid identically for a DBC or a Signature JSON.
    """
    if data is None:
        row = next((r for r in tx_recorder.ids() if r["id"] == frame_id), None)
        if row is None:
            return _err("that ID has not been transmitted yet")
        data = row["data"]
    if _tx_view_json is None and _tx_view_db is None:
        return _err("load a Signature JSON or DBC to decode against")
    return _wire_decode(frame_id, data, _tx_view_name, _tx_view_json, _tx_view_db)


def _wire_ids(js, db) -> list[int]:
    """The IDs a definition (Signature JSON or DBC) describes."""
    return sorted(js) if js is not None else sorted(m.frame_id for m in db.messages) if db is not None else []


def _wire_decode(frame_id: int, data: str, name: str | None, js=None, db=None) -> dict:
    """One frame in full: bytes, signals and their bits. TX replay and the Signal viewer."""
    known = _wire_ids(js, db)
    if frame_id not in known:
        # cantools raises a bare KeyError(<decimal id>) here, which reads as
        # nonsense in a UI. A partially reverse-engineered DBC covering only some
        # of a real bus is the normal case, not an error.
        return _err(f"0x{frame_id:X} is not described in {name} "
                    f"({len(known)} messages) — the raw bytes are still shown")
    try:
        if js is not None:
            return {"ok": True, "source": "json", **jsondecode.decode_frame(js, frame_id, data)}
        return {"ok": True, "source": "dbc", **framedecode.decode_frame(db, frame_id, data)}
    except Exception as exc:
        return _err(str(exc))


_TILE_KEYS = ("name", "raw", "physical", "choice", "unit", "min", "max", "out_of_range")


def _wire_signals(rows: list[dict], name: str | None, js=None, db=None, patched: dict | None = None) -> dict:
    """Every row the definition describes, decoded at once: the Tiles of TX replay and of
    the Signal viewer. Values only (a bit layout costs a packer call per bit)."""
    if js is None and db is None:
        return {"ok": True, "definition": None, "transmitted": len(rows), "messages": []}
    known, out = set(_wire_ids(js, db)), []
    for row in rows:
        if row["id"] not in known:
            continue
        base = {"id": row["id"], "id_hex": row["id_hex"], "count": row["count"],
                "age_s": row["age_s"], "period_ms": row["period_ms"]}
        try:
            dec = (jsondecode.decode_frame(js, row["id"], row["data"]) if js is not None
                   else framedecode.decode_frame(db, row["id"], row["data"], cells=False))
        except Exception as exc:              # one bad frame must not blank every tile
            out.append({**base, "name": None, "error": str(exc), "signals": []})
            continue
        if dec.get("error"):
            out.append({**base, "name": dec.get("name"), "error": dec["error"], "signals": []})
            continue
        out.append({**base, "name": dec.get("name"), "signals": [
            {**{k: s.get(k) for k in _TILE_KEYS}, "patch": (patched or {}).get((dec.get("name"), s["name"]))}
            for s in dec.get("signals", [])]})
    return {"ok": True, "definition": name, "transmitted": len(rows), "messages": out}


@app.get("/api/tx/live/signals")
def tx_live_signals():
    """Every transmitted ID the loaded definition describes, decoded at once — TX replay's
    Tiles view: the same picture the device's cloud panel shows, from the bytes that left.

    Values only (no bit layout — it costs a packer call per bit and tiles don't draw it).
    Each message carries ``age_s`` / ``period_ms`` so the page can grey a signal whose frame
    stopped going out, and each signal names the Patch rule rewriting it (``patch``: "set" is
    a forced value, "counter"/"monotonic" keep a loop continuous) — what left the machine is
    then not what the log said, and the tile must say so.
    """
    patched: dict[tuple[str, str], str] = {}
    if tx_patcher is not None:
        for r in tx_patcher.config()["rules"]:
            patched[(r["message"], r["signal"])] = r["kind"]
    return _wire_signals(tx_recorder.ids(), _tx_view_name, _tx_view_json, _tx_view_db, patched)


@app.post("/api/tx/live/definition")
async def tx_live_definition(file: UploadFile = File(...)):
    """Upload the definition used for 'what should the cloud show' (JSON or DBC)."""
    global _tx_view_json, _tx_view_db, _tx_view_name
    import cantools
    path = _save_upload(file)
    try:
        text = open(path, "r", encoding="utf-8", errors="replace").read()
        if (file.filename or "").lower().endswith(".json") or text.lstrip()[:1] in "[{":
            _tx_view_json = jsondecode.load_signature(text)
            _tx_view_db = None
            _tx_view_name = f"{file.filename} (Signature JSON)"
            msgs = jsondecode.signature_messages(_tx_view_json)
        else:
            _tx_view_db = cantools.database.load_string(text, database_format="dbc")
            _tx_view_json = None
            _tx_view_name = f"{file.filename} (DBC)"
            msgs = [{"id": m.frame_id, "id_hex": f"{m.frame_id:X}", "name": m.name,
                     "length": m.length, "signals": [s.name for s in m.signals]}
                    for m in _tx_view_db.messages]
        return {"ok": True, "definition": _tx_view_name, "messages": msgs}
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/tx/record/start")
def tx_record_start():
    """Record every transmitted frame, so a byte diff has something to run on."""
    return {"ok": True, **tx_recorder.start_recording()}


@app.post("/api/tx/record/stop")
def tx_record_stop():
    return {"ok": True, **tx_recorder.stop_recording()}


@app.post("/api/tx/record/reset")
def tx_record_reset():
    tx_recorder.reset()
    return {"ok": True, **tx_recorder.status()}


def _tx_filters() -> dict:
    """What the TX side deliberately did NOT send — stated, never implied."""
    meta = replayer.meta()
    nets = [n for n in meta.get("networks", []) if n["frames"]]
    return {
        "network": meta.get("network"),
        "networks_not_sent": [{"name": n["name"], "frames": n["frames"]}
                              for n in nets if n["name"] != meta.get("network")],
        "tool_tx_frames_skipped": meta.get("tx_frames_skipped", 0),
        "id_filter": meta.get("filter_ids"),
    }


@app.post("/api/tx/verify")
async def tx_verify(file: UploadFile = File(...)):
    """Compare a cloud-side raw-frame export against what we transmitted."""
    global _tx_report
    path = _save_upload(file)
    try:
        text = open(path, "r", encoding="utf-8", errors="replace").read()
        parsed = txverify.parse_cloud_log(text)
        patched = [f"{r['message']}.{r['signal']}"
                   for r in (tx_patcher.config()["rules"] if tx_patcher else [])]
        report = txverify.compare(tx_recorder.store(), parsed["frames"],
                                  patched=patched, filtered=_tx_filters())
        report["cloud_file"] = file.filename
        report["cloud_dialect"] = parsed["dialect"]
        _tx_report = report
        return {"ok": True, **report}
    except Exception as exc:
        return _err(str(exc))


@app.get("/api/tx/verify/report")
def tx_verify_report():
    return {"ok": True, "report": _tx_report}


def _cannot_send(replaying: bool = False) -> str:
    """Why nothing may go out on this bus now, or "". Said before a transmitter starts: a thread that
    meets the refusal frame by frame only looks like a bus that is down, and waits for it for ever."""
    if bus.conn and bus.conn.get("listen_only"):
        return "This bus is open to listen only. Connect it again from the top of the page to send"
    if replaying and 1 in studio.recs:
        # A car's own frames sent back into that car would be its brakes and doors said twice.
        return "Capture studio is recording this bus. Stop the recording, then replay on the bench"
    return ""


@app.post("/api/replay/play")
def replay_play(req: PlayReq):
    if not bus.connected:
        return _err("Connect a bus before replaying")
    if why := _cannot_send(replaying=True):
        return _err(why)
    usage_mod.count("replaysStarted")
    try:
        replayer.play(bus.send, req.speed, req.loop, req.filter_ids, req.repeat)
        return {"ok": True}
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/replay/pause")
def replay_pause():
    replayer.pause(); return {"ok": True}


@app.post("/api/replay/resume")
def replay_resume():
    if why := _cannot_send(replaying=True):
        return _err(why)
    replayer.resume(); return {"ok": True}


@app.post("/api/replay/stop")
def replay_stop():
    replayer.stop(); return {"ok": True}


@app.post("/api/replay/unload")
def replay_unload():
    """TX replay → Source → Clear: forget the log / playlist, so Play has nothing to send."""
    replayer.unload()
    return {"ok": True, "status": replayer.status()}


@app.post("/api/replay/speed")
def replay_speed(req: PlayReq):
    """Change speed mid-playback; the engine re-anchors its deadline clock."""
    replayer.set_speed(req.speed); return {"ok": True}


@app.post("/api/replay/step")
def replay_step():
    if not bus.connected:
        return _err("Connect a bus first")
    if why := _cannot_send(replaying=True):
        return _err(why)
    try:
        return {"ok": True, **replayer.step(bus.send)}
    except Exception as exc:
        return _err(str(exc))


@app.get("/api/replay/status")
def replay_status():
    return replayer.status()


# ===========================================================================
# Reverse Engineering
# ===========================================================================
class ReAnalyzeReq(BaseModel):
    path: str
    engine: str = "read"


@app.get("/api/re/engines")
def re_engines():
    return {"engines": RE_ENGINES.describe()}


@app.post("/api/re/analyze")
def re_analyze(req: ReAnalyzeReq):
    try:
        return {"ok": True, "result": analyze_log(req.path, engine=req.engine)}
    except Exception as exc:
        return _err(str(exc))


# ----- state-change sniffer (guided RE) ------------------------------------
@app.post("/api/re/sniff/arm")
def sniff_arm():
    if not bus.connected:
        return _err("Connect a bus first")
    return {"ok": True, **sniffer.arm()}


@app.post("/api/re/sniff/mark")
def sniff_mark():
    return {"ok": True, **sniffer.mark()}


@app.post("/api/re/sniff/stop")
def sniff_stop():
    return {"ok": True, **sniffer.stop()}


@app.get("/api/re/sniff/status")
def sniff_status():
    return sniffer.status()


@app.get("/api/re/sniff/result")
def sniff_result():
    return {"ok": True, "result": sniffer.result()}


# ----- compare two logs ----------------------------------------------------
class CompareReq(BaseModel):
    path_a: str        # baseline
    path_b: str        # after


@app.post("/api/re/compare")
def re_compare(req: CompareReq):
    try:
        return {"ok": True, "result": compare_logs(req.path_a, req.path_b)}
    except Exception as exc:
        return _err(str(exc))


# ----- LibreCAN correlation: label unknown signals vs OBD ground truth -----
class CorrelateReq(BaseModel):
    path: str
    r_threshold: float = 0.9


@app.post("/api/re/correlate")
def re_correlate(req: CorrelateReq):
    try:
        return {"ok": True, "result": correlate_log(req.path, r_threshold=req.r_threshold)}
    except Exception as exc:
        return _err(str(exc))


# ----- promote an analysed ID straight into the DBC Builder ----------------
class PromoteReq(BaseModel):
    id_result: dict            # one entry from an analyze/compare/sniff result
    min_confidence: float = 0.0


@app.post("/api/re/promote")
def re_promote(req: PromoteReq):
    """Seed the DBC Builder from an RE result, keeping candidates above a
    confidence floor (candidates without a confidence are always kept)."""
    try:
        re_id = dict(req.id_result)
        re_id["candidates"] = [
            c for c in re_id.get("candidates", [])
            if c.get("confidence", 1.0) >= req.min_confidence
        ]
        dbc.seed_from_re(re_id)
        return {"ok": True, **dbc.to_json()}
    except Exception as exc:
        return _err(str(exc))


# ===========================================================================
# OEM CAN Database (Pillar A)
# ===========================================================================
class OemProfileReq(BaseModel):
    oem: str
    name: str
    model: str = ""
    dbc: str = ""
    status: str = "draft"


class OemUpdateReq(BaseModel):
    id: int
    patch: dict


class OemFromBuilderReq(BaseModel):
    oem: str
    name: str
    model: str = ""


@app.get("/api/oem/profiles")
def oem_profiles(oem_filter: str | None = None):
    return {"targets": TARGET_OEMS, "profiles": oem.list_profiles(oem_filter)}


@app.get("/api/oem/profile/{pid}")
def oem_profile_get(pid: int):
    p = oem.get_profile(pid)
    return p or _err("No such profile", 404)


@app.get("/api/oem/profile/{pid}/signals")
def oem_profile_signals(pid: int):
    """Every message + signal a profile decodes (the Profiles click-through)."""
    detail = oem.profile_signals(pid)
    return {"ok": True, **detail} if detail else _err("No such profile", 404)


@app.post("/api/oem/profile")
def oem_profile_create(req: OemProfileReq):
    try:
        pid = oem.add_profile(req.oem, req.name, model=req.model, dbc=req.dbc, status=req.status)
        return {"ok": True, "id": pid, "profile": oem.get_profile(pid)}
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/oem/profile/update")
def oem_profile_update(req: OemUpdateReq):
    return {"ok": True, "profile": oem.update_profile(req.id, req.patch)}


@app.post("/api/oem/profile/delete")
def oem_profile_delete(pid: int):
    oem.delete_profile(pid)
    return {"ok": True}


@app.post("/api/oem/prune")
def oem_prune():
    """Clean the Profiles list: delete rows with no decodable content."""
    return {"ok": True, "removed": oem.prune_blank()}


@app.post("/api/oem/import")
async def oem_import(file: UploadFile = File(...), oem_name: str = "Unknown",
                     name: str | None = None):
    try:
        text = (await file.read()).decode("utf-8", "replace")
        pid = oem.import_dbc(oem_name, name or file.filename, text)
        return {"ok": True, "id": pid, "profile": oem.get_profile(pid)}
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/oem/from-builder")
def oem_from_builder(req: OemFromBuilderReq):
    """Save the current DBC Builder model as an OEM profile (the RE flywheel)."""
    try:
        pid = oem.save_from_dbc_model(dbc, req.oem, req.name, model=req.model)
        return {"ok": True, "id": pid, "profile": oem.get_profile(pid)}
    except Exception as exc:
        return _err(str(exc))


@app.get("/api/oem/identify")
def oem_identify():
    """Auto-identify the currently-connected vehicle from live traffic."""
    usage_mod.count("vehicleIdentifies")
    if not bus.logger:
        return _err("Connect a bus first")
    snap = bus.logger.snapshot()
    cap_sig = fingerprint_from_id_stats(snap.get("ids", []))
    return {"ok": True, "observed_ids": len(cap_sig["id_set"]),
            "matches": oem.identify_from_signature(cap_sig)}


class OemIdentifyLogReq(BaseModel):
    path: str


@app.post("/api/oem/identify-log")
def oem_identify_log(req: OemIdentifyLogReq):
    from .reverse import load_log_frames
    try:
        return {"ok": True, "matches": oem.identify(load_log_frames(req.path))}
    except Exception as exc:
        return _err(str(exc))


def _apply_profile(pid: int) -> dict:
    p = oem.get_profile(pid)
    if not p:
        return _err("No such profile", 404)
    if not p.get("dbc"):
        return _err("Profile has no DBC yet (contribute via RE)")
    viewer.load_dbc_string(p["dbc"], f"{p['oem']} · {p['name']}")
    return {"ok": True, "applied": {"id": pid, "name": p["name"], "oem": p["oem"]}, **viewer.info()}


@app.post("/api/oem/apply")
def oem_apply(pid: int):
    """Load a profile's DBC into the Signal Viewer — decode a known vehicle, no RE."""
    usage_mod.count("profilesApplied")
    try:
        return _apply_profile(pid)
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/oem/identify-vin")
def oem_identify_vin(vin: str):
    """Identify a vehicle from its VIN — exact, and works with the bus down.

    Fingerprint identification needs the vehicle connected and broadcasting,
    and scores an overlap that can be ambiguous between close variants. A VIN
    is definitive, is readable over OBD-II Mode 09 PID 02 / UDS DID F190, and
    is printed on the door pillar.
    """
    v = vin_normalise(vin)
    if not vin_is_valid(v):
        return _err("Not a valid 17-character VIN (ISO 3779 excludes I, O, Q)")
    matches = oem.identify_from_vin(v, OEM_PACKS_DIR)
    return {"ok": True, "vin": v, "parts": vin_split(v),
            "matches": matches, "count": len(matches)}


@app.post("/api/oem/auto-apply")
def oem_auto_apply(min_score: float = 0.5):
    """Identify the live vehicle and, if a confident decodable match exists,
    apply its profile to the Signal Viewer in one step (zero-DBC decode)."""
    usage_mod.count("vehicleIdentifies")
    if not bus.logger:
        return _err("Connect a bus first")
    cap_sig = fingerprint_from_id_stats(bus.logger.snapshot().get("ids", []))
    matches = oem.identify_from_signature(cap_sig)
    for m in matches:
        if m["score"] >= min_score:
            prof = oem.get_profile(m["profile_id"])
            if prof and prof.get("dbc"):
                try:
                    return {**_apply_profile(m["profile_id"]), "match": m}
                except Exception as exc:
                    return _err(str(exc))
    return {"ok": False, "reason": "no confident decodable match", "matches": matches}


# ===========================================================================
# Auto-RE / identification (confidence-tiered A/B/C)
# ===========================================================================
class AutoReAnalyzeReq(BaseModel):
    path: str
    known_values: dict = {}      # {label: value}, e.g. {"Odometer": 19335}


class SignalRef(BaseModel):
    frame_id: int
    start_bit: int
    length: int
    byte_order: str = "big_endian"
    ext: bool = False
    label: str | None = None


@app.get("/api/autore/protocols")
def autore_protocols():
    return {"protocols": list_protocols()}


@app.post("/api/autore/analyze-log")
def autore_analyze_log(req: AutoReAnalyzeReq):
    """Mode 1: run a recorded log through the RE session, return the A/B/C report."""
    global auto_session
    try:
        auto_session = RESession(req.path)
        # numeric known-values only
        knowns = {k: float(v) for k, v in (req.known_values or {}).items()
                  if str(v).strip() not in ("", "None")}
        populate_from_log(auto_session, req.path, known_values=knowns, oem_db=oem)
        return {"ok": True, "report": auto_session.report()}
    except Exception as exc:
        return _err(str(exc))


@app.get("/api/autore/report")
def autore_report():
    return auto_session.report()


@app.post("/api/autore/confirm")
def autore_confirm(req: SignalRef):
    auto_session.confirm(req.frame_id, req.start_bit, req.length,
                         byte_order=req.byte_order, ext=req.ext, label=req.label)
    return {"ok": True, "report": auto_session.report()}


@app.post("/api/autore/reject")
def autore_reject(req: SignalRef):
    auto_session.reject(req.frame_id, req.start_bit, req.length,
                        byte_order=req.byte_order, ext=req.ext)
    return {"ok": True, "report": auto_session.report()}


class AutoReSaveReq(BaseModel):
    oem: str
    name: str
    tiers: list[str] = ["A"]


@app.post("/api/autore/save-profile")
def autore_save_profile(req: AutoReSaveReq):
    """Export the chosen tiers of the current session as an OEM profile."""
    try:
        model = auto_session.to_dbc_model(tuple(req.tiers))
        pid = oem.save_from_dbc_model(model, req.oem, req.name)
        return {"ok": True, "id": pid, "profile": oem.get_profile(pid)}
    except Exception as exc:
        return _err(str(exc))


# ===========================================================================
# DBC Builder
# ===========================================================================
@app.get("/api/dbc")
def dbc_get():
    return dbc.to_json()


@app.post("/api/dbc/set")
def dbc_set(req: DbcModelReq):
    dbc.load_json({"messages": req.messages})
    return {"ok": True, **dbc.to_json()}


@app.post("/api/dbc/seed")
def dbc_seed(re_id: dict):
    dbc.seed_from_re(re_id)
    return {"ok": True, **dbc.to_json()}


@app.get("/api/dbc/export")
def dbc_export():
    try:
        return PlainTextResponse(dbc.to_dbc_string(), media_type="text/plain")
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/dbc/import")
async def dbc_import(file: UploadFile = File(...)):
    try:
        dbc.import_dbc_string((await file.read()).decode("utf-8", "replace"))
        return {"ok": True, **dbc.to_json()}
    except Exception as exc:
        return _err(str(exc))


# ===========================================================================
# Signal Viewer
# ===========================================================================
@app.post("/api/signals/use-builder")
def signals_use_builder():
    try:
        viewer.load_dbc_string(dbc.to_dbc_string(), "DBC Builder model")
        return {"ok": True, **viewer.info()}
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/signals/import")
async def signals_import(file: UploadFile = File(...)):
    try:
        viewer.load_dbc_string((await file.read()).decode("utf-8", "replace"), file.filename)
        return {"ok": True, **viewer.info()}
    except Exception as exc:
        return _err(str(exc))


@app.get("/api/signals")
def signals_info():
    return viewer.info()


@app.get("/api/signals/series")
def signals_series(keys: str | None = None):
    key_list = keys.split(",") if keys else None
    # Straight to JSON: FastAPI's own conversion walks every point in Python, and with 80
    # signals open that held the interpreter long enough to make a running replay late.
    return JSONResponse(viewer.series(key_list))


def _sig_rows(t: float | None) -> list[dict]:
    """Each ID's latest frame: on the bus now, or at playhead ``t`` of the open log."""
    if t is not None:
        return viewer.log_rows(t)
    log = bus.logger
    return log.live_rows() if log else []


def _sig_dbc() -> str | None:
    name = viewer.info().get("dbc")
    return os.path.basename(str(name)) if name else None


@app.get("/api/signals/live")
def signals_live(t: float | None = None):
    """What the Signal viewer's Bytes view lists - the shape of ``/api/tx/live``."""
    rows = _sig_rows(t)
    return {"ok": True, "connected": bus.connected, "definition": _sig_dbc(),
            "def_ids": _wire_ids(None, viewer.db()), "frames": sum(r["count"] for r in rows),
            "unique_ids": len(rows), "ids": rows}


@app.get("/api/signals/live/signals")
def signals_live_signals(t: float | None = None):
    """Every signal of the loaded DBC that is on the bus (or at the playhead), for the tiles."""
    return _wire_signals(_sig_rows(t), _sig_dbc(), db=viewer.db())


@app.get("/api/signals/live/decode")
def signals_live_decode(frame_id: int, t: float | None = None):
    row = next((r for r in _sig_rows(t) if r["id"] == frame_id), None)
    if row is None:
        return _err("that ID has not been received yet")
    if viewer.db() is None:
        return _err("load a DBC to decode against")
    return _wire_decode(frame_id, row["data"], _sig_dbc(), db=viewer.db())


@app.post("/api/signals/log/close")
def signals_log_close():
    """Back to live: let go of the log held for playback."""
    viewer.close_log()
    return {"ok": True}


@app.post("/api/signals/clear")
def signals_clear():
    viewer.clear(); return {"ok": True}


class DefsReq(BaseModel):
    defs: list = []


@app.get("/api/signals/derived")
def signals_derived():
    """Computed-signal definitions + current alarm states."""
    return viewer.derived()


class SigExportReq(BaseModel):
    """The signal table exactly as rendered — see ``sigExportPayload`` in app.js."""
    source: str = ""
    interval_ms: float = 0.0
    truncated: int = 0
    columns: list = []          # [{key, unit, decimals}]
    summary: list = []          # per-signal statistics (the validation verdict)
    rows: list = []             # [{t, cells: [null | {v, s: fresh|stale, ch}]}]


@app.post("/api/signals/export-xlsx")
def signals_export_xlsx(req: SigExportReq):
    """Write the signal table to .xlsx, keeping the cell states as fills.

    CSV can carry the numbers but not *which* of them were held over from an
    earlier frame or changed on that row — the part that makes the table worth
    reading. Excel can, so this exists alongside the client-side CSV path.
    """
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
    except ImportError:
        return _err("openpyxl is not installed — run 'pip install openpyxl', or use Export CSV")

    fill_changed = PatternFill("solid", fgColor="D6E9FF")
    fill_bad = PatternFill("solid", fgColor="FBD5D5")
    fill_warn = PatternFill("solid", fgColor="FDF0CE")
    grey = Font(color="909090", italic=True)
    bold = Font(bold=True)

    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    # "Range" (max-min, 0 when the signal never moved) sits beside "Unique"
    # (how many different values it took, 1 when it never moved) — they answer
    # different questions and one alone reads ambiguously.
    ws.append(["Signal", "State", "Min", "Max", "Range", "Unique", "Unit",
               "Period (ms)", "Samples", "DBC Min", "DBC Max", "Notes"])
    for c in ws[1]:
        c.font = bold
    for s in req.summary:
        ws.append([s.get("key"), s.get("state"), s.get("min"), s.get("max"),
                   s.get("range"), s.get("distinct"), s.get("unit"), s.get("period_ms"),
                   s.get("samples"), s.get("dbc_min"), s.get("dbc_max"), s.get("notes")])
        row = ws[ws.max_row]
        notes = (s.get("notes") or "")
        if "outside DBC" in notes:
            for c in row:
                c.fill = fill_bad
        elif notes:
            for c in row:
                c.fill = fill_warn
    ws.freeze_panes = "A2"

    dat = wb.create_sheet("Data")
    dat.append(["t (s)"] + [f"{c.get('key')} ({c['unit']})" if c.get("unit") else c.get("key")
                            for c in req.columns])
    for c in dat[1]:
        c.font = bold
        c.alignment = Alignment(horizontal="right")
    for r in req.rows:
        dat.append([r.get("t")] + [None if c is None else c.get("v") for c in r.get("cells", [])])
        row = dat[dat.max_row]
        for i, cell_spec in enumerate(r.get("cells", []), start=1):
            if cell_spec is None or i >= len(row):
                continue
            cell = row[i]
            if cell_spec.get("ch"):
                cell.fill = fill_changed
                cell.font = bold
            elif cell_spec.get("s") == "stale":
                cell.font = grey
    dat.freeze_panes = "B2"
    for i in range(1, len(req.columns) + 2):
        dat.column_dimensions[get_column_letter(i)].width = 14

    info = wb.create_sheet("About")
    info.append(["Source", req.source])
    info.append(["Row interval (ms)", req.interval_ms])
    info.append(["Rows", len(req.rows)])
    info.append(["Signals", len(req.columns)])
    if req.truncated:
        info.append(["Truncated", f"{req.truncated} further row(s) not exported"])
    info.append([])
    info.append(["Legend", "blank = signal not seen yet at that time"])
    info.append(["", "grey italic = value held over; the message stopped arriving"])
    info.append(["", "blue = value changed on this row"])

    buf = io.BytesIO()
    wb.save(buf)
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="signals.xlsx"'},
    )


@app.post("/api/signals/computed")
def signals_computed(req: DefsReq):
    """Set math-channel definitions, e.g. {name, expr: \"sig('M.A')*2\"}."""
    return {"ok": True, **viewer.set_computed(req.defs)}


@app.post("/api/signals/computed/ev-charge")
def signals_computed_ev_charge(pack_kwh: float | None = None, replace: bool = False):
    """Install EV charge math channels derived from the loaded DBC's pack V/I.

    Charge state falls out of pack voltage x current, so this needs no
    per-vehicle RE and works on any EV whose V/I signals are named
    conventionally (see ``derived.EV_SIGNAL_HINTS``). Gives ChargePower_kW,
    IsCharging and ChargerClass; ``pack_kwh`` additionally yields
    TimeToFull_min — omitted without it, since capacity is not on the bus and a
    countdown from a guessed pack size is worse than none.

    Appends to the existing channels unless ``replace`` is set, so this never
    silently discards the user's own math channels.
    """
    info = viewer.info()
    if not info.get("loaded"):
        return _err("Load a DBC (or apply an OEM profile) first")
    keys = detect_ev_keys(s["key"] for s in info.get("signals", []))
    missing = [r for r in ("volts", "amps") if r not in keys]
    if missing:
        return _err(f"Loaded DBC has no recognisable {'/'.join(missing)} signal "
                    f"(looked for {EV_SIGNAL_HINTS})")
    defs = ev_charge_channels(keys["volts"], keys["amps"], keys.get("soc"), pack_kwh)
    if not replace:
        have = {d["name"] for d in defs}
        defs = [d for d in viewer.computed.defs() if d["name"] not in have] + defs
    return {"ok": True, "detected": keys, "added": [d["name"] for d in defs],
            **viewer.set_computed(defs)}


@app.post("/api/signals/alarms")
def signals_alarms(req: DefsReq):
    """Set threshold alarms, e.g. {name, key: \"M.Speed\", max: 120}."""
    return {"ok": True, **viewer.set_alarms(req.defs)}


# ===========================================================================
# TX Scheduler
# ===========================================================================
@app.get("/api/tx")
def tx_table():
    return scheduler.table()


@app.post("/api/tx/add")
def tx_add(req: TxAddReq):
    try:
        return {"ok": True, "entry": scheduler.add(req.id, req.data, req.cycle_ms,
                                                    req.mode, req.is_extended, req.name)}
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/tx/update")
def tx_update(req: TxUpdateReq):
    try:
        return {"ok": True, "entry": scheduler.update(req.uid, req.patch)}
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/tx/remove")
def tx_remove(uid: int):
    scheduler.remove(uid); return {"ok": True}


@app.post("/api/tx/start")
def tx_start():
    if not bus.connected:
        return _err("Connect a bus first")
    if why := _cannot_send():
        return _err(why)
    scheduler.start(bus.send); return {"ok": True}


@app.post("/api/tx/stop")
def tx_stop():
    scheduler.stop(); return {"ok": True}


@app.post("/api/tx/send-once")
def tx_send_once(uid: int):
    if not bus.connected:
        return _err("Connect a bus first")
    try:
        return {"ok": True, **scheduler.send_once(uid, bus.send)}
    except Exception as exc:
        return _err(str(exc))


# ===========================================================================
# Automation: rules, jobs, restbus simulation, scripting (Pillar C)
# ===========================================================================
class RuleReq(BaseModel):
    name: str = ""
    when: str
    action: dict
    cooldown_s: float = 0.0


@app.get("/api/rules")
def rules_table():
    return rules.table()


@app.post("/api/rules/add")
def rules_add(req: RuleReq):
    try:
        return {"ok": True, "rule": rules.add(req.name, req.when, req.action,
                                              cooldown_s=req.cooldown_s)}
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/rules/remove")
def rules_remove(uid: int):
    rules.remove(uid); return {"ok": True}


@app.post("/api/rules/enable")
def rules_enable(uid: int, enabled: bool = True):
    rules.set_enabled(uid, enabled); return {"ok": True}


class JobReq(BaseModel):
    name: str
    kind: str                 # scan | record
    schedule: str = ""        # "every:<seconds>" or "" for manual
    spec: dict = {}


@app.get("/api/jobs")
def jobs_list():
    return {"jobs": jobs_runner.list_jobs()}


@app.post("/api/jobs/add")
def jobs_add(req: JobReq):
    return {"ok": True, "job": jobs_runner.add_job(req.name, req.kind,
                                                   schedule=req.schedule, spec=req.spec)}


@app.post("/api/jobs/remove")
def jobs_remove(jid: int):
    jobs_runner.remove_job(jid); return {"ok": True}


@app.post("/api/jobs/enable")
def jobs_enable(jid: int, enabled: bool = True):
    jobs_runner.set_enabled(jid, enabled); return {"ok": True}


@app.post("/api/jobs/run")
def jobs_run(jid: int):
    try:
        return {"ok": True, "result": jobs_runner.run_now(jid)}
    except Exception as exc:
        return _err(str(exc))


# ----- restbus simulation --------------------------------------------------
@app.post("/api/restbus/load-builder")
def restbus_load_builder():
    """Build the restbus plan from the current DBC Builder model."""
    try:
        import cantools
        db = cantools.database.load_string(dbc.to_dbc_string(), database_format="dbc")
        return {"ok": True, **restbus.load_db(db)}
    except Exception as exc:
        return _err(str(exc))


class RestbusProfileReq(BaseModel):
    profile_id: int


@app.post("/api/restbus/load-profile")
def restbus_load_profile(req: RestbusProfileReq):
    p = oem.get_profile(req.profile_id)
    if not p or not p.get("dbc"):
        return _err("Profile has no DBC")
    try:
        import cantools
        db = cantools.database.load_string(p["dbc"], database_format="dbc")
        return {"ok": True, **restbus.load_db(db)}
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/restbus/start")
def restbus_start():
    if not bus.connected:
        return _err("Connect a bus first")
    if why := _cannot_send(replaying=True):
        return _err(why)
    return {"ok": True, **restbus.start()}


@app.post("/api/restbus/stop")
def restbus_stop():
    return {"ok": True, **restbus.stop()}


@app.get("/api/restbus/status")
def restbus_status():
    return restbus.status()


# ----- scripting -----------------------------------------------------------
class ScriptReq(BaseModel):
    code: str
    timeout: float = 5.0


@app.post("/api/script/run")
def script_run(req: ScriptReq):
    send = bus.send if bus.connected else None
    ctx = ScriptContext(send=send, latest=lambda k, d=None: viewer._latest.get(k, d))
    return {"ok": True, **run_script(req.code, ctx, timeout=min(req.timeout, 15.0))}


# ===========================================================================
# Protocol Decoder
# ===========================================================================
@app.get("/api/decode/live")
def decode_live():
    return {"connected": bus.connected, "frames": list(proto_recent)}


@app.post("/api/decode/clear")
def decode_clear():
    proto_recent.clear()
    return {"ok": True}


@app.post("/api/decode/frame")
def decode_frame(req: DecodeReq):
    try:
        data = bytes(int(b, 16) for b in req.data.replace(",", " ").split())
        return {"ok": True, "result": ProtocolDecoder().decode(req.id, data, req.is_extended)}
    except Exception as exc:
        return _err(str(exc))


# ----- Frame decoder (BusMaster-style byte/bit view) -----------------------
# Two interchangeable signal sources feed the SAME decode UI:
#   • a DBC  → cantools DB, decoded by framedecode (full: enums/min-max/units)
#   • a cloud Signature JSON → jsondecode (limited; no cantools needed)
# Only one is active at a time; loading one clears the other.
import cantools as _cantools           # noqa: E402  (local to this feature)
from .framedecode import decode_frames as _decode_frames
from . import jsondecode as _jsondecode

_decode_db = None                      # cantools DB (DBC source)
_decode_json = None                    # signature message map (JSON source)


@app.post("/api/decode/dbc-import")
async def decode_dbc_import(file: UploadFile = File(...)):
    """Load a DBC for the frame decoder; returns its message/signal catalogue."""
    global _decode_db, _decode_json
    usage_mod.count("decoderDefinitionsLoaded")
    try:
        text = (await file.read()).decode("utf-8", "replace")
        _decode_db = _cantools.database.load_string(text, database_format="dbc")
        _decode_json = None            # DBC now active; drop any JSON source
        msgs = [{"id_hex": f"{m.frame_id:X}", "name": m.name, "length": m.length,
                 "signals": [s.name for s in m.signals]} for m in _decode_db.messages]
        return {"ok": True, "dbc": file.filename, "messages": msgs}
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/decode/json-import")
async def decode_json_import(file: UploadFile = File(...)):
    """Load a cloud Signature JSON for the frame decoder; returns its catalogue.

    Format: ``{"<decimal_id>": [{fieldName, startingBit, size, multiplier,
    offset, signed, reverse, evData}, ...], ...}``. See ``jsondecode`` and
    ``docs/JSON_SIGNATURE_DECODE.md`` for the (validated) bit/byte convention.
    """
    global _decode_db, _decode_json
    try:
        text = (await file.read()).decode("utf-8", "replace")
        _decode_json = _jsondecode.load_signature(text)
        _decode_db = None              # JSON now active; drop any DBC source
        return {"ok": True, "json": file.filename,
                "messages": _jsondecode.signature_messages(_decode_json)}
    except Exception as exc:
        return _err(str(exc))


class DecodeFramesReq(BaseModel):
    frames: list = []                  # [{id: "94"|148, data: "0006320040001C00"}]


@app.post("/api/decode/frames")
def decode_frames_route(req: DecodeFramesReq):
    if _decode_json is not None:
        return {"ok": True, "frames": _jsondecode.decode_frames(_decode_json, req.frames)}
    if _decode_db is not None:
        return {"ok": True, "frames": _decode_frames(_decode_db, req.frames)}
    return _err("Upload a .dbc or .json first")


# ----- Log import (Vehicle Spy 3 / any python-can log) → Frame Decoder Trace
class LogPathReq(BaseModel):
    path: str


class LogTraceReq(BaseModel):
    path: str
    id: int
    ext: bool = False


@app.post("/api/log/catalogue")
def log_catalogue(req: LogPathReq):
    """Every arbitration ID found in an uploaded log, with counts + time span."""
    from .reverse import load_log_frames
    try:
        frames = load_log_frames(req.path)
    except Exception as exc:
        return _err(str(exc))
    messages = []
    for (arb_id, ext), data in frames.items():
        ts = data["timestamps"]
        messages.append({
            "id": arb_id, "id_hex": f"{arb_id:X}", "ext": ext,
            "count": len(data["payloads"]),
            "first_ts": ts[0] if ts else None, "last_ts": ts[-1] if ts else None,
        })
    messages.sort(key=lambda m: m["id"])
    return {"ok": True, "messages": messages}


@app.post("/api/log/trace")
def log_trace(req: LogTraceReq):
    """Every captured occurrence of one ID, as {label, data} pairs — the same
    shape the Frame Decoder's Trace view already accepts, so the frontend
    decodes it with the ordinary /api/decode/frames call, real log payloads
    in real capture order."""
    from .reverse import load_log_frames
    try:
        frames = load_log_frames(req.path)
    except Exception as exc:
        return _err(str(exc))
    bucket = frames.get((req.id, req.ext))
    if bucket is None:
        return _err(f"id 0x{req.id:X} not found in this log")
    rows = [{"label": f"{ts:.3f}", "data": payload.hex().upper()}
            for ts, payload in zip(bucket["timestamps"], bucket["payloads"])]
    return {"ok": True, "frames": rows}


@app.post("/api/log/signals")
def log_signals(req: LogPathReq):
    """Decode an uploaded log end-to-end against whatever DBC is currently
    loaded into the Signal Viewer — the offline counterpart to its live bus
    decode, so the same strip charts / signal picker work from a file."""
    from .reverse import load_log_frames, flatten_frames_by_id
    try:
        frames = load_log_frames(req.path)
    except Exception as exc:
        return _err(str(exc))
    result = viewer.decode_frames_offline(flatten_frames_by_id(frames))
    if not result["loaded"]:
        return _err("Load a DBC into the Signal Viewer first")
    viewer.open_log(frames, result["t0"])
    return JSONResponse({"ok": True, **result})


# ----- Format converter (DBC ⇄ JSON ⇄ CSV) ---------------------------------
from . import convert as _convert_mod


#: The platform's header list (``fieldnames``): uploaded once, kept in the data folder.
header_list = fieldnames.HeaderList(os.path.join(DATA_DIR, "field_names.json"))


@app.post("/api/convert")
async def convert_route(to: str, file: UploadFile = File(...), src: str | None = None):
    """One-shot convert an uploaded DBC / Signature-JSON / CSV to format ``to``.

    Source format auto-detected from the filename/content unless ``src`` given.
    Returns the converted text plus a summary and any (loss) warnings.
    """
    try:
        text = (await file.read()).decode("utf-8-sig", "replace")
        res = _convert_mod.convert(text, to_fmt=to, from_fmt=src, filename=file.filename or "",
                                   headers=header_list)
    except Exception as exc:
        return _err(str(exc))
    stem = (file.filename or "converted").rsplit(".", 1)[0] or "converted"
    return {"ok": True, "filename": f"{stem}.{to}", "content": res["content"],
            "warnings": res["warnings"], "summary": res["summary"]}


@app.post("/api/convert/parse")
async def convert_parse_route(file: UploadFile = File(...), src: str | None = None):
    """Parse an uploaded file into the editable canonical model (workbench)."""
    try:
        text = (await file.read()).decode("utf-8-sig", "replace")
        res = _convert_mod.parse(text, from_fmt=src, filename=file.filename or "")
    except Exception as exc:
        # A JSON that cannot be read still gets its checks: they say where it is wrong.
        if (file.filename or "").lower().endswith(".json"):
            return JSONResponse({"ok": False, "error": str(exc),
                                 "checks": sigcheck.check_json(text, header_list)}, status_code=400)
        return _err(str(exc))
    stem = (file.filename or "converted").rsplit(".", 1)[0] or "converted"
    checks = (sigcheck.check_json(text, header_list) if res["from"] == "json"
              else sigcheck.check_model(res["model"], header_list))
    return {"ok": True, "source_fmt": res["from"], "source_name": stem, "checks": checks,
            "text": text if res["from"] == "json" else None,
            "model": res["model"], "warnings": res["warnings"], "summary": res["summary"]}


@app.post("/api/convert/repair")
async def convert_repair_route(file: UploadFile = File(...), names: bool = True):
    """Open a JSON that is broken or has faults, corrected, with a line for each correction.

    ``names=false`` leaves the field names as they are: a file opened only to be compared
    should show its own. The file on disk is never written.
    """
    from . import jsonrepair
    try:
        data, fixes = jsonrepair.repair((await file.read()).decode("utf-8-sig", "replace"))
        text = _convert_mod.json_text(data)
        signed = sum("has a sign" in f["text"] for f in sigcheck.check_json(text)["findings"])
        res = _convert_mod.parse(text, from_fmt="json")
        model, renamed = sigcheck.repair_names(res["model"], header_list) if names else (res["model"], 0)
    except Exception as exc:
        return _err(str(exc))
    done = [str(f) for f in fixes]
    if renamed:
        done.append(f"{renamed} field name{'' if renamed == 1 else 's'} corrected.")
    if signed:
        done.append(f"{signed} offset{'' if signed == 1 else 's'} written without a sign.")
    return {"ok": True, "source_fmt": "json", "source_name": (file.filename or "repaired").rsplit(".", 1)[0],
            "checks": sigcheck.check_model(model, header_list, for_json=True), "text": text,
            "model": model, "warnings": res["warnings"], "summary": res["summary"], "repairs": done}


class ConvertExportReq(BaseModel):
    model: dict
    to: str
    source_name: str | None = "converted"


class ConvertModelReq(BaseModel):
    model: dict
    source_fmt: str | None = None


@app.post("/api/convert/json")
def convert_json_route(req: ConvertModelReq):
    """The Signature JSON this model makes, and which names the rules changed on the way."""
    try:
        renamed, _ = _convert_mod._dedupe_signal_names(req.model)
        _, changes = fieldnames.json_names(req.model, header_list, renamed)
        res = _convert_mod.serialize(req.model, "json", header_list)
    except Exception as exc:
        return _err(str(exc))
    return {"ok": True, "content": res["content"], "warnings": res["warnings"],
            "names": [{"id": fid, "from": a, "to": b, "header": h,
                       "title": header_list.title(b)} for fid, a, b, h in changes]}


@app.post("/api/convert/repair-model")
def convert_repair_model_route(req: ConvertModelReq):
    """The same for a definition that is open and was changed: only names can still be wrong."""
    try:
        model, renamed = sigcheck.repair_names(req.model, header_list)
    except Exception as exc:
        return _err(str(exc))
    return {"ok": True, "model": model,
            "repairs": [f"{renamed} field name{'' if renamed == 1 else 's'} corrected."] if renamed else []}


@app.post("/api/convert/check")
def convert_check_route(req: ConvertModelReq):
    """The checks again, after an edit in the workbench."""
    try:
        return {"ok": True, "checks": sigcheck.check_model(
            req.model, header_list, for_json=req.source_fmt == "json")}
    except Exception as exc:
        return _err(str(exc))


class ConvertCompareReq(BaseModel):
    a: dict
    b: dict


@app.post("/api/convert/compare")
def convert_compare_route(req: ConvertCompareReq):
    """Two definitions signal by signal, whatever format each came from."""
    try:
        return {"ok": True, **sigcheck.compare(req.a, req.b, header_list)}
    except Exception as exc:
        return _err(str(exc))


class ConvertMergeReq(ConvertCompareReq):
    actions: list[dict]


@app.post("/api/convert/merge")
def convert_merge_route(req: ConvertMergeReq):
    """``a`` with the picked signals of ``b`` added, taken over, or its own deleted."""
    try:
        return {"ok": True, **sigcheck.merge(req.a, req.b, req.actions)}
    except Exception as exc:
        return _err(str(exc))


@app.get("/api/fieldnames")
def fieldnames_get():
    return {"ok": True, **header_list.info()}


@app.post("/api/fieldnames")
async def fieldnames_upload(file: UploadFile = File(...)):
    """Use this header list for the JSON field names from now on."""
    try:
        header_list.replace((await file.read()).decode("utf-8-sig", "replace"),
                            os.path.basename(file.filename or ""))
        return {"ok": True, **header_list.info()}
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/fieldnames/clear")
def fieldnames_clear():
    header_list.clear()
    return {"ok": True, **header_list.info()}


@app.post("/api/convert/export")
def convert_export_route(req: ConvertExportReq):
    """Serialize an edited/filtered canonical model to ``to`` with a stamped name."""
    import datetime
    usage_mod.count("conversions")
    try:
        res = _convert_mod.serialize(req.model, req.to, header_list)
    except Exception as exc:
        return _err(str(exc))
    ts = datetime.datetime.now().strftime("%d%m%y_%H%M%S")
    stem = (req.source_name or "converted").strip() or "converted"
    # JSON = the cloud's Signature file; a source already named so is not named so twice.
    prefix = "Signature_" if req.to == "json" and not stem.startswith("Signature_") else ""
    return {"ok": True, "filename": f"{prefix}{stem}_{ts}.{req.to}",
            "content": res["content"], "warnings": res["warnings"]}


# ===========================================================================
# Cloud check (did the device report what was on the bus?)
# ===========================================================================
cloud_check = CloudCheck(header_list)


def _cloud_summary() -> dict:
    sent = tx_recorder.store()
    plan = replayer.plan()
    return {"ok": True, **cloud_check.summary(),
            # What "From TX replay" would compare with, so the button can say it or stay off.
            "replay": {"recorded": len(sent) if sent else 0,
                       "planned": sum(s.frames for s in plan.segments) if plan else 0}}


@app.get("/api/cloud")
def cloud_get():
    return _cloud_summary()


@app.post("/api/cloud/log")
async def cloud_log(file: UploadFile = File(...)):
    """The platform's raw-log export. Read into memory only: it names real devices."""
    data = await file.read()
    try:
        cloud_check.set_log(data.decode("utf-8-sig", "replace"), os.path.basename(file.filename or ""))
    except Exception as exc:
        return _err(str(exc))
    usage_mod.count("cloudChecks")
    return _cloud_summary()


@app.post("/api/cloud/definition")
async def cloud_definition(file: UploadFile = File(...)):
    data = await file.read()
    try:
        cloud_check.set_definition(data.decode("utf-8-sig", "replace"), os.path.basename(file.filename or ""))
        return _cloud_summary()
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/cloud/reference")
def cloud_reference(file: UploadFile = File(...)):
    """A CAN log of what was on the bus. Several can be added; they count together."""
    try:
        store = logstore.load(_save_upload(file))
        cloud_check.add_reference(Reference.from_store(os.path.basename(file.filename or ""), store))
        return _cloud_summary()
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/cloud/reference/replay")
def cloud_reference_replay():
    """What TX replay sent (recorded on the way out), else what it has loaded to send."""
    try:
        sent, plan = tx_recorder.store(), replayer.plan()
        if sent is not None and len(sent):
            cloud_check.add_reference(Reference.from_store("TX replay, as sent", sent, kind="replay"))
        elif plan and plan.segments:
            for seg in plan.segments:
                name = os.path.basename(str(seg.item.path))
                cloud_check.add_reference(Reference.from_store(name, seg.store, seg.sel, kind="replay"))
        else:
            return _err("TX replay has no log loaded")
        return _cloud_summary()
    except Exception as exc:
        return _err(str(exc))


class CloudRemoveReq(BaseModel):
    what: str
    name: str = ""


@app.post("/api/cloud/remove")
def cloud_remove(req: CloudRemoveReq):
    try:
        cloud_check.remove(req.what, req.name)
        return _cloud_summary()
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/cloud/clear")
def cloud_clear():
    cloud_check.clear()
    return _cloud_summary()


@app.get("/api/cloud/packets")
def cloud_packets(filter: str = "all", q: str = "", offset: int = 0, limit: int = 200):
    try:
        return {"ok": True, **cloud_check.packets(filter, q, max(0, offset), min(max(1, limit), 1000))}
    except Exception as exc:
        return _err(str(exc))


@app.get("/api/cloud/packet/{n}")
def cloud_packet(n: int):
    try:
        return {"ok": True, "packet": cloud_check.packet(n)}
    except Exception as exc:
        return _err(str(exc))


@app.get("/api/cloud/matrix")
def cloud_matrix(mode: str = "values", offset: int = 0, limit: int = 200):
    """Every packet's CAN data side by side: a row per packet, a column per signal or CAN ID."""
    try:
        return {"ok": True, **cloud_check.matrix(mode, max(0, offset), min(max(1, limit), 1000))}
    except Exception as exc:
        return _err(str(exc))


@app.get("/api/cloud/signals")
def cloud_signals():
    return {"ok": True, "rows": cloud_check.signals()}


@app.get("/api/cloud/signal")
def cloud_signal(id: int, name: str):
    try:
        return {"ok": True, **cloud_check.history(id, name)}
    except Exception as exc:
        return _err(str(exc))


@app.get("/api/cloud/compare")
def cloud_compare():
    res = cloud_check.compare()
    if res is None:
        return {"ok": True, "ids": [], "rows": [], "files": []}
    return {"ok": True, **{k: v for k, v in res.items() if k != "packets"}}


@app.get("/api/cloud/xlsx")
def cloud_xlsx():
    import datetime
    if not cloud_check.log:
        return _err("Upload a cloud log first")
    stamp = datetime.datetime.now().strftime("%d%m%y_%H%M%S")
    return Response(
        content=_cloud_workbook(cloud_check),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="Cloud_check_{stamp}.xlsx"'})


# ===========================================================================
# Dashboard (standard decoded values)
# ===========================================================================
@app.get("/api/dashboard")
def dashboard_get():
    return {"connected": bus.connected, **dashboard.snapshot()}


@app.post("/api/dashboard/clear")
def dashboard_clear():
    dashboard.clear()
    return {"ok": True}


# ===========================================================================
# Diagnostic Trouble Codes
# ===========================================================================
@app.get("/api/dtc")
def dtc_get():
    return {"connected": bus.connected, **dtc.snapshot()}


@app.post("/api/dtc/clear")
def dtc_clear():
    """Clear the locally collected DTC list (does not touch the vehicle)."""
    dtc.clear()
    return {"ok": True}


@app.post("/api/dtc/scan")
def dtc_scan():
    """Transmit standard DTC requests (OBD-II Mode 03 & 07, J1939 DM1 request)."""
    usage_mod.count("dtcScans")
    if not bus.connected:
        return _err("Connect a bus first")
    try:
        # OBD-II functional requests on 0x7DF (single frame: len, mode).
        bus.send(can.Message(arbitration_id=0x7DF, is_extended_id=False,
                             data=bytes([0x01, 0x03, 0, 0, 0, 0, 0, 0])))   # stored
        bus.send(can.Message(arbitration_id=0x7DF, is_extended_id=False,
                             data=bytes([0x01, 0x07, 0, 0, 0, 0, 0, 0])))   # pending
        # J1939 request for DM1 (PGN 0xEA00, requested PGN 0xFECA little-endian, global dest).
        req_id = (6 << 26) | (0xEA << 16) | (0xFF << 8) | 0xF9
        bus.send(can.Message(arbitration_id=req_id, is_extended_id=True,
                             data=bytes([0xCA, 0xFE, 0x00])))
        return {"ok": True}
    except Exception as exc:
        return _err(str(exc))


@app.post("/api/dtc/clear-ecu")
def dtc_clear_ecu():
    """Send OBD-II Mode 04 (clear DTCs) to the vehicle — a real write action."""
    if not bus.connected:
        return _err("Connect a bus first")
    try:
        bus.send(can.Message(arbitration_id=0x7DF, is_extended_id=False,
                             data=bytes([0x01, 0x04, 0, 0, 0, 0, 0, 0])))
        return {"ok": True}
    except Exception as exc:
        return _err(str(exc))


# ===========================================================================
# Live WebSocket (CAN Logger)
# ===========================================================================
@app.websocket("/ws/live")
async def ws_live(ws: WebSocket):
    await ws.accept()
    try:
        while True:
            # Capture the logger reference once: a concurrent disconnect can swap
            # bus.logger to None between an `if` check and the deref.
            logger = bus.logger
            payload = logger.snapshot() if logger else {"running": False}
            payload["connected"] = bus.connected
            payload["replay"] = replayer.status()
            payload["bus_health"] = bus.health()      # PCAN's error state: what its red LED means
            payload["studio"] = studio.badge()        # Capture studio records in the background of every view
            await ws.send_json(payload)
            await asyncio.sleep(0.2)
    except (WebSocketDisconnect, Exception):
        return


# ----- static UI (mounted last) --------------------------------------------
# Serve index.html through a route so the single app __version__ is injected into
# the asset URLs (?v=) — one version number drives both the UI chip and cache-busting.
# --------------------------------------------------------------------------- #
# Capture studio: guided log collection (ucando/capture)
# --------------------------------------------------------------------------- #
studio = Studio(bus=bus, config=config, storage=storage, oem=oem, data_dir=DATA_DIR, count=usage_mod.count)


def _studio_to_cloud(name: str, paths: list[str]) -> None:
    """A session's files as one Cloud check reference: together they are what was on the bus."""
    ref = Reference(name)
    for p in paths:
        store = logstore.load(p)
        for i in range(len(store)):
            ref.add(int(store.ids[i]), store.payload(i))
    cloud_check.add_reference(ref)


app.include_router(_studio_router(studio, web_dir=WEB_DIR, to_cloud=_studio_to_cloud, to_viewer=viewer.load_dbc_string))

_INDEX_PATH = os.path.join(WEB_DIR, "index.html")
#: Every file index.html loads with ``?v=__VER__``. ``test_ui`` fails when a
#: web/*.js or web/*.css exists that this tuple does not name.
_ASSETS = ("shell.js", "app.js", "studio.js", "style.css")

# Windows' MIME table often lacks .woff2; served as text/plain or
# application/octet-stream the bundled Inter is refused and the page falls back
# to Segoe without a word.
mimetypes.add_type("font/woff2", ".woff2")


def _asset_token() -> str:
    """Cache-busting token for the ``?v=`` on the asset URLs.

    ``__version__`` alone is not enough: it only moves at release, so every UI
    edit in between kept the *same* URL and the browser reused its cached copy —
    the static mount sends only ETag/Last-Modified (no ``Cache-Control``), and
    browsers then apply heuristic freshness and may not revalidate at all. The
    symptom is an edit that is live server-side but invisible in the page.

    Folding in a digest of every asset's size+mtime makes any edit a new URL. A
    digest rather than ``max(mtime)``: with a max, editing an asset that is *not*
    the newest leaves the token unchanged and the stale-cache bug returns for that
    file. In a frozen build the stamps are fixed at build time, so the token stays
    stable per release.
    """
    parts = []
    for name in _ASSETS:
        try:
            st = os.stat(os.path.join(WEB_DIR, name))
        except OSError:
            continue
        parts.append(f"{name}:{st.st_size}:{st.st_mtime_ns}")
    if not parts:
        return __version__
    digest = hashlib.sha1("|".join(parts).encode()).hexdigest()[:8]
    return f"{__version__}-{digest}"


@app.get("/", response_class=HTMLResponse)
@app.get("/index.html", response_class=HTMLResponse)
def _serve_index():
    try:
        with open(_INDEX_PATH, encoding="utf-8") as fh:
            # no-store: this page *carries* the ?v= tokens, so it must never be
            # cached itself — a stale index pins the browser to stale asset URLs
            # and no amount of editing app.js would ever reach the page.
            return HTMLResponse(fh.read().replace("__VER__", _asset_token()),
                                headers={"Cache-Control": "no-store"})
    except OSError:
        return HTMLResponse("<h1>uCANdo</h1><p>UI not found.</p>", status_code=500)


if os.path.isdir(WEB_DIR):
    app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
