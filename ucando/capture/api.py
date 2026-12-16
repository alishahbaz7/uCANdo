"""Capture studio over REST: ``/api/studio/...``. Thin on purpose: the rules live in ``studio.py``."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
from typing import Callable, Optional

from fastapi import APIRouter, File, Form, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel

from . import qr, report
from .phone import MAX_PHOTO, Phone, page_path
from .studio import Studio

_MIME = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp", "heic": "image/heic"}


class NewReq(BaseModel):
    vehicle: dict
    people: dict = {}


class VehicleReq(BaseModel):
    vehicle: dict
    people: Optional[dict] = None


class IdReq(BaseModel):
    id: str


class TextReq(BaseModel):
    text: str = ""


class ShareReq(BaseModel):
    id: str
    private: bool = False
    recordings: bool = True


class ConnectReq(BaseModel):
    slot: int = 1
    hw: str
    channel: str
    bitrate: int = 500_000
    listen_only: bool = True
    tap: dict = {}


class TapReq(BaseModel):
    tap: dict = {}


class SlotReq(BaseModel):
    slot: int = 1


class BitrateReq(BaseModel):
    hw: str
    channel: str


class TestReq(BaseModel):
    id: str
    pace: str = "normal"
    reason: str = ""


class AttemptReq(BaseModel):
    n: int
    what: str
    text: str = ""


class CustomReq(BaseModel):
    title: str = ""
    states: str = ""
    cycles: int = 5
    pace: str = "auto"
    start: str = ""


class AllowReq(BaseModel):
    allowed: bool
    by: str = ""


class ReadingReq(BaseModel):
    key: str = ""
    values: dict = {}
    other: list[dict] = []
    source: str = ""
    note: str = ""


class NumberReq(BaseModel):
    n: int


class FindingReq(BaseModel):
    key: str
    name: Optional[str] = None
    out: Optional[bool] = None
    pick: Optional[int] = None


class FilesReq(BaseModel):
    what: str = "recording"
    tap: Optional[str] = None
    id: Optional[str] = None                                  # a finished session; without it, the open one


class OnReq(BaseModel):
    on: bool


class _Said(APIRoute):
    """An answer a person can read instead of a traceback. The app's way: ``{ok: false, error}``."""

    def get_route_handler(self):
        inner = super().get_route_handler()

        async def run(request):
            try:
                return await inner(request)
            except KeyError:
                return JSONResponse({"ok": False, "error": "This is not here any more. Open the session again"})
            except (ValueError, RuntimeError) as exc:
                return JSONResponse({"ok": False, "error": str(exc)})
            except OSError as exc:
                return JSONResponse({"ok": False, "error": f"The file or folder could not be used: {exc.strerror or exc}"})
        return run


