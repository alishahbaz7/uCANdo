"""The session as something to read: one page for a browser, one workbook for Excel.

Both are written into the session folder, so they travel with it. The page links to the photos
beside it and needs nothing else: no tool, no internet.
"""

from __future__ import annotations

import io
from html import escape

from . import catalogue, findings
from .session import STATE_LABEL, Session, clock_text

FIELDS = (("make", "Make"), ("model", "Model"), ("variant", "Variant"), ("year", "Model year"), ("fuel", "Fuel"),
          ("body", "Body"), ("gearbox", "Gearbox"), ("gears", "Gears"), ("key", "Key"), ("engine", "Engine or motor"),
          ("battery_kwh", "Battery capacity (kWh)"), ("vin", "VIN"), ("registration", "Registration"),
          ("drive_modes", "Drive modes"), ("telematics", "Telematics unit"), ("wiring", "Added wiring and devices"))
PEOPLE = (("person", "Recorded by"), ("place", "Place"), ("customer", "For"), ("purpose", "Purpose"), ("note", "Note"))
_TABLES = {"fuel": catalogue.FUELS, "body": catalogue.BODIES, "gearbox": catalogue.GEARBOXES, "key": catalogue.KEYS}


def facts(s: Session) -> list[tuple[str, str]]:
    out = []
    for key, label in FIELDS:
        v = s.vehicle.get(key)
        if v:
            out.append((label, _TABLES[key].get(v, (v,))[0] if key in _TABLES else str(v)))
    for key, label in PEOPLE:
        if s.data["session"].get(key):
            out.append((label, str(s.data["session"][key])))
    out.append(("Started", clock_text(s.data["created"], "%d %b %Y, %H:%M")))
    return out


def where(a: dict) -> str:
    if not a:
        return ""
    if a["length"] == 1:
        return f"0x{a['id_hex']} byte {a['byte']} bit {a['bit']}"
    if a["length"] % 8 == 0 and a["bit"] == 7:
        last = a["byte"] + a["length"] // 8 - 1
        order = ", low byte first" if a.get("order") == "little_endian" and a["length"] > 8 else ""
        return f"0x{a['id_hex']} byte {a['byte']}" + (f" to {last}" if last > a["byte"] else "") + order
    return f"0x{a['id_hex']} byte {a['byte']} bit {a['bit']}, {a['length']} bits"


def meaning(a: dict) -> str:
    if a.get("kind") in ("switch", "states") and a.get("values"):
        return ", ".join(f"{k} = {v}" for k, v in a["values"].items())
    if a.get("kind") in ("level", "reading", "follows") and a.get("scale"):
        return f"× {a['scale']:g}" + (f" {a['offset']:+g}" if a.get("offset") else "") + (f" {a['unit']}" if a.get("unit") else "")
    return ""


def tests(s: Session) -> list[dict]:
    rows = []
    for a in s.data["tests"]:
        rows.append({"n": a["n"], "title": a["title"], "time": clock_text(a.get("t0"), "%H:%M:%S"),
                     "seconds": round((a.get("t1") or 0) - (a.get("t0") or 0)) if a.get("t0") else "",
                     "state": "Replaced" if a.get("replaced") else STATE_LABEL.get(a["state"], a["state"]),
                     "raw": "replaced" if a.get("replaced") else a["state"],
                     "text": a.get("reason") or a.get("text", ""), "note": a.get("note", ""),
                     "taps": ", ".join(s.tap_name(t) for t in a.get("taps", [])),
                     "files": [f"tests/{s.tap_folder(t)}/{f}" for t, f in (a.get("files") or {}).items()]})
    return rows


_CSS = """
:root{--bg:#fff;--fg:#1c1f1e;--dim:#5d6663;--line:#dfe4e2;--soft:#f5f7f6;--ok:#1f7a4d;--warn:#8a5a00;--bad:#b3261e}
@media(prefers-color-scheme:dark){:root{--bg:#121413;--fg:#e8ecea;--dim:#98a29e;--line:#2c3230;--soft:#1a1d1c;--ok:#5fd09a;--warn:#e6b450;--bad:#ff8a80}}
*{box-sizing:border-box}body{margin:0 auto;max-width:1100px;padding:32px 24px 64px;background:var(--bg);color:var(--fg);font:15px/1.5 "Segoe UI",system-ui,sans-serif}
h1{font-size:26px;margin:0 0 4px}h2{font-size:18px;margin:36px 0 10px}p{margin:0 0 8px}.dim{color:var(--dim)}
.wrap{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:14px}th,td{text-align:left;padding:7px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{background:var(--soft);font-weight:600}dl{display:grid;grid-template-columns:max-content 1fr;gap:4px 20px;margin:0}dt{color:var(--dim)}dd{margin:0}
code{font:13px Consolas,monospace}.ok{color:var(--ok)}.warn{color:var(--warn)}.bad{color:var(--bad)}
.photos{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:14px}.photos figure{margin:0}.photos img{width:100%;height:180px;object-fit:cover;border:1px solid var(--line);border-radius:6px;background:var(--soft)}
figcaption{font-size:13px;color:var(--dim)}ul{margin:0;padding-left:20px}
@media print{h2{break-after:avoid}figure,tr{break-inside:avoid}}
"""
_TONE = {"done": "ok", "kept": "ok", "recorded": "ok", "check": "warn", "nochange": "warn", "stopped": "dim",
         "replaced": "dim", "skipped": "dim", "absent": "dim"}


