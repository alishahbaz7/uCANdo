"""Walks Capture studio from an empty folder to a shared zip, through its own buttons.

    .\\.venv\\Scripts\\python.exe tools\\studio_walk.py [--port 8792] [--short]

A private uCANdo (tools/shoot.py) with the virtual adapter: its practice car (ucando/capture/practice.py)
follows the prompts, so the tests really find something. Every step is a screenshot, ``st-*.png`` in
%TEMP%\\ucando-shoot\\shots. Passing means nothing threw and the results are right; look at the pictures
for the rest. About eight minutes, because a test takes as long as it takes: ``--short`` runs one.
"""
from __future__ import annotations

import argparse
import sys
import time

from shoot import WORK, Session

STAGE = "document.querySelector('#stStage').innerText"


def fill(s: Session, root: str, values: dict) -> None:
    for k, v in values.items():
        s.js(f"{{const n=document.querySelector('{root} [data-f=\"{k}\"]'); n.value={v!r}; n.dispatchEvent(new Event('change',{{bubbles:true}}));}}")


def do(s: Session, what: str, inside: str = "#view-studio", settle: float = .6) -> None:
    s.click(f"{inside} [data-do=\"{what}\"]", settle)


def run_test(s: Session, test: str, timeout: int = 150) -> str:
    """Chooses a test in the list and runs it with the space bar, pressing Done whenever it is asked."""
    s.click(f'#stList [data-id="{test}"]')
    if s.js("document.querySelector('#stStage [data-do=start]') == null"):
        raise RuntimeError(f"{test}: no Start button: " + s.js(STAGE))
    s.click('#stStage [data-do="start"]', .8)
    if s.js("!!document.querySelector('dialog[open] [data-ok]')"):
        s.shot(f"st-safety-{test}")
        s.click("dialog[open] [data-ok]", .8)
    end, n, seen = time.time() + timeout, 0, set()
    while time.time() < end:
        r = s.api("/api/studio/live")
        if not r["test"]["running"]:
            break
        key = (r["test"].get("phase_kind"), r["test"].get("wait"))
        if key not in seen and r["test"].get("stage") == "run":
            seen.add(key)
            s.shot(f"st-run-{test}-{len(seen)}")
        if r["test"].get("wait") and r["test"]["elapsed"] > 2:
            time.sleep(1.0)
            s.key(" ", "Space", 32)
            n += 1
        time.sleep(.3)
    time.sleep(1.0)
    last = s.api("/api/studio/live")["last"]
    print(f"  {test}: {last['state']}: {last['text']}" + (f" ({n} times Done)" if n else ""))
    return last["state"]


def tab(s: Session, name: str, settle: float = .6) -> None:
    s.js(f"[...document.querySelectorAll('#stTabs .seg')].find(b=>b.dataset.v==={name!r}).click()")
    time.sleep(settle)


def phone(s: Session, bad: list[str]) -> None:
    """The page a phone opens, at a phone's size: a test and a photo from the tailgate."""
    url = s.api("/api/studio/phone")["urls"][0]
    s.cmd("Page.navigate", url="http://127.0.0.1:" + url.split(":")[2])
    s.size(390, 844)
    s.wait("!!document.querySelector('#tests .list')", 10, "the phone shows the tests")
    s.shot("st-p1-phone-tests", full=True)
    s.click('#tests .list [data-id="low_beam"]' if s.js("!!document.querySelector('#tests .list [data-id=low_beam]')")
            else '#tests .list [data-id="parking_brake"]')
    s.shot("st-p2-phone-chosen")
    s.click('#tests [data-do="start"]', 12)
    s.shot("st-p3-phone-running")
    s.wait("!!document.querySelector('#tests [data-do=start]')", 90, "the phone's test ends")
    s.shot("st-p4-phone-after")
    last = s.api("/api/studio/live")["last"]
    print(f"  from the phone, {last['title']}: {last['state']}: {last['text']}")
    if last["state"] != "done":
        bad.append("phone: " + last["test"])
    s.click("#tabPhotos")
    s.upload('#slots [data-slot="rear"]', WORK / "shots" / "st-05-recording.png", 2)
    s.shot("st-p5-phone-photos")
    if not any(p["slot"] == "rear" for p in s.api("/api/studio/state")["photos"]):
        bad.append("phone: photo")
    s.size(1440, 900)
    s.open("/")
    s.view("studio", 1.5)


def asking(s: Session, bad: list[str]) -> None:
    """A test of one's own, and the questions to the car."""
    tab(s, "tests")
    do(s, "own")
    s.js("{document.querySelector('#stOwnTitle').value='Cup holder';document.querySelector('#stOwnCycles').value='2';}")
    s.shot("st-a1-own")
    s.click("#stOwnForm [type=submit]", 1)
    if not s.js("!!document.querySelector('#stList [data-id=own_cup_holder]')"):
        bad.append("own test is not in the list")
    tab(s, "connection")
    s.click("#stAsk .ui-switch", .6)
    s.shot("st-a2-allow")
    s.click("dialog[open] [data-ok]", 1)
    tab(s, "tests")
    s.click('#stSets .seg[data-v="standard"]', 1)
    for t in ("obd_snapshot", "obd_compare"):
        if run_test(s, t) != "recorded":
            bad.append(t)
        time.sleep(4)
        s.shot(f"st-a3-{t}")
    tab(s, "review", 2)
    s.shot("st-a4-review", full=True)


