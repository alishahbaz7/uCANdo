/* Capture studio: record a vehicle step by step.
 *
 * The rules live in the server (ucando/capture): the timing of a test, what it found, what is still
 * missing. This page shows two answers of it and presses its buttons:
 *
 *   /api/studio/state   what the session is; fetched again when its `rev` moved
 *   /api/studio/live    what is happening now; asked four times a second while the view is open
 *
 * Nothing is redrawn that did not change (`put`): a button must not be swapped out under a click,
 * and a hold-tip needs its element to live for five seconds.
 */
"use strict";
const Studio = (function () {
  const esc = UI.esc;
  const ico = (name, cls) => UI.ico(name, cls);
  const S = {
    home: null, opt: null,                 // the repository list, and the choices of the vehicle form
    st: null, live: null, at: 0,           // the open session, what happens now, and when that was said
    tab: "tests", test: null,              // the part that is open, the test that is chosen
    making: false, seq: -1, lastN: null, askEnd: null,
    voice: UI.store.get("studio.voice", "1") === "1", pace: "normal",
    devices: null, connFor: null, slot: "", photo: null, share: null, read: null, compare: null, found: null, foundRev: -1,
  };
  const TABS = [{ id: "vehicle", label: "Vehicle" }, { id: "connection", label: "Connection" }, { id: "tests", label: "Tests" },
    { id: "photos", label: "Photos and readings" }, { id: "review", label: "Review" }];
  const FINISHED = ["done", "kept", "absent", "skipped", "recorded"];
  const LOOK = {
    todo: { icon: "", tone: "", word: "To do" }, done: { icon: "tick", tone: "ok", word: "Done" },
    recorded: { icon: "tick", tone: "ok", word: "Recorded" }, kept: { icon: "tick", tone: "ok", word: "Kept as it is" },
    check: { icon: "alert", tone: "warn", word: "Check" }, nochange: { icon: "alert", tone: "warn", word: "No change seen" },
    absent: { icon: "x", tone: "muted", word: "Not on this bus" }, skipped: { icon: "skip-fwd", tone: "muted", word: "Skipped" },
    stopped: { icon: "stop", tone: "muted", word: "Stopped" },
  };
  const look = (s) => LOOK[s] || LOOK.todo;

  // ---- small things ----------------------------------------------------------------------------
  const put = (node, html) => { if (node._html === html) return false; node._html = html; node.innerHTML = html; return true; };
  const show = (id, on) => { $(id).hidden = !on; };
  const num = (n) => Number(n || 0).toLocaleString("en-US").replace(/,/g, " ");
  const size = (b) => (b >= 1e9 ? (b / 1e9).toFixed(1) + " GB" : b >= 1e6 ? (b / 1e6).toFixed(1) + " MB" : Math.max(1, Math.round(b / 1e3)) + " kB");
  const dur = (s) => (s < 60 ? Math.max(5, Math.round(s / 5) * 5) + " s" : s < 3600 ? Math.round(s / 60) + " min"
    : Math.floor(s / 3600) + " h " + Math.round((s % 3600) / 60) + " min");
  const clock = (t) => new Date(t * 1000).toTimeString().slice(0, 8);
  const mmss = (s) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
  const many = (n, one, more) => `${n} ${n === 1 ? one : more || one + "s"}`;
  const btn = (act, icon, text, o = {}) =>
    `<button type="button" class="${o.mini ? "btn-mini" : "btn btn-ico"}${o.primary ? " btn-primary" : ""}${o.danger ? " btn-danger" : ""}" data-do="${act}"` +
    `${o.id != null ? ` data-id="${esc(o.id)}"` : ""}${o.tip ? ` data-tip="${esc(o.tip)}"` : ""}${o.main ? " data-main" : ""}` +
    `${o.menu ? ' aria-haspopup="menu"' : ""}${o.off ? " disabled" : ""}>${icon ? ico(icon) : ""}<span>${esc(text)}</span></button>`;
  const iconBtn = (act, icon, text, o = {}) =>
    `<button type="button" class="btn-mini icon-only" data-do="${act}"${o.id != null ? ` data-id="${esc(o.id)}"` : ""} title="${esc(text)}" aria-label="${esc(text)}"${o.off ? " disabled" : ""}>${ico(icon)}</button>`;
  const notice = (tone, icon, text, after = "") =>
    `<div class="ui-notice ${tone}"><span class="ui-ico">${UI.icons[icon] || ""}</span><span class="ui-notice-t">${text}</span>${after}</div>`;
  const choose = (name, list, value, blank) =>
    `<select data-f="${name}">${blank ? `<option value="">${blank}</option>` : ""}` +
    list.map((o) => `<option value="${esc(o.key)}"${o.key === value ? " selected" : ""}>${esc(o.label)}</option>`).join("") + "</select>";

  /** POST to the studio. null when it was refused: the reason is on the screen then. */
  async function act(path, body, said) {
    let r;
    try { r = await POST("/api/studio/" + path, body || {}); } catch (e) { r = { ok: false, error: "uCANdo does not answer" }; }
    if (!r || r.ok !== true) {
      setStatus((r && (r.error || (r.detail && "This value is not accepted"))) || "This did not work", "bad");
      return null;
    }
    if (said) setStatus(said);
    await poll();
    return r;
  }
  async function send(path, form) {
    let r;
    try { r = await fetch("/api/studio/" + path, { method: "POST", body: form }).then((x) => x.json()); } catch (e) { r = null; }
    if (!r || r.ok !== true) { setStatus((r && r.error) || "The file could not be sent", "bad"); return null; }
    return r;
  }

  // ---- voice and beep: the person is at the tailgate, not at the screen --------------------------
  let audio = null;
  function beep(freq, ms, delay = 0) {
    if (!S.voice) return;
    try {
      audio = audio || new AudioContext();
      const o = audio.createOscillator(), g = audio.createGain(), t = audio.currentTime + delay;
      o.frequency.value = freq;
      g.gain.setValueAtTime(0.0001, t);
      g.gain.exponentialRampToValueAtTime(0.25, t + 0.01);
      g.gain.exponentialRampToValueAtTime(0.0001, t + ms / 1000);
      o.connect(g).connect(audio.destination);
      o.start(t);
      o.stop(t + ms / 1000 + 0.02);
    } catch (e) { /* no sound device */ }
  }
  function speak(text) {
    if (!S.voice || !window.speechSynthesis || !text) return;
    const all = speechSynthesis.getVoices(), near = all.filter((v) => v.localService);
    const u = new SpeechSynthesisUtterance(text);
    u.voice = near.find((v) => v.lang === "en-IN") || near.find((v) => v.lang.startsWith("en")) || null;
    u.lang = u.voice ? u.voice.lang : "en-IN";
    speechSynthesis.cancel();
    speechSynthesis.speak(u);
  }

  // ---- asking the server -------------------------------------------------------------------------
  let asking = null;
  const poll = () => asking || (asking = look_().finally(() => { asking = null; }));
  async function look_() {
    let l;
    try { l = await api("/api/studio/live"); } catch (e) { return; }
    S.live = l;
    S.at = performance.now();
    if (!l.open) {
      if (S.st || !S.home) { S.st = null; await loadHome(); }
      return;
    }
    if (!S.opt) {                                              // a reload with a session open: the lists first, every part reads them
      await loadHome();
      if (!S.opt) return;
    }
    if (!S.st || S.st.rev !== l.rev) {
      const first = !S.st;
      const st = await api("/api/studio/state").catch(() => null);
      if (!st || !st.open) return;
      const other = first || S.st.id !== st.id;
      S.st = st;
      if (other) entered();
      paint();
    }
    follow(l);
    paintLive();
  }
  /** A session was opened, here or in another window. */
  function entered() {
    Object.assign(S, { test: null, seq: S.live.test.seq, lastN: S.live.last ? S.live.last.n : null, askEnd: null, found: null, foundRev: -1, connFor: null });
    S.making = false;
    if (!S.live.slots.length && !S.st.tests.length) S.tab = "connection";
    $("stPane-vehicle")._html = $("stPane-connection")._html = $("stPane-review")._html = null;
    mode();
  }
  /** Say each prompt once, and move on when a test has ended. */
  function follow(l) {
    const r = l.test;
    if (r.seq !== S.seq) {
      S.seq = r.seq;
      if (r.running && r.stage !== "check") {
        beep(r.phase_kind === "act" ? 880 : 660, 120);
        speak(r.say);
      }
    }
    const n = l.last ? l.last.n : null;
    if (n === S.lastN) return;
    S.lastN = n;
    if (!l.last || !S.st) return;
    const t = testOf(l.last.test), good = FINISHED.includes(l.last.state);
    beep(good ? 880 : 440, 130);
    beep(good ? 1320 : 330, 180, 0.15);
    if (t && t.ask && t.ask.end && l.last.state !== "stopped" && fields(t.ask.end).length) S.askEnd = t.id;
    let said = `${l.last.title}: ${l.last.text}.`;
    if (good && !S.askEnd) {
      S.test = nextTodo(l.last.test);
      const next = testOf(S.test);
      if (next) said += ` Next: ${next.title}. ${next.start || ""}`;
    } else S.test = l.last.test;
    speak(said);
    paintTests(true);
  }

  // ---- which part is on the screen -----------------------------------------------------------------
  function mode() {
    show("stHome", !S.st && !S.making);
    show("stNew", !S.st && S.making);
    show("stSession", !!S.st);
    if (S.st) tabs();
  }
  function tabs() {
    segButtons($("stTabs"), TABS, S.tab, (id) => goTab(id));
    TABS.forEach((t) => show("stPane-" + t.id, t.id === S.tab));
    $("stSession").classList.toggle("is-tests", S.tab === "tests");        // the one part that fills the window
  }
  function goTab(id) {
    S.tab = id;
    tabs();
    if (id === "connection") { $("stPane-connection")._html = null; loadDevices_(); }
    paint();
    paintLive();
  }
  function paint() {
    if (!S.st) return;
    paintHead();
    if (S.tab === "vehicle") paintVehicle();
    else if (S.tab === "connection") paintConnection();
    else if (S.tab === "photos") paintPhotos();
    else if (S.tab === "tests") paintTests();
    else paintReview();
  }
  /** A pane with a field in use is left alone: what is being typed must not disappear. */
  const typing = (node) => node.contains(document.activeElement) && /^(INPUT|SELECT|TEXTAREA)$/.test(document.activeElement.tagName);

  // ---- the repository ----------------------------------------------------------------------------
  let homeTimer = 0;
  async function loadHome() {
    const q = $("stSearch").value.trim();
    const r = await api("/api/studio/sessions?q=" + encodeURIComponent(q)).catch(() => null);
    if (!r || !r.ok) return void setStatus((r && r.error) || "The sessions could not be read", "bad");
    S.home = r;
    S.opt = r.options;
    mode();
    paintHome();
  }
  function paintHome() {
    const h = S.home, rows = h.sessions;
    $("stCount").textContent = rows.length ? many(rows.length, "session") : "";
    $("stFolderPath").textContent = h.folder;
    put($("stHomeNote"), h.available ? "" : notice("warn", "alert", `The folder is not there: ${esc(h.folder)}`, btn("folder", "", "Choose a folder", { mini: true })));
    put($("stTable").tBodies[0], rows.map((s) =>
      `<tr class="row-pick" data-do="open" data-id="${esc(s.id)}"><td><b class="st-car">${esc(`${s.make} ${s.model}`)}</b>` +
      `<span class="oem-variant">${esc([s.variant, s.year].filter(Boolean).join(" · "))}</span></td>` +
      `<td>${esc(s.fuel)}</td><td class="mono">${esc(s.vin) || "—"}</td><td>${esc(s.registration) || "—"}</td><td>${esc(s.date)}</td><td>${esc(s.person) || "—"}</td>` +
      `<td class="num">${s.tests}${s.check ? ` <span class="tag warn">${s.check} to check</span>` : ""}</td><td class="num">${s.photos}</td>` +
      `<td class="num">${s.seconds ? dur(s.seconds) : "—"}</td>` +
      `<td class="row-actions">${btn("share", "share", "Share", { mini: true, id: s.id })}${btn("more", "", "More", { mini: true, id: s.id, menu: true })}</td></tr>`).join("") ||
      `<tr class="empty-row"><td colspan="10">${$("stSearch").value.trim() ? "No session matches." : "No sessions yet."}</td></tr>`);
    show("stSharedPanel", h.shared.length > 0);
    put($("stSharedTable").tBodies[0], h.shared.map((f) =>
      `<tr><td>${esc(f.name)}</td><td>${esc(f.date)}</td><td class="num">${size(f.size)}</td><td class="row-actions">` +
      `<a class="btn-mini" href="/api/studio/shared?name=${encodeURIComponent(f.name)}" download>${ico("download")}<span>Download</span></a></td></tr>`).join(""));
  }

  // ---- the vehicle form (a new session, and the Vehicle tab) ---------------------------------------
  const FORM = [
    ["Vehicle", [["make", "Make", "combo"], ["model", "Model"], ["variant", "Variant"], ["year", "Model year"], ["fuel", "Fuel", "fuels"],
      ["engine", "Engine or motor"], ["battery_kwh", "Battery capacity, kWh", "", "battery"], ["body", "Body", "bodies"],
      ["gearbox", "Gearbox", "gearboxes"], ["gears", "Gears"], ["key", "Key", "keys"]]],
    ["This vehicle", [["vin", "VIN", "mono"], ["registration", "Registration"], ["telematics", "Telematics unit"], ["wiring", "Added wiring and devices", "wide"]]],
    ["Equipment", "equipment"],
    ["Session", [["person", "Recorded by", "p"], ["place", "Place", "p"], ["customer", "For", "p"], ["purpose", "Purpose", "p"], ["note", "Note", "p wide"]]],
  ];
  const BATTERY = ["ev", "hybrid", "plug_in"];
  function formHtml(v, p) {
    const one = ([key, label, kind = "", when = ""]) => {
      const val = (kind.startsWith("p") ? p : v)[key] || "", list = S.opt[kind];
      const wide = kind.includes("wide") ? " st-f-wide" : "";
      const must = S.opt.needed.includes(key);
      const attr = `data-f="${key}"${kind.startsWith("p") ? " data-p" : ""} value="${esc(val)}" maxlength="${kind.includes("wide") ? 200 : 120}" spellcheck="false" autocomplete="off"`;
      const field = Array.isArray(list) ? choose(key, list, val || (key === "body" ? "car" : ""), key === "body" ? "" : "—")
        : kind === "combo" ? `<span class="ui-combo"><input ${attr} />${ico("chevron-down")}</span>`
        : `<input ${attr}${kind === "mono" ? ' class="mono"' : ""} />`;
      return `<label class="st-f${wide}"${when ? ` data-when="${when}"` : ""}><span class="st-f-l${must ? " is-must" : ""}">${label}</span>${field}</label>`;
    };
    const equip = v.equipment || {};
    return FORM.map(([title, rows]) => `<div class="panel"><div class="panel-head"><span class="ph-t">${title}</span></div><div class="panel-body">` +
      (rows === "equipment"
        ? `<div class="st-equip">${S.opt.equipment.map((e) => `<label class="check"><input type="checkbox" data-e="${e.key}"${(e.key in equip ? equip[e.key] : e.on) ? " checked" : ""} /> ${esc(e.label)}</label>`).join("")}</div>` +
          `<div class="st-form"><label class="st-f st-f-wide" data-when="drive_modes"><span class="st-f-l">Drive modes</span><input data-f="drive_modes" value="${esc(v.drive_modes || "")}" maxlength="120" placeholder="Eco, City, Sport" spellcheck="false" /></label></div>`
        : `<div class="st-form">${rows.map(one).join("")}</div>${title === "This vehicle" ? '<div class="st-vin" data-vin></div>' : ""}`) +
      "</div></div>").join("");
  }
  /** Fields that only some vehicles have, and the gears a gearbox usually has. */
  function formSync(root) {
    const f = (k) => root.querySelector(`[data-f="${k}"]`);
    if (!f("fuel")) return;
    for (const k of S.opt.needed) f(k).setAttribute("aria-required", "true");
    if (!f("make").getAttribute("role")) UI.combo(f("make"), { items: () => S.opt.makes, add: "Add a make", label: "Make",
      added: (v) => { S.opt.makes = [...S.opt.makes, v].sort((a, b) => a.localeCompare(b)); } });
    root.querySelector('[data-when="battery"]').hidden = !BATTERY.includes(f("fuel").value);
    root.querySelector('[data-when="drive_modes"]').hidden = !root.querySelector('[data-e="drive_modes"]').checked;
    const box = S.opt.gearboxes.find((g) => g.key === f("gearbox").value);
    f("gears").placeholder = box ? box.gears : "";
  }
  function formRead(root) {
    const vehicle = { equipment: {} }, people = {};
    root.querySelectorAll("[data-f]").forEach((n) => { (n.dataset.p != null ? people : vehicle)[n.dataset.f] = n.value.trim(); });
    root.querySelectorAll("[data-e]").forEach((n) => { vehicle.equipment[n.dataset.e] = n.checked; });
    return { vehicle, people };
  }
  /** Every field with an asterisk has something in it? The empty ones are edged red and the first gets the cursor. */
  function complete(root) {
    const empty = S.opt.needed.map((k) => root.querySelector(`[data-f="${k}"]`)).filter((n) => { const no = !n.value.trim(); n.classList.toggle("is-missing", no); n.setAttribute("aria-invalid", String(no)); return no; });
    if (!empty.length) return true;
    setStatus("Still needed: " + empty.map((n) => n.closest("label").querySelector(".is-must").textContent).join(", "), "bad");
    return empty[0];
  }
  function openNew(vehicle) {
    S.making = true;
    const person = S.opt.person || (usage && usage.enabled && usage.name) || "";
    put($("stNewForm"), "");
    put($("stNewForm"), formHtml(vehicle || {}, { person }));
    formSync($("stNewForm"));
    mode();
    $("stNewForm").querySelector('[data-f="make"]').focus();
  }
  async function create() {
    const first = complete($("stNewForm"));
    if (first !== true) return void first.focus();
    const r = await act("create", formRead($("stNewForm")));
    if (r) { S.making = false; goTab("connection"); }
  }

  function paintVehicle() {
    const pane = $("stPane-vehicle"), s = S.st;
    if (!pane._html) {
      put(pane, '<div id="stKnown"></div><div id="stVehForm"></div>');
      $("stVehForm")._html = null;
    }
    put($("stKnown"), knownHtml());
    const form = $("stVehForm");
    const was = JSON.stringify([s.vehicle, s.people]);
    if (!typing(form) && form._was !== was || form._html == null) {
      put(form, formHtml(s.vehicle, s.people));
      form._was = was;
      formSync(form);
    }
    const v = s.vin, line = form.querySelector("[data-vin]"), vin = s.vehicle.vin;
    const heard = v.heard.filter((x) => x !== vin);
    put(line, !vin ? "" : (v.ok ? `<span class="tag ok">Valid</span>` : `<span class="tag warn" data-tip="A VIN has 17 characters and never I, O or Q.">Not a full VIN</span>`) +
      (v.maker ? ` <span class="ui-count">${esc(v.maker)}</span>` : "") +
      (v.heard.includes(vin) ? ` <span class="tag ok" data-tip="The same VIN was read from the bus.">As on the bus</span>` : "") +
      (heard.length ? warnLine(`The bus says another VIN: <span class="mono">${esc(heard.join(", "))}</span>`) : ""));
  }
  function knownHtml() {
    const s = S.st, m = s.match;
    return s.known.map((k) => notice(k.same === "car" ? "ok" : "muted", "car", esc(k.text), btn("compare-known", "", "Compare", { mini: true, id: k.id }))).join("") +
      (m && m.name ? notice("muted", "database", `The bus of a ${esc(m.name)} in the OEM database, ${Math.round(m.score * 100)} % alike`) : "");
  }
  let vehTimer = 0;
  function saveVehicle() {
    clearTimeout(vehTimer);
    vehTimer = setTimeout(() => { if (S.st && $("stVehForm").firstChild && complete($("stVehForm")) === true) act("vehicle", formRead($("stVehForm"))); }, 250);
  }

  // ---- header ------------------------------------------------------------------------------------
  function paintHead() {
    const s = S.st, l = S.live, fuel = (S.opt ? S.opt.fuels.find((f) => f.key === s.vehicle.fuel) : null);
    const chips = l.slots.map((x) =>
      `<span class="ui-chip st-chip" data-slot="${x.slot}"><span class="ui-chip-dot"></span><b>${esc(x.name)}</b><span data-fig></span></span>` +
      (x.listen_only ? `<span class="tag ok" data-tip="The adapter only listens: it cannot disturb the car.">Listen-only</span>`
        : `<span class="tag warn" data-tip="This adapter takes part on the bus: it confirms frames. It still sends nothing by itself.">Not listen-only</span>`)).join("") ||
      '<span class="ui-chip st-chip is-off"><span class="ui-chip-dot"></span>Not recording</span>';
    put($("stHead"),
      `<div class="st-id" data-tip="Session ${esc(s.id)}"><div class="st-name">${esc(s.title)}</div><div class="st-sub">${esc([fuel && fuel.label, s.vehicle.year, s.vehicle.registration, s.vehicle.vin].filter(Boolean).join(" · "))}</div></div>` +
      `<div class="st-chips">${chips}</div><div class="st-headb">` +
      btn("mark", "flag", "Mark", { tip: "Something happened now that is worth finding again. The moment is written into the session." }) +
      btn("phone", "phone", "Use phone", { tip: "Run the tests and take the photos from your phone, while the laptop stays in the car." }) + btn("share", "share", "Share", { id: s.id }) + btn("close", "x", "Close session") + "</div>");
    const p = s.progress, left = p.all - p.done - p.check - p.skipped;
    put($("stProgress"), `<span class="st-bar" aria-hidden="true">${[["ok", p.done], ["warn", p.check], ["muted", p.skipped], ["", left]].map(([c, n]) =>
      Array.from({ length: n }, () => `<i class="${c}"></i>`).join("")).join("")}</span><span class="st-prog-t">${p.done} of ${p.all} done` +
      (p.check ? ` · ${p.check} to check` : "") + (p.skipped ? ` · ${p.skipped} skipped` : "") + (p.left_s ? ` · about ${dur(p.left_s)} left` : "") + "</span>");
  }
  function paintLive() {
    const l = S.live;
    if (!S.st || !l || !l.open) return;
    if (($("stHead").querySelectorAll(".st-chip[data-slot]").length) !== l.slots.length) paintHead();
    for (const x of l.slots) {
      const chip = $("stHead").querySelector(`.st-chip[data-slot="${x.slot}"]`);
      if (!chip) continue;
      chip.classList.toggle("is-bad", x.lost || !!x.error);
      chip.classList.toggle("is-quiet", x.silent && !x.lost);
      chip.querySelector("[data-fig]").textContent = x.error ? "Not written: " + x.error : x.lost ? "Adapter lost" : x.silent ? "Silent" : `${num(x.fps)} frames/s · ${x.ids} IDs · ${dur2(x.seconds)}`;
    }
    if (S.tab === "tests") { if (l.test.running || $("stStage")._running) paintStage(); ticks(); }
    if (S.tab === "connection") paintConnLive();
    if (S.tab === "review") paintJob();
    if ($("stPhoneDlg").open) paintPhone();
  }
  const dur2 = (s) => (s < 3600 ? mmss(s) : `${Math.floor(s / 3600)}:${String(Math.floor((s % 3600) / 60)).padStart(2, "0")}:${String(Math.floor(s % 60)).padStart(2, "0")}`);

  // ---- connection --------------------------------------------------------------------------------
  const PLACES = ["OBD port", "Cluster", "Infotainment", "Telematics unit", "Gateway", "Body control", "Engine", "Battery", "Charger"];
  const RATES = [125000, 250000, 500000, 1000000, 100000, 50000];
  async function loadDevices_() {
    const r = await api("/api/devices").catch(() => null);
    S.devices = r ? r.devices : [];
    if (S.st && S.tab === "connection") paintConnForm(true);
  }
  function paintConnection() {
    const pane = $("stPane-connection");
    if (!pane._html) {
      put(pane, '<div class="st-two"><div><div id="stConns"></div></div><div><div id="stConnForm" class="panel"></div><div id="stAsk" class="panel"></div></div></div>');
      if (!S.devices) loadDevices_();
      paintConnForm(true);
    }
    const s = S.st, live = S.live.slots;
    const on = (t) => live.find((x) => x.tap === t.id);
    const conns = $("stConns");
    if (!typing(conns)) {
      put(conns, s.taps.map((t) => {
        const x = on(t), rec = s.recorded[t.id] || {};
        const line = (k, label) => `<label class="st-f"><span class="st-f-l">${label}</span><input data-tap="${t.id}" data-k="${k}" value="${esc(t[k] || "")}" maxlength="200" spellcheck="false" /></label>`;
        return `<div class="panel"><div class="panel-head"><span class="ph-t">${esc(t.name)} ${x ? `<span class="tag bad">Recording</span>` : '<span class="tag">Stopped</span>'}</span>` +
          `<span class="ph-tools">${x ? btn("check-bus", "refresh", "Check again", { mini: true, id: x.slot }) + btn("disconnect", "stop", "Stop and disconnect", { mini: true, id: x.slot })
            : btn("reconnect", "plug", "Connect again", { mini: true, id: t.id })}</span></div><div class="panel-body">` +
          `<div class="st-check" data-check="${t.id}"></div>` +
          `<dl class="cc-facts"><div><dt>Adapter</dt><dd>${esc(t.adapter || "—")}</dd></div><div><dt>Bitrate</dt><dd>${t.bitrate ? t.bitrate / 1000 + " kbit/s" : "—"}</dd></div>` +
          `<div><dt>Mode</dt><dd>${t.adapter ? (t.listen_only ? "Listen-only" : "Takes part") : "—"}</dd></div><div><dt>CAN IDs</dt><dd>${(t.ids || []).length || "—"}</dd></div>` +
          `<div><dt>Files</dt><dd>${rec.files || "—"}</dd></div><div><dt>Frames</dt><dd data-frames="${t.id}">${rec.frames ? num(rec.frames) : "—"}</dd></div></dl>` +
          `<div class="st-form st-form-gap">${line("name", "Name")}${line("place", "Where it is connected")}${line("pins", "Pins or wires")}${line("cable", "Cable")}</div></div></div>`;
      }).join("") || '<div class="panel"><div class="panel-body"><span class="muted-line m0">No connection yet.</span></div></div>');
    }
    paintAsk();
    paintConnForm();
    paintConnLive();
  }
  function paintConnLive() {
    for (const t of S.st.taps) {
      const box = document.querySelector(`[data-check="${t.id}"]`), x = S.live.slots.find((y) => y.tap === t.id), c = x ? x.check : t.check;
      if (!box) continue;
      const tone = { ok: "ok", warn: "warn", bad: "bad" }[c && c.level] || "muted";
      put(box, (x && x.other_bus ? notice("warn", "alert", "These are not the IDs recorded here before. Is the cable still on the same bus?") : "") +
        (c ? notice(tone, tone === "ok" ? "check" : tone === "muted" ? "info" : "alert", `<b>${esc(c.verdict)}.</b> ${esc(c.text)}${c.do ? ". " + esc(c.do) : ""}`) : ""));
      const f = document.querySelector(`[data-frames="${t.id}"]`);
      if (f && x) f.textContent = num(x.frames);
    }
    const sign = JSON.stringify([S.live.slots.map((x) => x.slot), S.live.bus.connected]);
    if (S.connSign !== sign) { S.connSign = sign; paintConnForm(true); }
  }
  function paintConnForm(again) {
    const box = $("stConnForm");
    if (!box || (!again && box.firstChild) || typing(box)) return;
    const used = S.live.slots, bus = S.live.bus, slot = used.some((x) => x.slot === 1) ? 2 : 1;
    if (used.length >= 2) return void put(box, '<div class="panel-head"><span class="ph-t">Two adapters record</span></div>');
    const free = S.st.taps.filter((t) => !used.some((x) => x.tap === t.id));
    const was = box.querySelector("[data-c]") ? connRead() : {};
    const pick = free.find((t) => t.id === (S.connFor || was.tap)) || null;
    const keep = pick || was;
    const real = (S.devices || []).find((d) => d.hw !== "virtual");
    const dev = was.device || (pick && pick.hw ? JSON.stringify({ hw: pick.hw, channel: pick.channel }) : real ? JSON.stringify({ hw: real.hw, channel: real.channel }) : "");
    const rate = Number(was.bitrate || (pick && pick.bitrate) || 500000);
    const f = (k, label, extra = "") => `<label class="st-f"><span class="st-f-l">${label}</span><input data-c="${k}" value="${esc(keep[k] || "")}" maxlength="200" spellcheck="false" ${extra}/></label>`;
    const there = slot === 1 && bus.connected && bus.conn;
    put(box, `<div class="panel-head"><span class="ph-t"${slot === 2 ? ' data-tip="Two buses of the car at the same time, with the same clock."' : ""}>${slot === 2 ? "Second adapter" : "Connect"}</span></div><div class="panel-body">` +
      `<div class="st-form">` +
      (free.length ? `<label class="st-f"><span class="st-f-l">Connection</span><select data-c="tap"><option value="">New</option>${free.map((t) => `<option value="${t.id}"${pick && pick.id === t.id ? " selected" : ""}>${esc(t.name)}</option>`).join("")}</select></label>` : "") +
      f("name", "Name", 'list="stPlaces" placeholder="OBD port"') + f("place", "Where it is connected") + f("pins", "Pins or wires", 'placeholder="6 and 14"') + f("cable", "Cable") +
      `<datalist id="stPlaces">${PLACES.map((p) => `<option value="${p}"></option>`).join("")}</datalist></div>` +
      (there ? `<div class="st-gap">${notice("muted", "plug", `${esc(HW_NAME[bus.conn.hw] || bus.conn.hw)} ${esc(bus.conn.channel)}, ${bus.conn.bitrate / 1000} kbit/s, is connected already`,
        btn("record-this", "record", "Record this bus", { mini: true }))}</div>` : "") +
      `<div class="st-form st-form-gap"><label class="st-f st-f-wide"><span class="st-f-l">Adapter</span><span class="ui-field-row"><select data-c="device">` +
      (S.devices || []).map((d) => { const v = JSON.stringify({ hw: d.hw, channel: d.channel }); return `<option value="${esc(v)}"${sameDevice(v, dev) ? " selected" : ""}>${d.hw === "virtual" ? "Practice car, no adapter" : esc(d.label)}</option>`; }).join("") +
      `</select>${btn("devices", "refresh", "Refresh")}</span></label>` +
      `<label class="st-f"><span class="st-f-l">Bitrate</span><span class="ui-field-row"><select data-c="bitrate">${RATES.map((r) => `<option value="${r}"${r === rate ? " selected" : ""}>${r >= 1e6 ? "1 Mbit/s" : r / 1000 + " kbit/s"}</option>`).join("")}</select>` +
      (slot === 1 ? btn("find-rate", "search", "Find", { tip: "Listens at each usual bitrate until the traffic can be read. Only with an adapter that can listen without taking part." }) : "") + `</span></label>` +
      `<label class="st-f st-f-sw" data-tip="The adapter listens and confirms nothing, so it cannot disturb the car. Switch it off only on a bench where no other unit confirms the frames."><span class="st-f-l">Listen-only</span><input type="checkbox" class="ui-switch" data-c="listen_only"${was.listen_only === false ? "" : " checked"} /></label></div>` +
      `<div class="st-btns">${btn("connect", "record", "Connect and record", { primary: !there, id: slot })}</div></div>`);
  }
  function sameDevice(a, b) {
    try { const x = JSON.parse(a), y = JSON.parse(b); return x.hw === y.hw && String(x.channel) === String(y.channel); } catch (e) { return false; }
  }
  function connRead() {
    const out = {};
    $("stConnForm").querySelectorAll("[data-c]").forEach((n) => { out[n.dataset.c] = n.type === "checkbox" ? n.checked : n.value.trim(); });
    return out;
  }
  function tapOf(c) {
    const t = { name: c.name, place: c.place, pins: c.pins, cable: c.cable };
    if (c.tap) t.id = c.tap;
    return t;
  }
  async function connect(slot) {
    const c = connRead();
    if (!c.device) return void setStatus("No adapter was found", "bad");
    const d = JSON.parse(c.device);
    setStatus("Connecting");
    const r = await act("connect", { slot: Number(slot), hw: d.hw, channel: String(d.channel), bitrate: Number(c.bitrate), listen_only: c.listen_only, tap: tapOf(c) });
    if (!r) return;
    S.connFor = null;
    $("stConnForm")._html = null;
    $("stConnForm").replaceChildren();
    paintConnection();
    if (c.listen_only && !r.listen_only) setStatus("Recording. This adapter cannot listen without taking part");
    else setStatus("Recording");
  }
  async function findRate() {
    const c = connRead();
    if (!c.device) return void setStatus("No adapter was found", "bad");
    const d = JSON.parse(c.device);
    setStatus("Listening at each bitrate");
    const r = await act("bitrate", { hw: d.hw, channel: String(d.channel) });
    if (!r) return;
    if (!r.bitrate) return void setStatus("No bitrate gave readable traffic. Is the ignition on?", "bad");
    const sel = $("stConnForm").querySelector('[data-c="bitrate"]');
    sel.value = String(r.bitrate);
    setStatus(`The bus runs at ${r.bitrate / 1000} kbit/s`);
  }
  function paintAsk() {
    const q = S.st.requests;
    put($("stAsk"), `<div class="panel-head"><span class="ph-t" data-tip="Off: uCANdo sends nothing, ever. On: two more tests ask the car for its VIN, live values and trouble codes, the way a scan tool does. They send only while they run, and the session notes who allowed it.">Questions to the car</span>` +
      `<span class="ph-tools"><input type="checkbox" class="ui-switch" id="stAllow" aria-label="Questions to the car"${q.allowed ? " checked" : ""} /></span></div>` +
      (q.allowed ? `<div class="panel-body"><span class="muted-line m0">Allowed by ${esc(q.by)}, ${clock(q.t)}</span></div>` : ""));
  }
  async function allow(on) {
    let by = "";
    if (on) by = await UI.prompt({ title: "Questions to the car", text: "uCANdo will send standard diagnostic requests, only while a test that needs them runs.", label: "Allowed by", value: S.st.people.person || "", action: "Allow" });
    if (!on || by) await act("requests", { allowed: on, by: by || "" });
    $("stAsk")._html = null;
    paintAsk();
  }

  // ---- tests -------------------------------------------------------------------------------------
  const all = () => (S.st ? S.st.plan.flatMap((g) => g.tests) : []);
  const testOf = (id) => all().find((t) => t.id === id) || null;
  const stateOf = (id) => (S.st.states[id] || { state: "todo", text: "" });
  const shown = (t) => t.in_set || stateOf(t.id).state !== "todo";
  function nextTodo(after) {
    const list = all().filter(shown), i = list.findIndex((t) => t.id === after), todo = (t) => stateOf(t.id).state === "todo";
    const t = list.slice(i + 1).find(todo) || list.find(todo);
    return t ? t.id : null;
  }
  const current = () => testOf(S.test) || testOf(nextTodo(null));
  const fields = (keys) => S.st.reading_fields.filter((f) => keys.includes(f.key));
  const groupOf = (t) => S.st.plan.find((g) => g.id === t.group || g.tests.includes(t));

  function paintTests(scroll) {
    if (!S.st || S.tab !== "tests") return;
    segButtons($("stSets"), S.opt.sets.map((x) => ({ id: x.key, label: x.label })), S.st.set, (id) => act("set", { text: id }));
    const run = S.live.test.running ? S.live.test.test : null, cur = run ? testOf(run) : current();
    const html = S.st.plan.map((g) => {
      const tests = g.tests.filter(shown);
      if (!tests.length) return "";
      const fin = tests.filter((t) => FINISHED.includes(stateOf(t.id).state)).length, full = fin === tests.length;
      return `<div class="st-group${full ? " is-full" : ""}"><div class="st-group-h"><span>${esc(g.name)}</span><span class="spacer"></span>` +
        `<span class="ui-count">${full ? "All done" : `${fin} of ${tests.length}`}</span>${full ? ico("check") : ""}</div>` +
        tests.map((t) => {
          const s = stateOf(t.id), k = t.id === run ? { icon: "record", tone: "bad", word: "Recording" } : look(s.state);
          return `<button type="button" class="st-row ${k.tone ? "is-" + k.tone : ""}${cur && cur.id === t.id ? " sel" : ""}" data-do="pick" data-id="${esc(t.id)}">` +
            `<span class="st-mark" title="${k.word}">${k.icon ? ico(k.icon) : ""}</span><span class="st-row-t">${esc(t.title)}` +
            `${s.elsewhere ? `<small>Done on ${esc(s.elsewhere)}</small>` : s.state !== "todo" && (s.reason || s.text) ? `<small>${esc(s.reason || s.text)}</small>` : ""}</span>` +
            `<span class="st-row-s">${dur(t.seconds)}</span></button>`;
        }).join("") + "</div>";
    }).join("");
    put($("stList"), html || '<div class="panel-body"><span class="muted-line m0">No tests for this vehicle.</span></div>');
    if (scroll) { const sel = $("stList").querySelector(".sel"); if (sel) sel.scrollIntoView({ block: "nearest" }); }
    paintStage();
  }

  function paintStage() {
    const r = S.live.test, box = $("stStage");
    box._running = r.running;
    box.classList.toggle("is-running", !!r.running);
    put(box, r.running ? runHtml(r) : cardHtml());
    ticks();
  }
  const head = (group, extra = "") => `<div class="st-top"><span class="ui-count">${esc(group)}</span><span class="spacer"></span>${extra}` +
    iconBtn("voice", S.voice ? "volume" : "volume-off", S.voice ? "Voice is on" : "Voice is off") + "</div>";

  function runHtml(r) {
    const t = testOf(r.test), sw = r.kind === "switch", busy = r.stage === "check" || r.phase_kind === "request";
    const dots = sw ? Array.from({ length: r.cycles }, (_, i) => `<i class="${i + 1 < r.cycle || (i + 1 === r.cycle && r.phase_kind === "end") ? "is-done" : i + 1 === r.cycle ? "is-now" : ""}"></i>`).join("")
      : Array.from({ length: Math.min(r.phases, 40) }, (_, i) => `<i class="${i + 1 < r.phase ? "is-done" : i + 1 === r.phase ? "is-now" : ""}"></i>`).join("");
    return head(t ? groupOf(t).name : "", '<span class="tag bad st-rec">Recording</span>') +
      `<div class="st-title">${esc(r.title)}</div><div class="st-say${r.phase_kind === "act" ? " is-act" : ""}">${esc(r.say || "")}</div>` +
      `<div class="st-ring${busy ? " is-busy" : r.wait || r.until ? " is-wait" : ""}" id="stRing"><span id="stLeft"></span></div>` +
      `<div class="st-dots" aria-label="${sw ? `Cycle ${r.cycle} of ${r.cycles}` : `Step ${r.phase} of ${r.phases}`}">${dots}</div>` +
      `<div class="st-then">${r.next ? `Then: ${esc(r.next)}` : ""}</div>` +
      `<div class="st-btns">${r.wait ? btn("done", "tick", r.until ? "Go on" : "Done", { primary: true, main: true, tip: "The space bar does the same." }) : ""}` +
      (r.stage === "check" ? "" : btn("stop", "stop", "Finish here", { tip: "Ends the test now and checks what was done so far." }) + btn("cancel", "x", "Cancel", { tip: "Ends the test without a result." }) +
        btn("mark", "flag", "Mark")) + "</div>";
  }

  function stepsHtml(t) {
    if (t.kind === "request") return "";
    const says = t.kind === "guide" ? t.steps.map((s) => s.say) : t.states.map((s) => s.say);
    return `<ol class="st-steps">${says.map((x) => `<li>${esc(x)}</li>`).join("")}</ol>`;
  }
  function askHtml(t, which) {
    const keys = t.ask && t.ask[which], list = keys ? fields(keys) : [];
    if (!list.length) return "";
    const names = list.map((f) => f.label.charAt(0).toLowerCase() + f.label.slice(1)).join(", ");
    const fresh = S.st.readings.filter((x) => x.t > Date.now() / 1000 - 1200).flatMap((x) => x.values).filter((v) => keys.includes(v.key));
    if (which === "start" && fresh.length) return notice("ok", "check", "Read: " + esc(fresh.slice(-list.length).map((v) => `${v.label} ${v.value} ${v.unit}`.trim()).join(", ")));
    return notice("info", "edit", `Read ${which === "start" ? "first" : "now"}: ${esc(names)}`, btn("read-for", "", "Type it in", { mini: which === "start", primary: which === "end", main: which === "end", id: keys.join(",") }));
  }
  function lastHtml(t) {
    const l = S.live.last;
    if (!l || (t && l.test === t.id)) return "";
    const k = look(l.state);
    return notice(k.tone || "muted", k.icon || "info", `<b>${esc(l.title)}.</b> ${esc(l.text)}`, btn("pick", "", "Show", { mini: true, id: l.test }));
  }
  function cardHtml() {
    if (S.askEnd) {
      const t = testOf(S.askEnd);
      if (t) return head(groupOf(t).name) + `<div class="st-title">${esc(t.title)}</div>` + lastHtml(null) + askHtml(t, "end") +
        `<div class="st-btns">${btn("ask-later", "", "Later")}</div>`;
      S.askEnd = null;
    }
    const t = current();
    if (!t) {
      const p = S.st.progress;
      return head("") + `<div class="st-end">${ico(p.check ? "alert" : "check")}<div class="st-title">${p.check ? `Every test is done, ${p.check} to check` : "Every test is done"}</div></div>` + lastHtml(null) +
        `<div class="st-btns">${btn("go", "arrow-right", "Review", { primary: true, main: true, id: "review" })}</div>`;
    }
    const s = stateOf(t.id), k = look(s.state), odd = s.state === "check" || s.state === "nochange", fin = FINISHED.includes(s.state);
    const rec = S.live.slots.length > 0, next = fin || odd ? testOf(nextTodo(t.id)) : null;
    const facts = [t.kind === "switch" ? `${t.cycles} times` : t.kind === "request" ? "Asks the car" : many(t.kind === "guide" ? t.steps.length : t.states.length, t.kind === "guide" ? "step" : "position"),
      "about " + dur(t.seconds), t.drive && "two people", t.once && "once a day"].filter(Boolean).join(" · ");
    const go = rec ? (o) => btn("start", fin || odd ? "undo" : "play", fin || odd ? "Do it again" : "Start", { id: t.id, ...o }) : (o) => btn("go", "plug", "Connect first", { id: "connection", ...o });
    let buttons;
    if (odd) buttons = go({ primary: true, main: true }) + btn("keep", "tick", "Keep as it is", { id: s.n, tip: "The result is right although the count is not. It is kept with grade C." }) +
      btn("absent", "x", "Really done", { id: s.n, tip: "It was done as asked, and nothing on this bus follows it." }) +
      (next ? btn("pick", "arrow-right", "Next", { id: next.id }) : "");
    else if (fin) buttons = (next ? btn("pick", "arrow-right", "Next: " + next.title, { primary: true, main: true, id: next.id }) : btn("go", "arrow-right", "Review", { primary: true, main: true, id: "review" })) + go({});
    else buttons = go({ primary: true, main: true }) + btn("skip", "skip-fwd", "Skip", { id: t.id, menu: true });
    return head(groupOf(t).name, (t.own ? iconBtn("own-remove", "trash", "Remove this test", { id: t.id }) : "") + iconBtn("prev", "chevron-up", "Previous test", { id: t.id }) + iconBtn("next", "chevron-down", "Next test", { id: t.id })) +
      lastHtml(t) +
      `<div class="st-title"${t.why ? ` data-tip="${esc(t.why)}"` : ""}>${esc(t.title)}</div><div class="ui-count">${facts}</div>` +
      (s.state !== "todo" ? notice(k.tone || "muted", k.icon || "info", `<b>${k.word}.</b> ${esc(s.reason || s.text)}`, s.n ? btn("attempt", "", "More", { mini: true, id: s.n, menu: true }) : "") : "") +
      (t.start ? `<div class="st-start"><span>Start with</span>${esc(t.start)}</div>` : "") +
      (t.safety ? notice("warn", "alert", esc(t.safety)) : "") + (fin ? "" : askHtml(t, "start")) + stepsHtml(t) +
      `<div class="st-btns">${buttons}<span class="spacer"></span>` +
      (t.pace === "auto" && (t.kind === "switch" || t.kind === "states" || t.kind === "level") ? `<span class="segbar segbar-sm" role="radiogroup" aria-label="Pace" data-tip="Slow gives more time for every step.">` +
        ["normal", "slow"].map((p) => `<button type="button" class="seg${S.pace === p ? " active" : ""}" role="radio" aria-checked="${S.pace === p}" data-do="pace" data-id="${p}">${cap(p)}</button>`).join("") + "</span>" : "") + "</div>";
  }
  /** The numbers that move: set in place, four times a second. */
  function ticks() {
    const r = S.live.test, ring = $("stRing");
    if (!ring || !r.running) return;
    const since = (performance.now() - S.at) / 1000;
    const left = r.left == null ? null : Math.max(0, r.left - since);
    ring.style.setProperty("--p", left == null || !r.hold ? "1" : String(Math.min(1, left / r.hold)));
    $("stLeft").textContent = r.stage === "check" ? "" : left == null ? mmss(r.elapsed + since) : left > 90 ? mmss(left) : String(Math.ceil(left));
  }

  async function start(id) {
    const t = testOf(id);
    if (!t) return;
    if (t.safety && !(await UI.confirm({ title: t.title, text: t.safety, action: "Start" }))) return;
    S.askEnd = null;
    S.test = id;
    if (await act("test/start", { id, pace: S.pace })) paintTests(true);
  }
  function step(id, by) {
    const list = all().filter(shown), i = list.findIndex((t) => t.id === id) + by;
    if (list[i]) pick(list[i].id);
  }
  function pick(id) {
    S.test = id;
    S.askEnd = null;
    if (S.tab !== "tests") goTab("tests");
    paintTests(true);
  }
  function skip(anchor, id) {
    const run = (reason) => act("test/skip", { id, reason }).then((r) => { if (r) { S.test = nextTodo(id); paintTests(true); } });
    UI.menu(anchor, "Skip because", S.opt.reasons.map((x) => ({ label: x, run: () => run(x) })).concat([{ label: "Another reason",
      run: async () => { const x = await UI.prompt({ title: "Skip this test", label: "Reason", action: "Skip" }); if (x) run(x); } }]));
  }
  function attemptMenu(anchor, n) {
    const a = S.st.tests.find((x) => x.n === n);
    if (!a) return;
    const items = [{ label: "Write a note", run: async () => { const x = await UI.prompt({ title: a.title, label: "Note", value: a.note || "", action: "Save" }); if (x) act("test/result", { n, what: "note", text: x }, "Note saved"); } }];
    if (a.files && Object.keys(a.files).length && a.kind !== "request") items.push({ label: "Check the recording again", run: () => act("test/recheck", { n }, "Checked again") });
    if (["check", "nochange"].includes(a.state)) items.push({ label: "Keep as it is", run: () => act("test/result", { n, what: "keep" }) });
    items.push({ label: "Put back to do", run: () => act("test/result", { n, what: "again" }) });
    UI.menu(anchor, a.title, items);
  }

  // ---- photos and readings -------------------------------------------------------------------------
  function paintPhotos() {
    const s = S.st, by = {};
    s.photos.forEach((p) => { (by[p.slot] = by[p.slot] || []).push(p); });
    $("stPhotoCount").textContent = s.photos.length || "";
    put($("stPhotos"), s.photo_slots.map((x) => {
      const got = by[x.key] || [], p = got[got.length - 1];
      return `<div class="st-ph${p ? " has" : x.need ? " is-need" : ""}" data-slot="${x.key}">` +
        `<button type="button" class="st-ph-img" data-do="${p ? "photo-open" : "photo-add"}" data-id="${p ? p.n : x.key}" aria-label="${esc((p ? "Show " : "Add ") + x.label)}">` +
        (p ? `<img src="/api/studio/photo/${p.n}" alt="" loading="lazy" />` : ico("camera")) + "</button>" +
        `<div class="st-ph-l"><span>${esc(x.label)}</span>${got.length > 1 ? `<button type="button" class="ui-count st-link" data-do="photo-list" data-id="${x.key}">${got.length} photos</button>` : ""}<span class="spacer"></span>` +
        `${p ? iconBtn("photo-add", "plus", "Add another", { id: x.key }) : x.need ? '<span class="tag">Needed</span>' : ""}</div></div>`;
    }).join(""));
    $("stReadCount").textContent = s.readings.length || "";
    put($("stReadings").tBodies[0], s.readings.slice().reverse().map((r) =>
      `<tr><td class="st-t">${clock(r.t)}</td><td class="cell-wrap">${r.values.map((v) => `${esc(v.label)} <b>${esc(v.value)}</b> ${esc(v.unit)}`).join(" · ")}${r.note ? `<span class="oem-variant">${esc(r.note)}</span>` : ""}</td>` +
      `<td>${esc(r.source)}${r.bus ? "" : ' <span class="tag warn" data-tip="Nothing was recorded at that moment, so this reading cannot be compared with the bus.">No bus</span>'}</td>` +
      `<td class="row-actions">${iconBtn("read-remove", "trash", "Remove", { id: r.n })}</td></tr>`).join("") || '<tr class="empty-row"><td colspan="4">No readings yet.</td></tr>');
  }
  async function addPhotos(slot, files) {
    let n = 0;
    for (const f of files) {
      const fd = new FormData();
      fd.append("slot", slot);
      fd.append("file", f);
      if (await send("photo", fd)) n++;
    }
    if (n) setStatus(many(n, "photo") + " added");
    poll();
  }
  function openPhoto(n) {
    const p = S.st.photos.find((x) => x.n === n);
    if (!p) return;
    S.photo = p;
    $("stPhotoTitle").textContent = p.label;
    $("stPhotoFacts").textContent = [p.taken || clock(p.t), size(p.size)].join(" · ");
    $("stPhotoBig").src = $("stPhotoGet").href = "/api/studio/photo/" + n;
    $("stPhotoBig").alt = p.label;
    $("stPhotoGet").download = p.file;
    if (!$("stPhotoDlg").open) $("stPhotoDlg").showModal();
  }
  async function beginReading(keys, after) {
    const r = await POST("/api/studio/reading/begin", {}).catch(() => null);
    if (!r || !r.ok) return void setStatus((r && r.error) || "This did not work", "bad");
    S.read = { key: r.key, keys, after, all: !keys };
    $("stReadAt").textContent = "Read at " + clock(Number(r.key));
    put($("stReadNote"), S.live.slots.some((x) => !x.silent) ? "" : warnLine("Nothing is recorded now. The numbers are kept, but not compared with the bus."));
    for (const id of ["stReadOtherL", "stReadOtherV", "stReadOtherU", "stReadText"]) $(id).value = "";
    readFields();
    $("stReadDlg").showModal();
    const first = $("stReadFields").querySelector("input");
    if (first) first.focus();
  }
  function readFields() {
    const d = S.read, was = {};
    $("stReadFields").querySelectorAll("[data-r]").forEach((n) => { was[n.dataset.r] = n.value; });
    const list = d.all ? S.st.reading_fields : fields(d.keys);
    $("stReadFields")._html = null;
    put($("stReadFields"), list.map((f) => `<label class="st-f"><span class="st-f-l">${esc(f.label)}${f.unit ? `, ${esc(f.unit)}` : ""}</span><input data-r="${f.key}" inputmode="decimal" autocomplete="off" value="${esc(was[f.key] || "")}" /></label>`).join(""));
    show("btnStReadMore", !d.all);
  }

  // ---- review ------------------------------------------------------------------------------------
  const DOT = { A: "tier-a", B: "tier-b", C: "tier-c" };
  async function paintReview() {
    const pane = $("stPane-review"), s = S.st;
    if (!pane._html) {
      put(pane, '<div class="toolbar" id="stOut"></div><div id="stJob"></div><div class="panel"><div class="panel-head"><span class="ph-t" data-tip="What would make this session better, the most useful first.">Still missing <span id="stMissCount" class="ui-count"></span></span></div><div id="stMissing"></div></div>' +
        '<div class="panel"><div class="panel-head"><span class="ph-t" data-tip="A: confirmed by something outside the test, such as two different readings. B: a guided test that went exactly as asked. C: seen, with something off. The DBC takes A and B.">Findings <span id="stFoundCount" class="ui-count"></span></span>' +
        `<span class="ph-tools">${btn("recheck-all", "refresh", "Check all again", { mini: true, tip: "Every test taught uCANdo which bits move by themselves. Checking again uses all of it for the early tests too." })}</span></div>` +
        '<div class="table-wrap"><table class="data-table" id="stFound"><thead><tr><th>In the DBC</th><th>Grade</th><th>Name</th><th>Where</th><th>Meaning</th><th>Found by</th><th>Known as</th></tr></thead><tbody></tbody></table></div></div>' +
        '<div class="panel"><div class="panel-head"><span class="ph-t">Every attempt <span id="stTryCount" class="ui-count"></span></span></div><div class="table-wrap h-50"><table class="data-table" id="stTries"><thead><tr><th class="num">No.</th><th>Time</th><th>Test</th><th>Result</th><th>Connection</th><th></th></tr></thead><tbody></tbody></table></div></div>' +
        '<div class="panel"><div class="panel-head"><span class="ph-t">What happened</span></div><div class="table-wrap h-50"><table class="data-table" id="stEvents"><tbody></tbody></table></div></div>');
      S.foundRev = -1;
    }
    $("stMissCount").textContent = s.missing.length || "";
    put($("stMissing"), s.missing.map((m) => `<button type="button" class="st-miss" data-do="miss" data-id="${esc(m.test || "")}" data-go="${m.go}"><span class="st-mark is-${m.level ? "muted" : "warn"}">${ico(m.level ? "info" : "alert")}</span><span>${esc(m.text)}</span><span class="spacer"></span>${ico("chevron-right")}</button>`).join("") ||
      `<div class="panel-body">${notice("ok", "check", "Nothing is missing")}</div>`);
    $("stTryCount").textContent = s.tests.length || "";
    put($("stTries").tBodies[0], s.tests.slice().reverse().map((a) => {
      const k = look(a.state);
      return `<tr class="${a.replaced ? "st-old" : ""}"><td class="num">${a.n}</td><td class="st-t">${clock(a.t0)}</td><td>${esc(a.title)}</td><td class="cell-wrap"><span class="tag ${k.tone === "muted" ? "" : k.tone}">${a.replaced ? "Replaced" : k.word}</span> ${esc(a.reason || a.text)}${a.note ? `<span class="oem-variant">${esc(a.note)}</span>` : ""}</td>` +
        `<td>${esc((a.taps || []).map((t) => (s.taps.find((x) => x.id === t) || {}).name).filter(Boolean).join(", "))}</td><td class="row-actions">${a.replaced || a.state === "stopped" ? "" : btn("attempt", "", "More", { mini: true, id: a.n, menu: true })}</td></tr>`;
    }).join("") || '<tr class="empty-row"><td colspan="6">No tests yet.</td></tr>');
    put($("stEvents").tBodies[0], s.events.map((e) => `<tr><td class="st-t">${esc(e.time.slice(11, 19))}</td><td class="cell-dim st-t">${esc(e.tap)}</td><td class="cell-wrap">${esc(e.text)}</td></tr>`).join(""));
    paintJob();
    if (S.foundRev === s.rev) return;
    S.foundRev = s.rev;
    const r = await api("/api/studio/findings").catch(() => null);
    if (!r || !r.ok || !S.st) return;
    S.found = r.findings;
    paintFound();
  }
  function paintFound() {
    const rows = S.found, body = $("stFound").tBodies[0];
    $("stFoundCount").textContent = rows.length || "";
    if (!typing(body)) {
      put(body, rows.map((f) => `<tr class="${f.out ? "st-old" : ""}"><td class="cell-center"><input type="checkbox" data-out="${esc(f.key)}" aria-label="In the DBC"${f.out ? "" : " checked"}${f.grade === "C" ? " disabled" : ""} /></td>` +
        `<td data-tip="${esc(f.why)}"><span class="st-grade"><span class="tdot ${DOT[f.grade]}"></span>${f.grade}</span></td>` +
        `<td><input class="st-name-in" data-name="${esc(f.key)}" value="${esc(f.name)}" maxlength="32" spellcheck="false" aria-label="Name" /></td>` +
        `<td class="mono">${f.answers.length > 1 ? `<select class="select-sm" data-pick="${esc(f.key)}" aria-label="Where">${f.answers.map((a, i) => `<option value="${i}"${i === f.pick ? " selected" : ""}>${esc(a.where)}</option>`).join("")}</select>` : esc(f.where)}</td>` +
        `<td class="cell-wrap">${esc(f.meaning) || "—"}</td><td>${esc(f.title)}${S.st.taps.length > 1 ? `<span class="oem-variant">${esc(f.tap_name)}</span>` : ""}</td><td>${esc(f.known) || "—"}</td></tr>`).join("") ||
        '<tr class="empty-row"><td colspan="7">Nothing found yet.</td></tr>');
    }
    const good = rows.some((f) => !f.out && f.grade !== "C"), files = Object.keys(S.st.recorded).length > 0;
    const link = (href, icon, text, on, extra = "download") => (on ? `<a class="btn btn-ico" href="${href}" ${extra}>${ico(icon)}<span>${text}</span></a>` : btn("none", icon, text, { off: true }));
    put($("stOut"), link("/api/studio/report.html", "file", "Open report", true, 'target="_blank" rel="noopener"') + link("/api/studio/report.xlsx", "download", "Download Excel", true) +
      link("/api/studio/dbc", "download", "Download DBC", good) + '<span class="tb-sep"></span>' +
      btn("to-signals", "trending", "Signal viewer", { off: !good, tip: "Loads the findings as a DBC: the values of this car, live." }) +
      btn("to-replay", "replay", "TX replay", { off: !files, menu: true, tip: "A scenario from this session: the car again, on the bench." }) +
      btn("to-cloud", "cloud", "Cloud check", { off: !files, menu: true, tip: "This session as the reference: did the device report what was on the bus?" }) +
      btn("profile", "database", "Save in OEM database", { off: !good, tip: "The next vehicle of this model is recognised by its bus and decoded at once." }));
  }
  function paintJob() {
    const j = S.live.job, box = $("stJob");
    if (box) put(box, !j ? "" : j.running ? notice("info", "refresh", esc(j.text)) : notice("bad", "alert", `${esc(j.text)}: ${esc(j.error)}`));
  }
  function filesMenu(anchor, run, all = S.st.taps) {
    const taps = all.length > 1 ? all : [{ id: null, name: "" }];
    UI.menu(anchor, "Which files", taps.flatMap((t) => [["recording", "Whole recording"], ["tests", "Tests only"]].map(([what, label]) =>
      ({ label: label + (t.name ? ", " + t.name : ""), run: () => run(what, t.id) }))));
  }

  // ---- sharing, comparing, the phone ---------------------------------------------------------------
  function openShare(id) {
    S.share = id;
    show("stShareAsk", true);
    show("stShareDone", false);
    show("btnStShareGo", true);
    $("stSharePrivate").checked = false;
    $("stShareRec").checked = true;
    shareOut();
    $("stShareDlg").showModal();
  }
  function shareOut() {
    const out = [];
    if (!$("stSharePrivate").checked) out.push("VIN, number plate, people, place, purpose and notes", "Photos that can show the number plate or the VIN", "The frames in which the car says its VIN");
    if (!$("stShareRec").checked) out.push("What was on the bus between the tests");
    put($("stShareOut"), out.length ? `<li class="st-out-h">Left out</li>` + out.map((x) => `<li>${x}</li>`).join("") : '<li class="st-out-h">Everything goes into the zip</li>');
  }
  async function makeZip() {
    const b = $("btnStShareGo");
    b.disabled = true;
    const r = await act("share", { id: S.share, private: $("stSharePrivate").checked, recordings: $("stShareRec").checked });
    b.disabled = false;
    if (!r) return;
    show("stShareAsk", false);
    show("stShareDone", true);
    show("btnStShareGo", false);
    put($("stShareDone"), notice("ok", "check", `<b>${esc(r.name)}</b>, ${size(r.size)}`) +
      (r.left_out.length ? `<ul class="st-out"><li class="st-out-h">Left out</li>${r.left_out.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>` : "") +
      `<div class="st-btns"><a class="btn btn-ico btn-primary" href="/api/studio/shared?name=${encodeURIComponent(r.name)}" download>${ico("download")}<span>Download</span></a>${btn("reveal", "folder", "Show in folder", { id: "_shared" })}</div>`);
    if (!S.st) loadHome();
  }
  async function openCompare(a, b) {
    if (!S.home || S.st) { const h = await api("/api/studio/sessions").catch(() => null); if (h && h.ok) S.home = h; }
    const rows = S.home.sessions, me = rows.find((s) => s.id === a), other = rows.filter((s) => s.id !== a);
    if (!other.length) return void setStatus("There is no other session to compare with");
    S.compare = a;
    $("stCompareA").textContent = me ? `${me.make} ${me.model}, ${me.date}, with` : "With";
    $("stCompareB").innerHTML = other.map((s) => `<option value="${esc(s.id)}"${s.id === b ? " selected" : ""}>${esc(`${s.make} ${s.model} ${s.variant}`.trim())}, ${esc(s.fuel)}, ${esc(s.date)}</option>`).join("");
    $("stCompareDlg").showModal();
    compare();
  }
  async function compare() {
    const r = await api(`/api/studio/compare?a=${encodeURIComponent(S.compare)}&b=${encodeURIComponent($("stCompareB").value)}`).catch(() => null);
    const box = $("stCompareOut");
    if (!r || !r.ok) return void put(box, badLine(esc((r && r.error) || "These sessions could not be compared")));
    const word = { same: ["ok", "Same place"], other: ["warn", "Different"], one: ["", "Only one"], none: ["", "—"] };
    const same = r.rows.filter((x) => x.verdict === "same").length;
    const head = (x) => (r.a.name === r.b.name ? x.date : `${x.name}, ${x.date}`);
    put(box, `<div class="st-cmp-sum">${same} at the same place · ${r.ids.both} IDs in both · ${r.ids.a.length} only in the first · ${r.ids.b.length} only in the second</div>` +
      `<div class="table-wrap h-50"><table class="data-table"><thead><tr><th>Test</th><th>${esc(head(r.a))}</th><th>${esc(head(r.b))}</th><th></th></tr></thead><tbody>` +
      (r.rows.map((x) => `<tr><td>${esc(x.title)}</td><td class="mono">${esc(x.at_a || look(x.a).word)}</td><td class="mono">${esc(x.at_b || look(x.b).word)}</td><td><span class="tag ${word[x.verdict][0]}">${word[x.verdict][1]}</span></td></tr>`).join("") ||
        '<tr class="empty-row"><td colspan="4">No tests in either.</td></tr>') + "</tbody></table></div>");
  }
  async function openPhone() {
    $("stPhoneDlg").showModal();
    put($("stPhoneBody"), "");
    let r = await api("/api/studio/phone").catch(() => null);
    if (r && !r.on) r = await POST("/api/studio/phone", { on: true }).catch(() => null);
    S.phone = r;
    S.phoneNet = 0;
    S.phoneFrom = Date.now();                                  // until a phone has been here: 0 then
    paintPhone(true);
  }
  function paintPhone(again) {
    const p = S.phone, live = S.live && S.live.phone;
    if (!p || !p.ok) {
      $("stPhoneState").hidden = true;
      return void put($("stPhoneBody"), p && p.error ? notice("bad", "alert", esc(p.error)) : "");
    }
    const here = live && live.here;
    $("stPhoneState").hidden = false;
    $("stPhoneState").className = "tag" + (here ? " ok" : "");
    $("stPhoneState").textContent = here ? "Phone connected" : "Waiting for the phone";
    show("btnStPhoneOff", p.on);
    if (here) S.phoneFrom = 0;
    if (Date.now() - (S.phoneAsked || 0) > 3000) {             // this PC may join the phone's hotspot while this is open
      S.phoneAsked = Date.now();
      api("/api/studio/phone").then((r) => {
        if (!r.ok || !r.on || r.urls.join() === S.phone.urls.join()) return;
        S.phone = r; S.phoneNet = 0; S.phoneFrom = Date.now();
        paintPhone(true);
      }).catch(() => {});
    }
    const late = $("stPhoneLate");
    if (late) put(late, p.urls.length && S.phoneFrom && Date.now() - S.phoneFrom > 15000
      ? notice("warn", "alert", "No phone has reached this PC yet. Switch on the phone's hotspot, connect this PC to it and scan again: the code here follows the network. An office Wi-Fi often keeps devices apart.") : "");
    if (!again) return;
    $("stPhoneBody")._html = null;
    put($("stPhoneBody"), !p.urls.length ? notice("warn", "alert", "This PC is on no network. Switch on the phone's hotspot and connect this PC to it: the code then appears here.")
      : `<div class="st-qr-l">Scan with the phone: this PC on its hotspot, or both on one Wi-Fi</div><div class="st-qr"><img src="/api/studio/phone/qr.svg?i=${S.phoneNet}&t=${Date.now()}" alt="The address as a QR code" /></div>` +
        (p.urls.length > 1 ? `<label class="ui-dlg-field">Network<select id="stPhoneNet">${p.urls.map((u, i) => `<option value="${i}"${i === S.phoneNet ? " selected" : ""}>${esc(u.split("/")[2].split(":")[0])}</option>`).join("")}</select></label>` : "") +
        `<div class="st-qr-l">Or type this in the phone's browser</div><div class="st-url mono">${esc(p.urls[S.phoneNet])}</div><div id="stPhoneLate"></div>`);
  }

  // ---- every button ------------------------------------------------------------------------------
  const DO = {
    none() {},
    new: () => openNew(), "new-cancel": () => { S.making = false; mode(); }, create,
    open: (b, id) => act("open", { id }), share: (b, id) => openShare(id),
    "upload-zip": () => $("stZipFile").click(),
    reveal: (b, id) => act("reveal", { text: id || "" }),
    folder(b) {
      const items = [{ label: "Show in folder", run: () => act("reveal", { text: "" }) },
        { label: "Change the folder", run: async () => {
          const f = await UI.prompt({ title: "Folder of the sessions", text: "Sessions that are already somewhere else stay there.", label: "Folder", value: S.home.folder, action: "Use this folder" });
          if (f && await act("folder", { text: f })) loadHome();
        } }];
      if (S.home.own_folder) items.push({ label: "Back to uCANdo's own folder", run: async () => { if (await act("folder", { text: "" })) loadHome(); } });
      UI.menu(b, "Sessions", items);
    },
    more(b, id) {
      const s = S.home.sessions.find((x) => x.id === id);
      UI.menu(b, `${s.make} ${s.model}`, [
        { label: "New session of this vehicle", run: async () => { const v = await carOf(id); if (v) openNew(v); } },
        ...(s.seconds ? [{ label: "TX replay", run: () => filesMenu(b, (what, tap) => mimic(what, tap, id), s.taps) }] : []),
        { label: "Compare", run: () => openCompare(id) }, { label: "Show in folder", run: () => act("reveal", { text: id }) },
        { label: "Remove", tone: "danger", run: async () => {
          if (!(await UI.confirm({ title: "Remove this session?", text: `${s.make} ${s.model}, ${s.date}. Its folder moves to _removed beside the other sessions; nothing is deleted.`, action: "Remove", tone: "danger" }))) return;
          if (await act("remove", { id }, "Moved to _removed")) loadHome();
        } }]);
    },
    async close() {
      if (S.live.slots.length && !(await UI.confirm({ title: "Close the session?", text: "The recording stops and is saved, and the adapter is disconnected.", action: "Close session" }))) return;
      if (await act("close")) { S.st = null; await loadHome(); }
    },
    async mark() {
      const at = clock(Date.now() / 1000);
      if (!(await act("mark", {}, "Marked at " + at)) || S.live.test.running) return;
      const text = await UI.prompt({ title: "Marked at " + at, label: "What happened", action: "Save" });
      if (text) act("mark", { text: `${at}: ${text}` });
    },
    phone: openPhone, go: (b, id) => goTab(id), miss: (b, id) => (id ? pick(id) : goTab(b.dataset.go)),
    "compare-known": (b, id) => openCompare(S.st.id, id),
    devices: loadDevices_, connect: (b, id) => connect(id), "find-rate": findRate,
    "record-this": async () => { if (await act("record", { tap: tapOf(connRead()) }, "Recording")) { $("stConnForm").replaceChildren(); paintConnection(); } },
    "check-bus": (b, id) => act("check", { slot: Number(id) }), disconnect: (b, id) => act("disconnect", { slot: Number(id) }, "Recording saved"),
    reconnect(b, id) { S.connFor = id; $("stConnForm").replaceChildren(); $("stConnForm")._html = null; paintConnForm(true); $("stConnForm").scrollIntoView({ block: "nearest" }); },
    pick: (b, id) => pick(id), prev: (b, id) => step(id, -1), next: (b, id) => step(id, 1), start: (b, id) => start(id),
    done: () => act("test/done"), stop: () => act("test/stop"), cancel: () => act("test/cancel"), skip,
    keep: (b, id) => act("test/result", { n: Number(id), what: "keep" }).then(() => paintTests()),
    absent: (b, id) => act("test/result", { n: Number(id), what: "absent" }).then(() => paintTests()),
    attempt: (b, id) => attemptMenu(b, Number(id)), pace: (b, id) => { S.pace = id; paintStage(); },
    voice() { S.voice = !S.voice; UI.store.set("studio.voice", S.voice ? "1" : "0"); if (S.voice) speak("Voice is on"); else if (window.speechSynthesis) speechSynthesis.cancel(); paintStage(); },
    own() { $("stOwnForm").reset(); $("stOwnDlg").showModal(); $("stOwnTitle").focus(); },
    async "own-remove"(b, id) {
      if (await UI.confirm({ title: "Remove this test?", text: "It leaves the list. What was recorded with it stays in the session.", action: "Remove", tone: "danger" })) { S.test = null; act("test/remove", { id }); }
    },
    "ask-later"() { S.test = nextTodo(S.askEnd); S.askEnd = null; paintTests(true); },
    read: () => beginReading(null), "read-for": (b, id) => beginReading(id.split(","), S.askEnd),
    async "read-remove"(b, id) {
      if (await UI.confirm({ title: "Remove this reading?", text: "It is no longer used to find signals.", action: "Remove", tone: "danger" })) act("reading/remove", { n: Number(id) });
    },
    "photo-add"(b, id) { S.slot = id; $("stPhotoFile").click(); },
    "photo-open": (b, id) => openPhoto(Number(id)),
    "photo-list"(b, id) { UI.menu(b, "Photos", S.st.photos.filter((p) => p.slot === id).map((p) => ({ label: p.taken || clock(p.t), sub: size(p.size), run: () => openPhoto(p.n) }))); },
    "recheck-all": () => act("test/recheck", { n: 0 }),
    "to-signals": async () => { const r = await act("to/signals"); if (r) { openView("signals"); setStatus("The findings are in the Signal viewer"); } },
    "to-replay": (b) => filesMenu(b, (what, tap) => mimic(what, tap)),
    "to-cloud": (b) => filesMenu(b, async (what, tap) => { setStatus("Reading the files"); const r = await act("to/cloud", { what, tap }); if (r) { openView("cloud"); setStatus("This session is a reference now"); } }),
    profile: async () => { const r = await act("profile"); if (r) setStatus(`Saved in the OEM database: ${r.name}` + (r.left.length ? `. Left out: ${r.left.join(", ")}` : "")); },
  };
  /** The car again, on the bench: a session as a TX replay scenario, loaded and ready to play. */
  async function mimic(what, tap, id) {
    setStatus("Reading the recording");
    const r = await act("to/replay", { what, tap, id });
    if (!r) return;
    openView("replay");
    await refreshScenarios(r.name);
    if (await loadScenario(r.name)) setStatus("Ready to play: " + r.name + (r.unfinished ? ". The part still being recorded is not in it" : ""));
  }
  /** The vehicle of an earlier session, for a new one of the same car. Opening it is the one way to its details. */
  async function carOf(id) {
    const r = await POST("/api/studio/vehicle-of", { id }).catch(() => null);
    if (!r || !r.ok) { setStatus((r && r.error) || "This did not work", "bad"); return null; }
    return r.vehicle;
  }

  // ---- wiring ------------------------------------------------------------------------------------
  const root = $("view-studio");
  const pressed = (e) => {
    const b = e.target.closest("[data-do]");
    if (!b || b.disabled || e.target.closest("a[href]")) return;
    const f = DO[b.dataset.do];
    if (f) f(b, b.dataset.id);
  };
  root.addEventListener("click", pressed);
  $("stShareDlg").addEventListener("click", pressed);
  document.querySelectorAll("dialog[id^=st]").forEach((d) => d.addEventListener("click", (e) => { if (e.target.closest("[data-close]")) d.close(); }));
  root.addEventListener("change", (e) => {
    const n = e.target, d = n.dataset;
    if (n.closest("#stNewForm")) formSync($("stNewForm"));
    else if (n.closest("#stVehForm")) { formSync($("stVehForm")); saveVehicle(); }
    else if (n.id === "stAllow") allow(n.checked);
    else if (d.tap) act("tap", { tap: { id: d.tap, [d.k]: n.value.trim() } });
    else if (d.c === "tap") { S.connFor = n.value || null; n.blur(); $("stConnForm").replaceChildren(); $("stConnForm")._html = null; paintConnForm(true); }
    else if (d.out) act("finding", { key: d.out, out: !n.checked });
    else if (d.name) act("finding", { key: d.name, name: n.value.trim() });
    else if (d.pick) act("finding", { key: d.pick, pick: Number(n.value) });
  });
  for (const kind of ["input", "change"]) root.addEventListener(kind, (e) => { if (e.target.value && e.target.classList.contains("is-missing")) { e.target.classList.remove("is-missing"); e.target.removeAttribute("aria-invalid"); } });
  root.addEventListener("focusout", () => setTimeout(() => { if (S.st && state.view === "studio") paint(); }, 0));
  $("stSearch").addEventListener("input", () => { clearTimeout(homeTimer); homeTimer = setTimeout(loadHome, 200); });
  $("stZipFile").addEventListener("change", async (e) => {
    const f = e.target.files[0];
    e.target.value = "";
    if (!f) return;
    setStatus("Reading the zip");
    const fd = new FormData();
    fd.append("file", f);
    if (await send("upload", fd)) { setStatus("The session is in the list"); loadHome(); }
  });
  $("stPhotoFile").addEventListener("change", (e) => {
    const files = [...e.target.files];
    e.target.value = "";
    if (files.length) addPhotos(S.slot, files);
  });
  $("stPhotos").addEventListener("error", (e) => { if (e.target.tagName === "IMG") { const b = e.target.parentNode; e.target.remove(); b.insertAdjacentHTML("beforeend", ico("file")); } }, true);
  for (const kind of ["dragover", "dragleave", "drop"]) $("stPhotos").addEventListener(kind, (e) => {
    const slot = e.target.closest(".st-ph");
    if (kind !== "dragleave") e.preventDefault();
    if (slot) slot.classList.toggle("is-over", kind === "dragover");
    if (kind === "drop" && slot && e.dataTransfer.files.length) addPhotos(slot.dataset.slot, [...e.dataTransfer.files]);
  });
  $("btnStPhotoDel").addEventListener("click", async () => {
    if (!(await UI.confirm({ title: "Remove this photo?", text: "The file is deleted from the session folder.", action: "Remove", tone: "danger" }))) return;
    if (await act("photo/remove", { n: S.photo.n })) $("stPhotoDlg").close();
  });
  $("btnStReadMore").addEventListener("click", () => { S.read.all = true; readFields(); });
  $("stReadForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const values = {}, d = S.read;
    $("stReadFields").querySelectorAll("[data-r]").forEach((n) => { if (n.value.trim()) values[n.dataset.r] = n.value.trim(); });
    const other = $("stReadOtherV").value.trim() ? [{ label: $("stReadOtherL").value.trim() || "Other", value: $("stReadOtherV").value.trim(), unit: $("stReadOtherU").value.trim() }] : [];
    if (!(await act("reading", { key: d.key, values, other, source: $("stReadFrom").value, note: $("stReadText").value.trim() }, "Reading saved"))) return;
    $("stReadDlg").close();
    if (d.after && S.askEnd === d.after) { S.test = nextTodo(d.after); S.askEnd = null; }
    paint();
  });
  $("stOwnForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const r = await act("test/add", { title: $("stOwnTitle").value, states: $("stOwnStates").value, start: $("stOwnStart").value, cycles: Number($("stOwnCycles").value) || 5, pace: $("stOwnPace").value });
    if (!r) return;
    $("stOwnDlg").close();
    pick(r.id);
  });
  $("stSharePrivate").addEventListener("change", shareOut);
  $("stShareRec").addEventListener("change", shareOut);
  $("btnStShareGo").addEventListener("click", makeZip);
  $("stCompareB").addEventListener("change", compare);
  $("stPhoneBody").addEventListener("change", (e) => { if (e.target.id === "stPhoneNet") { S.phoneNet = Number(e.target.value); paintPhone(true); } });
  $("btnStPhoneOff").addEventListener("click", async () => { await act("phone", { on: false }, "The phone is switched off"); $("stPhoneDlg").close(); });
  // the space bar is the large button: a hand with a seat belt in it finds it without looking
  document.addEventListener("keydown", (e) => {
    if (e.code !== "Space" || e.repeat || state.view !== "studio" || !S.st || S.tab !== "tests" || document.querySelector("dialog[open]") || document.getElementById("ui-menu-open")) return;
    const on = e.target;
    if (/^(INPUT|SELECT|TEXTAREA)$/.test(on.tagName) || (on.closest("button") && !on.closest("#stStage"))) return;
    const b = $("stStage").querySelector("[data-main]");
    if (b) { e.preventDefault(); b.click(); }
  });

  return {
    open() { if (!S.live || !S.live.open) loadHome(); poll(); if (S.st) goTab(S.tab); },
    poll,
  };
})();