def _table(head: list[str], rows: list[list[str]]) -> str:
    if not rows:
        return '<p class="dim">Nothing recorded.</p>'
    return ('<div class="wrap"><table><thead><tr>' + "".join(f"<th>{escape(h)}</th>" for h in head) + "</tr></thead><tbody>"
            + "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows) + "</tbody></table></div>")


def html(s: Session, profile: dict | None = None) -> str:
    e = lambda v: escape(str(v if v is not None else ""))
    d = s.data
    taps = [t["id"] for t in d["taps"]]
    found = findings.collect(s, profile)
    prog = s.progress([])
    out = ['<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">',
           f"<title>{e(s.title())} session report</title><style>{_CSS}</style></head><body>",
           f"<h1>{e(s.title())}</h1><p class=\"dim\">Capture session {e(s.id)}, {e(clock_text(d['created'], '%d %b %Y, %H:%M'))}. "
           f"{prog['done']} of {prog['all']} tests done, {prog['check']} to check, {prog['skipped']} skipped.</p>"]
    left = (d.get("shared") or {}).get("left_out")
    if left:
        out.append("<p><b>Left out of this copy:</b> " + e("; ".join(left)) + ".</p>")
    out.append("<h2>Vehicle</h2><dl>" + "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in facts(s)) + "</dl>")
    out.append("<h2>Connections</h2>" + _table(
        ["Connection", "Where", "Pins and wires", "Adapter", "Bitrate", "Listen-only", "Bus check", "IDs"],
        [[e(t["name"]), e(t.get("place")), e(t.get("pins")), e(t.get("adapter")),
          e(f"{t['bitrate'] // 1000} kbit/s" if t.get("bitrate") else ""), "Yes" if t.get("listen_only") else "No" if "listen_only" in t else "",
          e((t.get("check") or {}).get("verdict")), str(len(t.get("ids") or [])) ] for t in d["taps"]]))
    out.append("<h2>What was found</h2>" + _table(
        ["Grade", "Name", "Where", "Meaning", "From", "Why"],
        [[e(f["grade"]), e(f["name"]) + (f"<br><span class='dim'>Known as {e(f['known'])}</span>" if f["known"] else ""),
          f"<code>{e(where(f['answer']))}</code>", e(meaning(f["answer"])), e(f["title"]), e(f["why"])]
         for f in found if not f["out"]])
        + '<p class="dim">A: confirmed by two cluster readings or by the car\'s own OBD answers. B: one guided test, exactly as asked. '
          'C: seen, with something off. A test names what was done, so a side effect of it can carry the same name.</p>')
    out.append("<h2>Tests</h2>" + _table(
        ["No.", "Time", "Test", "Result", "Details", "Connection", "File"],
        [[str(t["n"]), e(t["time"]), e(t["title"]), f'<span class="{_TONE.get(t["raw"], "")}">{e(t["state"])}</span>',
          e(" ".join(x for x in (t["text"], t["note"]) if x)), e(t["taps"]), "<br>".join(f"<code>{e(f)}</code>" for f in t["files"])]
         for t in tests(s)]))
    out.append("<h2>Readings</h2>" + _table(
        ["Time", "What", "Value", "Read from", "Note"],
        [[e(clock_text(r["t"], "%H:%M:%S")), e(v["label"]), e(f"{v['value']} {v['unit']}"), e(r.get("source")), e(r.get("note"))]
         for r in d["readings"] for v in r["values"]]))
    asked = [a for a in d["tests"] if a.get("asked_values") and not a.get("replaced")]
    for a in asked[-1:]:
        x = a["asked_values"]
        rows = [[e(v["name"]), e(f"{v['value']:g} {v['unit']}")] for v in x.get("values", [])]
        rows += [["Trouble code", e(f"{c['code']}, {c['what'].lower()}")] for c in x.get("codes", [])]
        out.append("<h2>Answers of the car</h2>" + _table(["What", "Value"], rows))
    if d["photos"]:
        out.append('<h2>Photos</h2><div class="photos">')
        for p in d["photos"]:
            src = "photos/" + p["file"].replace("%", "%25").replace("#", "%23").replace("?", "%3F")
            img = (f'<a href="{e(src)}"><img loading="lazy" src="{e(src)}" alt="{e(p["label"])}"></a>'
                   if not p["file"].lower().endswith("heic") else f'<a href="{e(src)}">Open photo</a>')
            out.append(f'<figure>{img}<figcaption>{e(p["label"])}, {e(clock_text(p["t"], "%H:%M:%S"))}{" - " + e(p["note"]) if p.get("note") else ""}</figcaption></figure>')
        out.append("</div>")
    miss = s.missing(taps[:1])
    if miss:
        out.append("<h2>Still missing</h2><ul>" + "".join(f"<li>{e(m['text'])}</li>" for m in miss) + "</ul>")
    out.append("<h2>Recording</h2>" + _table(
        ["Connection", "File", "From", "To", "Frames"],
        [[e(s.tap_name(p["tap"])), f"<code>{e(p['file'])}</code>", e(clock_text(p["t0"], "%H:%M:%S")), e(clock_text(p["t1"], "%H:%M:%S")),
          f"{p['frames']:,}".replace(",", " ")] for p in d["parts"]]))
    out.append(f'<p class="dim">Made by {e(d.get("app", "uCANdo"))}.</p></body></html>')
    return "".join(out)


def workbook(s: Session, profile: dict | None = None) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    head_fill = PatternFill("solid", fgColor="EDEFEE")
    tones = {"ok": PatternFill("solid", fgColor="DDF3E4"), "warn": PatternFill("solid", fgColor="FDF0CE")}
    wb = Workbook()
    wb.remove(wb.active)

    def sheet(title, head, widths):
        ws = wb.create_sheet(title)
        ws.append(head)
        for i, w in enumerate(widths, start=1):
            ws.cell(1, i).font, ws.cell(1, i).fill = Font(bold=True), head_fill
            ws.column_dimensions[get_column_letter(i)].width = w
        ws.freeze_panes = "A2"
        return ws

    def row(ws, cells):
        ws.append([("'" + c if isinstance(c, str) and c[:1] in "=+-@" else c) for c in cells])      # text, never a formula
        for c in ws[ws.max_row]:
            c.alignment = Alignment(wrap_text=True, vertical="top")

    ws = sheet("Vehicle", ["What", "Value"], [28, 60])
    for k, v in facts(s):
        row(ws, [k, v])
    for t in s.data["taps"]:
        row(ws, [f"Connection: {t['name']}", ", ".join(x for x in (t.get("place"), t.get("pins"), t.get("adapter"),
            f"{t['bitrate'] // 1000} kbit/s" if t.get("bitrate") else "", (t.get("check") or {}).get("verdict")) if x)])
    ws = sheet("Findings", ["Grade", "Name", "Known as", "CAN ID", "Start bit", "Length", "Where", "Meaning", "From", "Why", "Connection"],
               [8, 26, 24, 12, 10, 9, 30, 34, 28, 60, 18])
    for f in findings.collect(s, profile):
        if not f["out"]:
            a = f["answer"]
            row(ws, [f["grade"], f["name"], f["known"], "0x" + a["id_hex"], a["start"], a["length"], where(a), meaning(a),
                     f["title"], f["why"], s.tap_name(f["tap"])])
    ws.auto_filter.ref = ws.dimensions
    ws = sheet("Tests", ["No.", "Time", "Seconds", "Test", "Result", "Details", "Note", "Connection", "File"],
               [6, 10, 9, 34, 20, 44, 30, 18, 60])
    for t in tests(s):
        row(ws, [t["n"], t["time"], t["seconds"], t["title"], t["state"], t["text"], t["note"], t["taps"], "\n".join(t["files"])])
        tone = tones.get(_TONE.get(t["raw"], ""))
        if tone:
            ws.cell(ws.max_row, 5).fill = tone
    ws.auto_filter.ref = ws.dimensions
    ws = sheet("Readings", ["Time", "What", "Value", "Unit", "Read from", "Note"], [20, 28, 14, 9, 20, 40])
    for r in s.data["readings"]:
        for v in r["values"]:
            try:
                num = float(v["value"])
                num = int(num) if num == int(num) and "." not in str(v["value"]) else num
            except (TypeError, ValueError):
                num = v["value"]
            row(ws, [clock_text(r["t"]), v["label"], num, v["unit"], r.get("source", ""), r.get("note", "")])
    ws = sheet("Photos", ["Time", "What", "File", "Taken, by the camera", "Note"], [20, 30, 50, 22, 40])
    for p in s.data["photos"]:
        row(ws, [clock_text(p["t"]), p["label"], "photos/" + p["file"], p.get("taken", ""), p.get("note", "")])
    ws = sheet("Recording", ["Connection", "File", "From", "To", "Frames"], [22, 34, 22, 22, 12])
    for p in s.data["parts"]:
        row(ws, [s.tap_name(p["tap"]), p["file"], clock_text(p["t0"]), clock_text(p["t1"]), p["frames"]])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def write(s: Session, profile: dict | None = None) -> None:
    """Both, into the session folder. A workbook that is open in Excel is left as it is."""
    for name, data in (("Session report.html", html(s, profile).encode("utf-8")), ("Session report.xlsx", workbook(s, profile))):
        try:
            with open(s.path(name), "wb") as f:
                f.write(data)
        except PermissionError:
            pass
