# Capture studio: plan

Status: **released in v1.8.0 (2026-12-16), all six phases in one release. Not yet used on a real car;
corrections go into v1.8.1.**
Proved on the virtual bus with the practice car (`ucando/capture/practice.py`), by
`tests/test_capture_*.py` and by `tools/studio_walk.py`, which clicks through all of it; the check
was also run on the August and December recordings.

Different from the plan below:
- The check asks for two *different* readings, or the car's own OBD answer, before it gives grade A.
- Sessions lie in `<folder>/<Make>/<Model>/<date> <fuel> <id>/`, with `_shared/` for the zips and
  `_removed/` for removed sessions (moved, never deleted).
- The candidates are in `session.json` and the reports; there is no separate `findings.json`.

Left for later: `.asc` and `.blf` download, opening a session in Auto-RE, moving `guided.py` and
`cli guided` to the new catalogue, a customer's own set of tests, listen-only on a neoVI (python-can
has no option for it), and the first field trial, which will show whether the hold times are right.

uCANdo collects a vehicle's logs by itself. It asks what the vehicle is, guides the person through
every test step by step, records, checks each test while they are still in the car, and leaves one
complete, labelled session folder that is ready for reverse engineering, replay and cloud checks.

## 1. What "best" means here

Four results to hold the feature to. Each can be tested.

1. **Anyone can run it.** A person who has never used a CAN tool completes the Quick set alone.
2. **No bad test leaves the car.** Every test is checked within seconds, and a wrong one is
   offered as Redo on the spot.
3. **Nothing is lost.** A pulled adapter, a closed laptop or a crash costs at most a second of data.
4. **The folder explains itself.** Someone who was not there can tell which car, which bus, what was
   done, when, and what the cluster showed.

## 2. What the field sessions taught

Each row cost time on a real vehicle in August or December 2026.

| What happened | What the tool does about it |
|---|---|
| A door test was recorded with the door open throughout; found out later | Confirms the start state, then compares start and end and counts the cycles |
| The person called five door openings; the bus shows four | Shows "4 of 5 seen" at once, with Redo |
| A pedal test began with the pedal already pressed | Every test starts and ends at rest; the check fails if it does not |
| Lamps were tested and are not on that bus | "No change seen" is a valid, recorded result, not a failure |
| Useful events happened *between* tests (auto re-lock after 30 s, speed lock, bus sleep) | One continuous recording; tests are cut out of it |
| The adapter was pulled while the car was still charging; a hard stop lost the last frames | Writes to disk continuously, notes the gap, resumes the same session |
| Two buses, one adapter, cables moved by hand: part of a file came from the other bus | Each connection point is its own "tap"; the tool notices when the IDs change |
| A bus looked broken because nothing on it acknowledged our listen-only adapter | A bus check names this case and says what to do |
| A "new" car was an earlier car | Compares the bus and the odometer with earlier sessions: "Same car as 14 Dec?" |
| Values read 0 or a default for up to 2 s after a wake-up | Marks every sleep and wake-up, so analysis skips those seconds |
| File start times were up to 2 s off, which made false gaps in replay | One clock for the whole session |
| Photos sent by chat lost the time they were taken | Photos are stamped by the session clock when they are added |
| Coolant could not be identified because the engine was always warm | Asks for the cold start first, because it can only be done once |
| Speed and odometer stayed unproven until a car was driven | A short drive with odometer readings is part of the Standard set |

## 3. Three changes to the original idea

**1. Record once, all the time; Start and Stop mark the test.** The screen still has Start, Stop,
Skip and Redo. Underneath, recording runs from the first minute to the last, and each test is cut
out as its own file. Redo keeps the earlier attempt (marked "replaced") instead of deleting it.

**2. Build the test list from what the car has, not one fixed list per fuel.** Common tests are
written once. Petrol, diesel, CNG, EV, hybrid and gearbox tests are added according to the vehicle
details. A petrol + CNG car gets both, plus the changeover. Today's `protocols/petrol.json`,
`diesel.json` and `ev.json` repeat the same body tests three times, and CNG is missing.

**3. 3 to 5 seconds per state instead of 10, with 10 seconds of rest first.** Ten seconds in each
state would make one door test almost two minutes. The check needs a steady start and several clear
changes, not long ones. The hold times are deliberately uneven (3, 5, 4, 3, 5 s): a bit that
follows an uneven pattern is the signal, while clocks and counters, which are regular, cannot.