def router(studio: Studio, *, web_dir: str, to_cloud: Callable[[str, list[str]], None],
           to_viewer: Callable[[str, str], None]) -> APIRouter:
    """*to_cloud(name, paths)* adds a Cloud check reference, *to_viewer(dbc, name)* loads a DBC in the
    Signal viewer: both belong to the server, not to the studio."""
    r = APIRouter(prefix="/api/studio", route_class=_Said)
    studio.phone = phone = Phone(studio, page_path(web_dir))
    ok = {"ok": True}

    # ----- the repository
    @r.get("/sessions")
    def sessions(q: str = ""):
        return {"ok": True, **studio.overview(q), "options": studio.options()}

    @r.post("/create")
    def create(req: NewReq):
        return {"ok": True, **studio.create(req.vehicle, req.people)}

    @r.post("/open")
    def open_(req: IdReq):
        studio.open(req.id)
        return ok

    @r.post("/vehicle-of")
    def vehicle_of(req: IdReq):
        return {"ok": True, "vehicle": studio.vehicle_of(req.id)}

    @r.post("/close")
    def close():
        studio.close()
        return ok

    @r.post("/remove")
    def remove(req: IdReq):
        if studio.session and studio.session.id == req.id:
            raise ValueError("Close the session first")
        return {"ok": True, "moved_to": studio.repo.remove(req.id)}

    @r.post("/folder")
    def folder(req: TextReq):
        studio.set_folder(req.text)
        return ok

    @r.post("/reveal")
    def reveal(req: TextReq):
        """Show a session, or the whole repository, in Explorer. Only ever a folder of the repository."""
        if req.text == "_shared":
            path = os.path.join(studio.repo.folder, "_shared")
        else:
            path = studio.repo.find(req.text) if req.text else studio.repo.folder
        if sys.platform == "win32" and os.path.isdir(path):
            subprocess.Popen(["explorer", os.path.normpath(path)])
            return ok
        raise ValueError("The folder cannot be opened here: " + path)

    @r.post("/share")
    def share(req: ShareReq):
        if studio.session and studio.session.id == req.id:
            if studio.recs:
                raise ValueError("Stop the recording first")
            studio.session.save()
        return {"ok": True, **studio.repo.share(req.id, private=req.private, recordings=req.recordings)}

    @r.get("/shared")
    def shared(name: str):
        return FileResponse(studio.repo.shared_path(name), filename=name, media_type="application/zip")

    @r.post("/upload")
    async def upload(file: UploadFile = File(...)):
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
            while chunk := await file.read(1 << 20):
                tmp.write(chunk)
        try:
            return {"ok": True, **await asyncio.to_thread(studio.repo.take_in, tmp.name)}
        finally:
            os.unlink(tmp.name)

    @r.get("/compare")
    def compare(a: str, b: str):
        return {"ok": True, **studio.repo.compare(a, b)}

    # ----- the open session
    @r.get("/state")
    def state():
        return {"ok": True, **studio.state()}

    @r.get("/live")
    def live():
        return studio.live()

    @r.post("/vehicle")
    def vehicle(req: VehicleReq):
        studio.set_vehicle(req.vehicle, req.people)
        return ok

    @r.post("/set")
    def set_(req: TextReq):
        studio.set_plan(req.text)
        return ok

    @r.post("/requests")
    def requests_(req: AllowReq):
        studio.set_requests(req.allowed, req.by)
        return ok

    # ----- connections
    @r.post("/connect")
    def connect(req: ConnectReq):
        try:
            return {"ok": True, **studio.connect(req.slot, req.hw, req.channel, req.bitrate, req.tap, req.listen_only)}
        except (ValueError, RuntimeError):
            raise
        except Exception as exc:                              # every driver has its own errors
            raise ValueError(f"The adapter did not open: {exc}")

    @r.post("/record")
    def record(req: TapReq):
        return {"ok": True, **studio.record_current(req.tap)}

    @r.post("/stop")
    def stop(req: SlotReq):
        studio.stop_recording(req.slot)
        return ok

    @r.post("/disconnect")
    def disconnect(req: SlotReq):
        studio.disconnect(req.slot)
        return ok

    @r.post("/tap")
    def tap(req: TapReq):
        return {"ok": True, "tap": studio.need().set_tap(req.tap)}

    @r.post("/check")
    def check(req: SlotReq):
        studio.check_bus(req.slot)
        return ok

    @r.post("/bitrate")
    def bitrate(req: BitrateReq):
        return {"ok": True, **studio.find_bitrate(req.hw, req.channel)}

    # ----- tests
    @r.post("/test/start")
    def test_start(req: TestReq):
        return {"ok": True, **studio.start_test(req.id, req.pace)}

    @r.post("/test/done")
    def test_done():
        studio.runner.tap()
        return ok

    @r.post("/test/stop")
    def test_stop():
        studio.runner.stop()
        return ok

    @r.post("/test/cancel")
    def test_cancel():
        studio.runner.cancel()
        return ok

    @r.post("/test/skip")
    def test_skip(req: TestReq):
        studio.skip(req.id, req.reason)
        return ok

    @r.post("/test/result")
    def test_result(req: AttemptReq):
        studio.mark_attempt(req.n, req.what, req.text)
        return ok

    @r.post("/test/recheck")
    def test_recheck(req: NumberReq):
        if req.n:
            studio.recheck(req.n)
        else:
            studio.recheck_all()
        return ok

    @r.post("/test/add")
    def test_add(req: CustomReq):
        return {"ok": True, "id": studio.add_test(req.model_dump())}

    @r.post("/test/remove")
    def test_remove(req: IdReq):
        studio.remove_test(req.id)
        return ok

    @r.post("/mark")
    def mark(req: TextReq):
        studio.mark(req.text)
        return ok

    # ----- readings and photos
    @r.post("/reading/begin")
    def reading_begin():
        return {"ok": True, "key": studio.begin_reading()}

    @r.post("/reading")
    def reading(req: ReadingReq):
        return {"ok": True, "reading": studio.save_reading(req.key, req.values, req.source, req.note, req.other)}

    @r.post("/reading/remove")
    def reading_remove(req: NumberReq):
        studio.need().remove_reading(req.n)
        return ok

    @r.post("/photo")
    async def photo(slot: str = Form("other"), label: str = Form(""), note: str = Form(""), file: UploadFile = File(...)):
        data = await file.read(MAX_PHOTO + 1)
        if len(data) > MAX_PHOTO:
            raise ValueError("This photo is too large")
        return {"ok": True, "photo": studio.add_photo(slot, data, label, note)}

    @r.get("/photo/{n}")
    def photo_file(n: int):
        s = studio.need()
        p = s.photo(n)
        return FileResponse(s.inside("photos", p["file"]), media_type=_MIME.get(p["file"].rsplit(".", 1)[-1], "application/octet-stream"),
                            headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"})

    @r.post("/photo/remove")
    def photo_remove(req: NumberReq):
        studio.need().remove_photo(req.n)
        return ok

    # ----- what was found
    @r.get("/findings")
    def findings():
        rows = studio.findings()
        for f in rows:
            f["where"] = report.where(f["answer"])
            f["meaning"] = report.meaning(f["answer"])
            f["tap_name"] = studio.need().tap_name(f["tap"])
            f["answers"] = [{"where": report.where(a), "cycles": a.get("cycles")} for a in f["answers"]]
        return {"ok": True, "findings": rows}

    @r.post("/finding")
    def finding(req: FindingReq):
        studio.set_finding(req.key, name=req.name, out=req.out, pick=req.pick)
        return ok

    @r.get("/dbc")
    def dbc():
        text, _left = studio.dbc()
        s = studio.need()
        return Response(text, media_type="text/plain", headers={"Content-Disposition": _attachment(f"{s.title()} {s.id}.dbc")})

    @r.post("/profile")
    def profile():
        return {"ok": True, **studio.save_profile()}

    @r.get("/report.html", response_class=HTMLResponse)
    def report_html():
        s = studio.need()
        page = report.html(s, studio._profile())
        for p in s.data["photos"]:                            # the same page, with the photos served from here
            src = "photos/" + p["file"].replace("%", "%25").replace("#", "%23").replace("?", "%3F")
            page = page.replace(f'"{src}"', f'"/api/studio/photo/{p["n"]}"')
        return page

    @r.get("/report.xlsx")
    def report_xlsx():
        s = studio.need()
        return Response(report.workbook(s, studio._profile()),
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": _attachment(f"{s.title()} {s.id} report.xlsx")})

    @r.post("/to/replay")
    def to_replay(req: FilesReq):
        name = studio.scenario(req.what, req.tap, req.id)
        # The part being written now has no end yet, so it is not in the scenario: the page says so.
        here = studio.session and req.id in (None, studio.session.id)
        return {"ok": True, "name": name, "unfinished": bool(here and studio.recs and req.what == "recording")}

    @r.post("/to/cloud")
    def cloud(req: FilesReq):
        tap_, files = studio.files(req.what, req.tap)
        to_cloud(f"{studio.need().title()}, {tap_['name']}", [f["path"] for f in files])
        return ok

    @r.post("/to/signals")
    def signals():
        text, left = studio.dbc()
        to_viewer(text, f"{studio.need().title()} {studio.need().id}.dbc")
        return {"ok": True, "left": left}

    # ----- the phone
    @r.get("/phone")
    def phone_info():
        return {"ok": True, **phone.info()}

    @r.post("/phone")
    def phone_on(req: OnReq):
        if req.on:
            studio.need()
            phone.start()
        else:
            phone.stop()
        return {"ok": True, **phone.info()}

    @r.get("/phone/qr.svg")
    def phone_qr(i: int = 0):
        urls = phone.info()["urls"]
        if not 0 <= i < len(urls):
            return Response(status_code=404)
        return Response(qr.svg(urls[i]), media_type="image/svg+xml", headers={"Cache-Control": "no-store"})

    return r


def _attachment(name: str) -> str:
    from urllib.parse import quote
    plain = "".join(c if c.isascii() and c not in '"\\' else "_" for c in name)
    return f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(name)}"
