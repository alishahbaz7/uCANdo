# Changelog

Each release's section is what a running copy shows when it offers that version (the update
offer's notes), so write it for the person using uCANdo. Older history: README → Release history.

## [1.7.0] — not released yet

### New
- **Cloud check.** Upload the platform's raw log (CSV) and see what the device really reported:
  each packet with its CAN data and values, missing, repeated or late packets, wrong checksums.
  Add a signal definition (JSON or DBC) to see which signals never reach the cloud, and a CAN log,
  or what TX replay sent, to compare every reported frame with the bus byte for byte. *Download
  Excel* has it all, a sheet each.
- **Cloud check: Matrix.** Every packet a row and its CAN data across, as *Values* or as *Bytes*,
  with what changed since the packet before lit. Show only what is reported or only what changes,
  search for a signal or an ID, and click a row for the whole packet.
- **Signal viewer: Tiles and Bytes, as in TX replay.** *Tiles* shows every signal on the bus, with
  nothing to tick; *Bytes* shows every CAN ID's payload and one ID's bits as a matrix. Pinned
  signals come first in every view. Both work live and at any point of an uploaded log; *Table*
  and *Chart* are still there.
- **Converter: check, view and compare a Signature JSON.** *Checks* lists what is wrong and what
  the download will hold instead, down to the line of a typing error. *JSON* shows the file as it
  will be downloaded with each change marked. *Compare* puts a second JSON, DBC or CSV beside it.
- **Merge two definitions.** In *Compare*, *Add* a signal from the second file, *Replace* one with
  the second file's, or *Delete* it; *Merge* does it for many at once. *Undo* takes back each step.
  The same frame under another CAN ID (903 in one file, 0x12A in the other) is recognised.
- **Repair a JSON that does not open.** Every mistake is listed with its line (missing or extra
  commas, brackets and quotes, one file pasted into another, a CAN ID written twice), and *Repair*
  corrects them all. It never invents a value: what only you can decide, it asks you to.
- **Field names from your platform.** Upload the platform's header list once (*Converter → Field
  names*) and every JSON takes its names from it.

### Changed
- **JSON offsets have no sign, and are subtracted**, as the cloud does it: a DBC offset of -40 is
  written as 40. JSON files with an offset now read the same here as on the cloud, so a value that
  showed 80 °C too high in the Frame decoder is now right.
- Values show every decimal their scale has: a cell voltage reads 3.324 V, not 3.32 V.
- JSON field names start with a small letter and have no spaces, unless the platform's header list
  spells them another way.

### Fixed
- **Signal viewer: signals with text values (Open / Closed, Ready, Unbuckled) showed "—"** as if the
  car did not send them. They now show their text in every view and in the downloads, and
  automation rules can use them.
- The time since connecting was wrong with a PCAN.

## [1.6.0] — 2026-11-26

### New
- **Updates itself.** Pin `uCANdo.exe` (the launcher) once: each start checks for a newer version,
  offers it with these notes, and *Update* installs it beside this one and restarts into it. Your
  data stays where it is. Hold Shift while starting `uCANdo.exe` to start an earlier version.
- **A new look.** Auto / Light / Dark theme, a resizable side rail, and uCANdo in its own window
  with its own taskbar button. *Settings → Views* hides any view you do not use.
- **TX replay, faster to set up.** Upload several logs at once as a playlist, see which file is
  being sent, and replay PCAN-View `.trc` files as well as Vehicle Spy and `.asc` logs.
- **Transmit signal: Tiles or Bytes.** Every transmitted signal as a tile, as the device's cloud
  panel shows it (pin the ones your cloud shows), or every transmitted ID byte by byte with the
  changed bytes lit.
- **TX rides out a lost bus.** Unplug the device under test, or let the bus go bus-off, and
  playback waits for the bus, resets the adapter and carries on by itself. Only *Stop* ends the
  wait. The bus chip shows the adapter's error state.
- **Your name, once.** The first start asks your name, to greet you. *Settings → Usage
  reporting* shows what is shared: never CAN data, logs, DBCs or VINs.

### Fixed
- Closing uCANdo's console window now ends its usage session properly.
