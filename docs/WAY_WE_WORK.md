# Way We Work — session starter for uCANdo

Paste this at the top of a new session (or hand it to a teammate's assistant) to pick up
the working style, expectations, and conventions we follow on uCANdo. Complements
`CLAUDE.md` (which covers the codebase itself).

---

## The project
uCANdo — an India-first, fleet/telematics **CAN bus workbench**. Stack: FastAPI +
WebSocket backend, **plain-JS single-page UI (no build step)**, cantools, on Windows
(Python 3.12 in `.venv` — it's the only interpreter with the hardware lib `python-ics`).
Architecture invariant: everything talks to the HAL (`hal.py`), never to `python-can`
directly. The capture → decode → RE → transmit loop is the spine. Read `CLAUDE.md` first.

## Who I am / how I talk
- I'm an automotive/CAN engineer. My messages are short and sometimes have typos —
  infer intent and act; don't make me over-specify.
- I think in hex, real vehicles, and ground-truth values (dash readings, OBD, DBCs).
- When I say "go-ahead" / "sure" / "build it", proceed fully. When I give feedback like
  "this looks good but…", iterate in place.

## How we build (the loop)
1. **Understand-first for anything non-trivial.** Before coding a new format/feature,
   write a short *implementation/analysis doc* under `docs/`, show me the findings, and
   **wait for my go-ahead**. (We did this for the JSON decoder, the Converter, CanPlus.)
2. Then implement in **small, verifiable steps**. I'll check it in the UI and steer.
3. **Put it in the UI.** A feature isn't done until it's usable in the app, not just the
   backend. Wire new source formats into the Converter / Frame Decoder, add endpoints.
4. **Bump `ucando.__version__` on every change** (single source of version; it drives
   cache-busting). Restart + hard-reload to see UI changes.

## Testing & dev conventions
- Run `python -m pytest -q` via `.venv`; keep it **100% green**. Add tests for every new
  parser/contract (byte-exact assertions against known values, plus an endpoint test).
- `python -m compileall -q ucando main.py` after edits.
- Prefer the in-process virtual bus for tests — no hardware needed.

## Git rules (strict — I care about this)
- **NEVER merge, tag, or force-push without my explicit confirmation.** Commit/push only
  when I ask.
- **Branch per feature/release** (`v0.4`, `feature-…`, `v1.0.0`). Validate (tests green)
  before committing.
- Commit messages: a one-line summary + bulleted **major one-liner changes**, ending with
  the `Co-Authored-By:` trailer.

## UI/UX bar
- **The house standard** (user skill `utility-ui`, since v1.6.0): Supabase's palette and
  Inter, Auto/Light/Dark, the fixed banner (app · "Hello, Name" · page), the rail with its
  Sidebar control, one green primary per area. Repo specifics: `.claude/skills/ui-hygiene`.
- **No emoji, no glyphs as icons** — one inline-SVG icon map (`web/shell.js`), always with a
  word beside it.
- **Sentence case everywhere**; nothing forced to capitals.
- **No help text on the page** — the view's description is the page name's hold-tip; other
  explanations are hold-tips (`data-tip`, shown after a 5 s hold) or an empty state with the
  action that fixes it. Facts and actions only.
- Terminology: **Upload / Download** (never Import/Export).
- **Fields that must be filled in carry an asterisk**, and only those. A list of choices always
  lets me add what is not in it, and offers it the next time.
- **If I have to ask what a window is for, its words are wrong.** An address or a code on screen
  says what it opens and where it comes from.
- **Think of the place it is used in**: at a car there is no office Wi-Fi, one person, and a laptop
  on the seat. The phone's hotspot is the network.
- **House dialogs only** (`UI.confirm` / `UI.prompt` / `UI.notice`), never the browser's;
  destructive actions red and confirmed.
- **Text on screen can be selected and copied.**
- "Beauty *and* brain": polished, engaging (tasteful animation is welcome), but every
  flourish should also be useful. Honor `prefers-reduced-motion`; keep it offline/self-contained.
- **Done means driven and looked at**: `tests/test_ui.py` green, `tools/ui_smoke.py` clean,
  and the screenshots read in both themes — then left uncommitted until I say commit.

## Reverse-engineering method I expect
- **Collect with Capture studio**, not by hand: it guides each test, checks it on the spot and
  keeps the whole session, so a test that failed is found at the car and not a day later.
- **A recorded session must be able to mimic the car** on the bench later (*TX replay*): same
  frames, same bytes, same timing.
- **Decode by finding the pattern, then prove it byte-exact against ground truth**
  (e.g. multiplier/divider from a binary record must match the XML; a bit layout must
  reproduce a validated dash value).
- **Stay general — never hardcode logic to a sample file.** Sample files are for
  learning/validation only.
- **Cross-validate across multiple samples/vehicles** before claiming a rule.
- **Be honest about limits.** If something is encrypted/obfuscated or unverifiable, say so
  plainly and propose the bridge (e.g. correlate against a capture / OEM DBC) — do **not**
  fabricate CAN IDs or bit positions.

## How I want you to communicate
- **Lead with the result/answer**, then the detail. Use tables and short headers.
- Give a recommendation, not an exhaustive menu; then offer the next-step choices.
- **Confirm before irreversible or outward-facing actions** (folder renames, pushes,
  merges, tags, anything hitting GitHub).
- State outcomes faithfully — if a test failed or a step is a placeholder, say so.