| Test type | Rest before | Cycles | Hold | Rest after | Total |
|---|---|---|---|---|---|
| On / off (door, belt, brake, lamp) | 10 s | 5 | 3-5 s | 5 s | about 55 s |
| Slow (window, gear, AC) | 10 s | 3 | until "done" is tapped | 5 s | 1-2 min |
| Level (accelerator, rpm, speed) | 10 s | 3 | hold 5 s at each level | 5 s | 1-2 min |

## 4. The flow

```
Sessions ─▶ 1 Vehicle ─▶ 2 Connection ─▶ 3 Photos and readings ─▶ 4 Tests ─▶ 5 Review
 (list,      who is it     listen-only,     cluster, VIN plate,      guided     what is found,
  resume)                  bus check        tap point                           what is missing,
                                                                                download
```

A session can be closed and resumed at any point. Steps 1 and 3 can be filled in later; only make,
model and fuel are needed to start recording.

### Step 1: Vehicle

| Group | Fields |
|---|---|
| Needed to start | Make, model, fuel (Petrol, Diesel, CNG, Petrol + CNG, EV, Hybrid) |
| Identity | Variant, model year, VIN, registration number, odometer |
| Build | Gearbox (manual, AMT, automatic, CVT, single speed), key (keyless or key), engine or motor, battery capacity (EV) |
| Equipment | Sunroof, rear doors, power windows, cruise control, drive modes, telematics unit fitted: decides which tests are offered |
| Condition | Telematics unit connected or not, other devices on the bus, aftermarket wiring |
| Session | Person, place, date, purpose, what the customer needs, permission to send requests on the bus (yes or no) |

- **VIN:** the format is checked and the maker suggested from it. The model year is never read from
  the VIN, because some Indian makers do not follow that rule (`ucando/vin.py`). A VIN the car
  broadcasts is filled in by itself.
- **Known car:** if the bus matches an OEM profile or an earlier session, the tool says so and shows
  which signals are already known, so the person tests only what is missing.

### Step 2: Connection

- **Tap:** OBD port, behind the gateway, T-Box or other connector; the pins and wire colours; bus
  name; Y-cable or direct. A session can have several taps, each with its own recordings.
- **Listen-only by default.** uCANdo cannot do this today: it always opens the adapter in normal
  mode and acknowledges frames on the car's bus. It must be fixed first (Phase 1).
- **Bus check, 10 seconds:** bitrate, frames per second, number of IDs, errors. The answer is in
  words: "Healthy", "No traffic: the port may be behind a gateway", "Nothing acknowledges on this
  bus: connect the car's own unit through a Y-cable", "Wrong bitrate".

### Step 3: Photos and readings

| Photo | Needed |
|---|---|
| Front, rear, left, right | Yes |
| VIN plate | Yes |
| Cluster, ignition on, at the start and at the end | Yes |
| Tap point, connector pins and wire colours, adapter as connected | Yes |
| Infotainment | If fitted |
| Charge or energy screen, maker's app | EV |
| Fuse box, telematics unit label, anything else | Optional |

**Readings matter more than photos.** With each cluster photo the tool asks for the numbers on it:
odometer, speed, fuel or SOC, range, temperature, 12 V by meter. Photo, numbers and bus are stamped
with the same time. A typed odometer or SOC is what lifts a signal to grade A.

### Step 4: Tests

The screen shows one large instruction, a countdown, the cycle number, and the list of tests with
their state. A voice and a beep say the same words, so the person can watch the car instead of the
laptop. Space bar or the phone means "done".

**Buttons:** Start, Stop, Redo, Skip (asks why: not fitted, not possible now, not safe), Note, and
**Mark**, for anything unexpected worth a timestamp.

| State | Meaning |
|---|---|
| To do | Not started |
| Recording | Running now |
| Done | Seen as often as asked, at rest before and after |
| Check | Seen, but not as asked ("4 of 5", "did not return to rest"): Redo or Keep |
| No change seen | Nothing followed the test. The tool asks whether it was really done: yes records "Not on this bus", no offers Redo |
| Skipped | With its reason |

A completed group is highlighted, and the header always shows the count: "18 of 24 done, 1 to
check, 2 skipped".

### Step 5: Review

- What is missing, in order of value: "No end-of-session cluster photo", "Brake needs a redo".
- Findings per test: the frame and bit that followed it, with its grade.
- **Download** the session as one zip. VIN, registration and place can be left out for sharing.
- **Open in** TX replay (a scenario per test and one for the whole session), Auto-RE, Signal viewer,
  or Cloud check as the reference log.

