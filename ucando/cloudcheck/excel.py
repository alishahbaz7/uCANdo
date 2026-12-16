"""A cloud check as a workbook: findings first, then the rows behind them."""

from __future__ import annotations

import io

from .check import CloudCheck, id_hex, pad

_LEVEL = {"bad": ("Wrong", "FBD5D5"), "warn": ("Check", "FDF0CE"), "info": ("Note", None),
          "ok": ("OK", "DDF3E4")}


def workbook(check: CloudCheck) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    bold, mono = Font(bold=True), Font(name="Consolas")
    fills = {c: PatternFill("solid", fgColor=c) for c in ("FBD5D5", "FDF0CE", "DDF3E4", "EDEFEE")}
    wb = Workbook()
    wb.remove(wb.active)

    def sheet(title, head, widths):
        ws = wb.create_sheet(title)
        ws.append(head)
        for c in ws[1]:
            c.font, c.fill = bold, fills["EDEFEE"]
        for i, w in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(i)].width = w
        ws.freeze_panes = "A2"
        return ws

    def finish(ws):
        ws.auto_filter.ref = ws.dimensions

    def tint(ws, colour):
        for c in ws[ws.max_row]:
            c.fill = fills[colour]

    s = check.summary()
    ws = sheet("Findings", ["Result", "Area", "Finding"], [12, 14, 130])
    for f in s["findings"]:
        word, colour = _LEVEL[f["level"]]
        ws.append([word, f["area"], f["text"]])
        ws.cell(ws.max_row, 3).alignment = Alignment(wrap_text=True, vertical="top")
        if colour:
            ws.cell(ws.max_row, 1).fill = fills[colour]
    finish(ws)
    ws.append([])
    for label, value in (
            ("Cloud log", (s["log"] or {}).get("name")),
            ("From", (s["log"] or {}).get("from")), ("To", (s["log"] or {}).get("to")),
            ("Definition", (s["definition"] or {}).get("name")),
            ("Reference", ", ".join(r["name"] for r in s["references"]))):
        ws.append([label, "", value or "—"])

    cmp_ = check.compare()
    ws = sheet("Packets", ["#", "Number", "Logged at", "Sent at", "Delay (s)", "IMEI", "Type", "Alert",
                           "Live or history", "GPS fix", "Speed (km/h)", "Ignition", "Main voltage (V)",
                           "CAN frames", "Checksum", "Bytes", "Raw packet"],
               [6, 9, 20, 20, 10, 18, 7, 30, 14, 9, 12, 10, 15, 11, 10, 12, 120])
    for row, p in zip(check.packets(limit=10 ** 9)["rows"], check.log.packets if check.log else []):
        ws.append([row["n"], row["number"], row["time"], row["sent"], row["delay"], row["imei"], row["type"],
                   row["alert"], "History" if row["history"] else "Live", "Yes" if row["fix"] else "No",
                   _number(row["speed"]), row["ignition"], _number(row["main_v"]), row["can"],
                   "OK" if row["crc"] else "Wrong",
                   "" if row["match"] is None else "Same" if row["match"] else "Differs", p.raw])
        if not row["crc"] or row["match"] is False or row["problem"]:
            tint(ws, "FBD5D5")
    finish(ws)

    sigs = check.signals()
    if sigs:
        ws = sheet("Signals", ["CAN ID", "Field name", "Title", "Unit", "Last", "Lowest", "Highest",
                               "Different values", "Changes", "Reports", "Outside the range", "State"],
                   [10, 26, 30, 9, 14, 14, 14, 16, 10, 10, 17, 16])
        for r in sigs:
            ws.append([r["id_hex"], r["name"], r["title"], r["unit"], _number(r["last"]), _number(r["min"]),
                       _number(r["max"]), r["values"], r["changes"], r["samples"], r["outside"],
                       {"none": "No data", "outside": "Outside range", "ok": "Reported"}[r["state"]]])
            if r["state"] != "ok":
                tint(ws, "FBD5D5" if r["state"] == "none" else "FDF0CE")
        finish(ws)

    # The Matrix view, a sheet each way: a row per packet, what it carried across. Columns the
    # cloud never had are in the Signals sheet; here they would only be empty.
    for title, mode in (("Values", "values"), ("Bytes", "bytes")) if check.log else ():
        if mode == "values" and not check.definition:
            continue
        mx = check.matrix(mode, limit=10 ** 9)
        cols = [(g, c) for g in mx["groups"] for c in g["cols"]]
        live = [i for i, (g, _) in enumerate(cols) if g["samples"]]
        heads = [cols[i][0]["id_hex"] if cols[i][1].get("bytes") else
                 f"{cols[i][1]['name']} ({cols[i][1]['unit']})" if cols[i][1]["unit"] else cols[i][1]["name"]
                 for i in live]
        ws = sheet(title, ["#", "Number", "Logged at"] + heads,
                   [6, 9, 20] + [26 if cols[i][1].get("bytes") else 18 for i in live])
        ws.freeze_panes = "D2"
        for row in mx["rows"]:
            cells = [row["cells"][i] if row["cells"] else None for i in live]
            ws.append([row["n"], row["number"], row["time"]] + [
                None if c is None else _spaced(c[0]) if cols[i][1].get("bytes") else _number(c[0])
                for i, c in zip(live, cells)])
            for at, (i, c) in enumerate(zip(live, cells), start=4):
                if c and cols[i][1].get("bytes"):
                    ws.cell(ws.max_row, at).font = mono
                if c and (c[1] or c[2]):
                    ws.cell(ws.max_row, at).fill = fills["FDF0CE" if c[2] else "DDF3E4"]
        finish(ws)

    if check.log:
        ws = sheet("CAN frames", ["#", "Number", "Logged at", "CAN ID", "Payload", "Bytes"],
                   [6, 9, 20, 10, 26, 18])
        pool = {}
        for r in check.references:
            for fid, pays in r.by_id.items():
                pool.setdefault(fid, set()).update(pays)
        for p, row in zip(check.log.packets, check.packets(limit=10 ** 9)["rows"]):
            for fid, data in p.can:
                state = ("" if cmp_ is None else "Not in reference" if fid not in pool
                         else "Same" if pad(data) in pool[fid] else "Differs")
                ws.append([p.n, p.number, row["time"], id_hex(fid), data.hex(" ").upper(), state])
                ws.cell(ws.max_row, 5).font = mono
                if state == "Differs":
                    tint(ws, "FBD5D5")
        finish(ws)

    if cmp_:
        ws = sheet("Compare", ["CAN ID", "Frames at the cloud", "Same", "Differ", "Frames on the bus",
                               "State", "Signals"], [10, 20, 10, 10, 18, 18, 80])
        for i in cmp_["ids"]:
            ws.append([i["id_hex"], i["frames"], i["same"], i["differ"], i["sent"],
                       {"absent": "Not in reference", "unreported": "Not reported", "differs": "Differs",
                        "same": "Same"}[i["state"]], ", ".join(i["signals"])])
            if i["state"] == "differs":
                tint(ws, "FBD5D5")
        finish(ws)
        if cmp_["rows"]:
            ws = sheet("Differences", ["#", "Number", "Logged at", "CAN ID", "Cloud", "Nearest on the bus",
                                       "Bytes that differ", "Signals that differ"],
                       [6, 9, 20, 10, 26, 26, 18, 80])
            for r in cmp_["rows"]:
                ws.append([r["n"], r["number"], r["time"], r["id_hex"], _spaced(r["cloud"]), _spaced(r["bus"]),
                           ", ".join(map(str, r["bytes"])),
                           "; ".join(f"{x['name']}: {x['cloud']} (bus {x['bus']})" for x in r["signals"])])
            finish(ws)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _spaced(h: str) -> str:
    return " ".join(h[i:i + 2] for i in range(0, len(h), 2))


def _number(text):
    """A number where the text is one, so Excel can sort and chart it."""
    try:
        return float(text) if "." in str(text) else int(text)
    except (TypeError, ValueError):
        return text or None