def compare(s: Session, bad: list[str]) -> None:
    """The same car again, and the two beside each other."""
    first = s.api("/api/studio/sessions")["sessions"][0]["id"]
    s.api("/api/studio/create", {"vehicle": {**s.api("/api/studio/vehicle-of", {"id": first})["vehicle"]}, "people": {}})
    s.open("/")
    s.view("studio", 1.5)
    tab(s, "vehicle")
    s.shot("st-c1-known")
    do(s, "compare-known", settle=1.2)
    s.shot("st-c2-compare")
    if "IDs in both" not in s.js("document.querySelector('#stCompareOut').innerText"):
        bad.append("compare")
    s.js("document.querySelector('#stCompareDlg').close()")
    s.api("/api/studio/close", {})


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=8792)
    p.add_argument("--short", action="store_true")
    p.add_argument("--tests", default="brake,door_driver,ignition", help="which tests to run on the page first")
    a = p.parse_args(argv)
    bad: list[str] = []
    with Session(port=a.port, home="home-studio", fresh_home=True) as s:
        s.open("/")
        s.js("UI.store.set('studio.voice','0')")
        s.open("/")
        s.view("studio")
        s.shot("st-01-empty")
        do(s, "new")
        fill(s, "#stNewForm", {"make": "Maruti Suzuki", "model": "Practice", "variant": "VXi", "year": "2025", "fuel": "petrol", "gearbox": "manual",
                               "key": "key", "registration": "DL 00 TEST", "place": "Workshop", "person": "Test person"})
        s.shot("st-02-new")
        do(s, "create", settle=1.5)
        s.wait("!document.querySelector('#stSession').hidden", 10, "the session opens")
        s.wait("document.querySelectorAll('#stConnForm [data-c=device] option').length>0", 20, "adapters are listed")
        s.shot("st-03-connection")
        s.js("{const d=document.querySelector('#stConnForm [data-c=device]'); d.value=[...d.options].find(o=>o.value.includes('virtual')).value;"
             "const n=document.querySelector('#stConnForm [data-c=name]'); n.value='OBD port';}")
        do(s, "connect", settle=2)
        s.shot("st-04-checking")
        s.wait("document.querySelector('.st-check').innerText.includes('Healthy')", 20, "the bus check says Healthy")
        s.shot("st-05-recording")
        tab(s, "tests", .6)
        s.shot("st-06-tests")
        for t in ["brake"] if a.short else [t for t in a.tests.split(",") if t]:
            if run_test(s, t) != "done":
                bad.append(t)
            s.shot(f"st-07-after-{t}")
        s.click('#stStage [data-do="skip"]')
        s.shot("st-08-skip-menu")
        s.click("#ui-menu-open .ui-menu-item")
        tab(s, "photos", .5)
        s.shot("st-09-photos")
        shot = WORK / "shots" / "st-05-recording.png"
        s.click('#stPhotos [data-id="front"]')
        s.upload("#stPhotoFile", shot)
        do(s, "read")
        s.js("document.querySelector('#stReadFields [data-r=odometer]').value='40241'")
        s.shot("st-10-reading")
        s.click("#stReadForm [type=submit]", 1)
        s.shot("st-11-photos-filled")
        s.click('#stPhotos [data-do="photo-open"]', 1)
        s.shot("st-12-photo")
        s.key("Escape")
        tab(s, "vehicle", .6)
        s.shot("st-13-vehicle")
        tab(s, "review", 1.5)
        s.shot("st-14-review", full=True)
        do(s, "phone", "#stHead", 1.5)
        s.shot("st-15-phone")
        s.js("document.querySelector('#stPhoneDlg').close()")
        if not a.short:
            phone(s, bad)
            asking(s, bad)
        s.theme("light")
        tab(s, "tests", .6)
        s.shot("st-16-tests-light")
        s.size(900, 900)
        time.sleep(.4)
        s.shot("st-17-tests-narrow")
        s.size(1440, 900)
        s.theme("dark")
        s.view("dashboard")
        s.shot("st-18-banner-chip")
        s.click("#studioChip", 1)
        do(s, "close", "#stHead", 1)
        s.click("dialog[open] [data-ok]", 3)
        s.wait("!document.querySelector('#stHome').hidden", 15, "back to the list")
        do(s, "share", "#stTable", .8)
        s.shot("st-19-share")
        s.click("#btnStShareGo", 3)
        s.wait("!document.querySelector('#stShareDone').hidden", 30, "the zip is made")
        s.shot("st-20-shared")
        s.js("document.querySelector('#stShareDlg').close()")
        time.sleep(.5)
        s.shot("st-21-list")
        if not a.short:
            compare(s, bad)
        s.collect_errors("end")
        errors = s.errors
    if errors:
        print("JavaScript errors:", *errors, sep="\n  ")
    if bad:
        print("These tests did not find their signal:", ", ".join(bad))
    if not errors and not bad:
        print("walked through, no JavaScript errors")
    return 1 if errors or bad else 0


if __name__ == "__main__":
    sys.exit(main())