## 5. The test catalogue

Three sets: **Quick** (the telematics minimum), **Standard** (adds the drive and every body
signal), **Full** (adds charging or refuelling and rare items). Times below are estimates until the
first field trial.

| Group | Tests | Set |
|---|---|---|
| First | Cold start or first power-on (only possible once), bus check, rest with ignition on | Quick |
| Ignition | Off, accessory, on, start or READY, off; then wait until the bus sleeps | Quick |
| Doors and lock | Driver door; lock and unlock by switch and by key | Quick |
| | Co-passenger, rear left, rear right, tailgate, bonnet | Standard |
| Driver controls | Brake, parking brake, driver seat belt | Quick |
| | Accelerator at 0, 50 and 100 %, co-passenger belt, clutch, steering left and right, drive mode | Standard |
| Gear | P-R-N-D, or each gear of a manual with neutral between | Quick |
| Lamps | Left, right, hazard, parking, low beam, high beam, fog, reverse | Standard |
| Comfort | AC on and off, blower, heater, each window, wipers, horn | Standard |
| Drive | Pull away, steady 10, 20 and 30 km/h with the speedometer read out, at least 2 km between two odometer readings | Standard |
| Petrol and diesel | Crank, idle, steady 1000, 2000 and 3000 rpm, warm-up, fuel level before and after refuelling | Standard / Full |
| Diesel only | Glow plug lamp, DPF and AdBlue readings | Full |
| CNG | Petrol to CNG changeover and back, CNG level before and after refuelling | Standard / Full |
| EV | READY, plug in, charge, stop, unplug; 12 V by meter in each state | Quick (READY), Full (charging) |
| | SOC, range, pack voltage and current at rest and with the heater on; regeneration in the drive | Standard |
| OBD requests | VIN, rpm, speed, coolant, fuel level, trouble codes. **Only when permitted**: it sends on the bus | Optional |

Estimated time: Quick about 20 minutes, Standard about 1 hour, Full plus the time to charge or
refuel. Drive tests need two people, a private area or a legal road, and the tool says so first.

The catalogue is data (JSON), so a new test is an edit, not code. A customer's "minimum list" can be
saved as its own set.

## 6. The automatic check

After a test the tool looks for bits that did exactly what was asked:

1. changed as many times as asked, and held each state;
2. at rest before and after;
3. did **not** move during the other tests (this removes counters and clocks);
4. bits that move together (a signal and its checksum) are one answer, not five.

**Tried on real recordings before writing this plan** (one EV, 2026-12-14, 89 IDs, the count only,
without the prompt times the tool will also have):

| Tests | Result |
|---|---|
| 9 on / off actions | 7 found, each the signal we had found by hand. 250 to 360 moving bits came down to 1 to 4 answers |
| Brake | Not found: the recording began with the pedal pressed. The tool would have asked for a redo |
| Key fob, ignition off | Not found: the bus was asleep and woke up. Needs its own rule |
| Indicators, lamps | No answer. Correct, they are not on that bus |
| The invalid door test | No answer. Correct |

Limits: one car, and the filters were set knowing the right answers. Phase 2 must repeat it on the
Dzire and Aura recordings without changing them. Levels (accelerator, speed) need a separate check
that follows the plateaus. Each test took under two seconds.

**Grades follow the pack rule** (`dbc-pack` skill): a test alone gives **B**, and only a match with
a reading, a screen or an OBD value gives **A**. `confidence.py` today gives A for a single-bit
event; the studio must not copy that.

## 7. The session folder

```
data/sessions/2026-12-16_<Make>_<Model>_<Fuel>_<short id>/
├── session.json          vehicle, taps, people, versions, every test and its result
├── events.csv            every mark on one clock: start, prompt, done, photo, reading, sleep, wake
├── recordings/<tap>/     the continuous recording, in 5-minute parts with exact times
├── tests/<tap>/          one file per test: 13_Brake_x5.trc, with what was done and seen
├── photos/               named for what they show and when
├── readings.csv          typed values with their time
├── findings.json         candidates per test, graded
└── Session report.xlsx   vehicle, tests, readings, findings, gaps
```

- **Format:** PCAN-View `.trc`, because every tool we use opens it. `.asc` and `.blf` on download.
- **Parts are closed and flushed as they go**, so a crash leaves a readable file.
- **Where:** `data/sessions/`, or a folder the person chooses. Added to `.gitignore` before the first
  line of code: the repo is public, and VINs, number plates and photos must never reach it. Usage
  reporting never includes anything from a session.

