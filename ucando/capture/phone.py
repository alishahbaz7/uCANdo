"""The phone as a camera and a second screen.

The person stands at the tailgate and the laptop lies on the seat. With this switched on, a phone on
the same network (at a car mostly its own hotspot, with this PC on it; no internet needed) takes the photos straight into the session and shows the current step with a large
"Done" button.

It is **not** the app: uCANdo itself listens on this PC only and stays that way. This is a second,
tiny server that exists only while it is switched on, answers only under a one-time address, and can
do three things: show the current test, press its buttons, and add photos.
"""

from __future__ import annotations

import logging
import os
import secrets
import socket
import threading
import time

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse

from .. import channel
from . import catalogue

_log = logging.getLogger("ucando.capture")

SKIP_REASONS = ("Not fitted", "Not possible now", "Not safe", "Already known")
PORT = {"release": 8766, "dev": 8866}
MAX_PHOTO = 40 * 1024 ** 2


def _not_the_phone(record: logging.LogRecord) -> bool:
    """The phone asks often, and its address is a key: neither belongs in the console."""
    return not (isinstance(record.args, tuple) and len(record.args) > 2 and str(record.args[2]).startswith("/p/"))


def addresses() -> list[str]:
    """This PC's addresses on the networks it is on, the likeliest first: a hotspot is there for the
    phone. A Windows one is always 192.168.137.1, an iPhone gives 172.20.10.x, many Android phones 192.168.43.x."""
    found: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:      # nothing is sent: this only picks a route
            s.connect(("10.255.255.255", 1))
            found.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        found += [a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
    except OSError:
        pass
    out = []
    for ip in found:
        if ip not in out and not ip.startswith(("127.", "169.254.")):
            out.append(ip)
    out.sort(key=lambda ip: not ip.startswith(("192.168.137.1", "172.20.10.", "192.168.43.")))
    return out


class Phone:
    def __init__(self, studio, page: str):
        self.studio = studio
        self.page = page                                      # path of phone.html
        self.port = self._first = PORT.get(channel.CHANNEL, 8866)
        self.token = ""
        self.error = ""
        self.seen = 0.0                                       # when a phone last asked
        self._server = None
        self._thread = None

    @property
    def on(self) -> bool:
        return self._server is not None

    def status(self) -> dict:
        return {"on": self.on, "here": self.on and time.monotonic() - self.seen < 6, "error": self.error}

    def info(self) -> dict:
        ips = addresses()
        return {**self.status(), "port": self.port,
                "urls": [f"http://{ip}:{self.port}/p/{self.token}" for ip in ips] if self.on else [],
                "networks": len(ips)}

    def start(self) -> None:
        if self.on:
            return
        import uvicorn
        self.token, self.error, self.seen = secrets.token_urlsafe(9), "", 0.0
        # the next free one when another copy has it: the phone gets the port with the address
        for self.port in range(self._first, self._first + 10):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.bind(("0.0.0.0", self.port))
                break
            except OSError:
                sock.close()
        else:
            raise ValueError(f"Ports {self._first} to {self.port} are used by other programs")
        access = logging.getLogger("uvicorn.access")          # shared with the app's own server: left as it is
        kept = access.handlers[:], access.propagate
        server = uvicorn.Server(uvicorn.Config(self._app(self.token), log_config=None, log_level=None, lifespan="off"))
        access.handlers[:], access.propagate = kept
        if _not_the_phone not in access.filters:
            access.addFilter(_not_the_phone)
        self._server = server
        self._thread = threading.Thread(target=self._run, args=(server, sock), name="studio-phone", daemon=True)
        self._thread.start()

    def _run(self, server, sock) -> None:
        try:
            server.run(sockets=[sock])
        except Exception as exc:
            _log.exception("phone page")
            self.error = str(exc)
        finally:
            sock.close()
            if self._server is server:
                self._server = None

    def stop(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.should_exit = True
            if self._thread:
                self._thread.join(timeout=4)
        self.token = ""

    # ----- what a phone may do ---------------------------------------------
    def _app(self, token: str) -> FastAPI:
        app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        st = self.studio

        def allowed(given: str) -> None:
            if not secrets.compare_digest(given.encode(), token.encode()):
                raise HTTPException(404)
            self.seen = time.monotonic()

        async def say(_request, exc):
            return JSONResponse({"ok": False, "error": "This test is not in the list any more" if isinstance(exc, KeyError) else str(exc)})
        for kind in (ValueError, RuntimeError, KeyError):
            app.add_exception_handler(kind, say)

        @app.get("/p/{given}", response_class=HTMLResponse)
        def page(given: str):
            allowed(given)
            with open(self.page, encoding="utf-8") as f:
                return HTMLResponse(f.read(), headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

        @app.get("/p/{given}/state")
        def state(given: str):
            allowed(given)
            return self.view()

        @app.post("/p/{given}/act")
        def act(given: str, body: dict):
            allowed(given)
            do, test = body.get("do"), str(body.get("test") or "")
            if do == "done":
                st.runner.tap()
            elif do == "start":
                st.start_test(test)
            elif do == "stop":
                st.runner.stop()
            elif do == "skip":
                st.skip(test, str(body.get("reason") or "Not possible now"))
            elif do == "mark":
                st.mark()
            else:
                raise ValueError("Unknown action")
            return {"ok": True}

        @app.post("/p/{given}/photo")
        async def photo(given: str, slot: str = Form("other"), file: UploadFile = File(...)):
            allowed(given)
            data = await file.read(MAX_PHOTO + 1)
            if len(data) > MAX_PHOTO:
                raise ValueError("This photo is too large")
            p = st.add_photo(slot, data)
            return {"ok": True, "label": p["label"]}

        return app

    def view(self) -> dict:
        """Only what the phone's screen needs. No VIN, no folder, no file names."""
        s = self.studio.session
        if s is None:
            return {"open": False}
        taps = self.studio.taps_now()
        states = s.states(taps)
        have = {p["slot"] for p in s.data["photos"]}
        tests = [{"id": t["id"], "title": t["title"], "start": t.get("start", ""), "safety": t.get("safety", ""), "drive": bool(t.get("drive")),
                  "state": states.get(t["id"], {}).get("state", "todo")} for g in s.plan() for t in g["tests"] if t["in_set"]]
        return {"open": True, "title": s.title(), "recording": bool(self.studio.recs), "progress": s.progress(taps),
                "test": self.studio.runner.status(), "last": self.studio.last, "tests": tests,
                "slots": [{"key": k, "label": label, "have": k in have} for k, label, _, _ in
                          catalogue.for_vehicle(catalogue.PHOTOS, s.capabilities())], "reasons": list(SKIP_REASONS)}


def page_path(web_dir: str) -> str:
    return os.path.join(web_dir, "phone.html")