## 8. How it is built

| New | Job |
|---|---|
| `ucando/capture/session.py` | The session: create, resume, save; the folder above |
| `ucando/capture/recorder.py` | Continuous recording as a bus tap: `.trc` parts, gaps, sleep and wake, marks, cutting |
| `ucando/capture/catalogue.py` + `catalogue/*.json` | Test groups; builds the list from the vehicle |
| `ucando/capture/runner.py` | One test: rest, prompts, cycles, stop. The server owns the timing, so closing the page does not stop a test |
| `ucando/capture/check.py` | Section 6: cycles, levels, readings, rest, cross-test comparison |
| `ucando/capture/report.py` | The Excel report and the page to print |
| `repository.py`, `photos.py` | The folder of sessions, the zip and what is left out of it |
| `buscheck.py`, `vinfind.py`, `values.py` | Is this bus worth recording, the VIN in the traffic, the typed number on the bus |
| `requests.py`, `findings.py` | Questions to the car (ISO-TP); the graded list and its DBC |
| `phone.py`, `qr.py`, `practice.py` | The phone's own small server, its code, and the practice car |
| `studio.py`, `api.py` | The session as the page sees it, and `/api/studio/...` |
| `web/` view `studio` | In the rail's *Capture* group, above *CAN logger* |

**Used as it is:** `logstore` (reading), `txproject` (scenarios), `vin`, `oem_db` (known car),
`resession` (grades), known-value matching, the `vehicles` and `captures` tables, which exist and
are unused today.

**Replaced later:** `guided.py` and `cli guided` move to the new catalogue, so there is one list of
tests, not two.

**Changed in the core:**
- `hal.py`, `bus_manager.py`: a listen-only option. PCAN and SLCAN support it in python-can. The
  neoVI driver in python-can has no such option, so there the tool must set it through the vendor
  library or say plainly that it is not listen-only.
- Keep the laptop awake while a session records. Nothing does this today.

## 9. Phases

Each phase ends with something usable and is tested before the next one starts.

| Phase | Version | You get | Proved by |
|---|---|---|---|
| **1. Record safely** | v1.8.0 | Vehicle form, taps, listen-only, bus check, continuous recording, session list and resume | Pull the adapter and kill the app during a recording: the file opens and lacks at most 1 s |
| **2. Guide and check** | v1.8.0 | Catalogue, guided tests, Start / Stop / Redo / Skip / Mark, automatic check, voice | December's EV and August's Dzire and Aura recordings played through the virtual bus: the known signals are found, the absent ones reported absent |
| **3. Evidence and report** | v1.8.0 | Photos, readings, review, Excel report, zip, open in TX replay / Cloud check | One full session on a real car, done by someone else |
| **4. Phone** | v1.8.1 | Scan a QR code: take photos straight into the session, and use the phone as the "done" button and second screen | Works on the laptop's own hotspot, without internet |
| **5. Two buses at once** | v1.9.0 | Two adapters recorded together on one clock. Shares its groundwork with multi-channel TX | Both buses of one car in one session |
| **6. Requests and findings** | v1.9.x | OBD and UDS requests with permission; findings to DBC; compare two sessions of one model | VIN and OBD values read from a gateway-closed car |

The phone is worth its own phase. The person stands at the tailgate or under the dashboard while
the laptop sits on the seat, so it removes most of the walking. It opens a second, limited address
(photos and test buttons only, one-time code), never the whole app.

## 10. Decisions needed

| # | Question | Recommended |
|---|---|---|
| 1 | Name | **Capture studio**. Alternatives: Guided capture, Vehicle survey |
| 2 | Version | v1.8.0 for this; multi-channel TX moves to v1.9.0, where both need two adapters |
| 3 | Sending on the bus | Off by default; a separate switch per session that records who gave permission |
| 4 | First users | Your own team first; other field people after Phase 3 |

## 11. Risks

- **Distraction while driving.** Drive tests are voice-only, need a second person, and have no
  button to press while moving.
- **Listen-only on a bus where nothing else acknowledges** shows false traffic. The bus check must
  catch it before any test starts.
- **Too many steps.** People stop following a long list. Quick comes first, known signals are
  dropped, and a session is useful at any point it is stopped.
- **A wrong "Done".** A side effect can follow the action (a pump that runs when the brake is
  pressed). The tool shows every answer it has and never renames a candidate to a signal by itself.
