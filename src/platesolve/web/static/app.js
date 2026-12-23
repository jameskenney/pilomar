// Pi-lomar web page. No libraries: works with no internet at a dark site.
"use strict";

const $ = (id) => document.getElementById(id);
const store = {
  get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* private mode */ } },
};
let pin = store.get("pilomar-pin") || "";
let status = null;
let busyNow = false;

// ---------------------------------------------------------------- talking to Pi-lomar

async function post(action, body = {}) {
  const res = await fetch("/api/" + action, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Pilomar": "1", "X-Pilomar-Pin": pin },
    body: JSON.stringify(body),
  });
  let data = {};
  try { data = await res.json(); } catch (e) { /* empty */ }
  if (res.status === 401 && data.pin) {
    const entered = await askPin();
    if (entered === null) return null;
    pin = entered; store.set("pilomar-pin", pin);
    return post(action, body);
  }
  if (res.status === 409 && data.confirm === "session") {
    if (await askConfirm(data.error)) return post(action, { ...body, session_complete: true });
    toast("Kept the current session.");
    return null;
  }
  if (!res.ok) { toast(data.error || ("Error " + res.status), true); return null; }
  if (data.job) toast("Started: " + data.job.name);
  else if (data.message) toast(data.message);
  refresh();
  return data;
}

function toast(text, bad = false) {
  const t = $("toast");
  t.textContent = text;
  t.classList.toggle("bad", bad);
}

function askConfirm(text) {
  return new Promise((resolve) => {
    const d = $("confirm");
    $("confirm-text").textContent = text;
    const done = (v) => { d.close(); $("confirm-yes").onclick = $("confirm-no").onclick = null; resolve(v); };
    $("confirm-yes").onclick = () => done(true);
    $("confirm-no").onclick = () => done(false);
    d.showModal();
  });
}

function askYes(text, yesLabel) {
  return new Promise((resolve) => {
    const d = $("confirm");
    const yes = $("confirm-yes"), no = $("confirm-no");
    const labels = [yes.textContent, no.textContent];
    $("confirm-text").textContent = text;
    yes.textContent = yesLabel; no.textContent = "Cancel";
    const done = (v) => { d.close(); yes.onclick = no.onclick = null; [yes.textContent, no.textContent] = labels; resolve(v); };
    yes.onclick = () => done(true);
    no.onclick = () => done(false);
    d.showModal();
  });
}

function askPin() {
  return new Promise((resolve) => {
    const d = $("pin");
    $("pin-input").value = "";
    d.onclose = () => { d.onclose = null; resolve(d.returnValue === "ok" ? $("pin-input").value : null); };
    d.showModal();
  });
}

// ---------------------------------------------------------------- the sky dial

const SVG = "http://www.w3.org/2000/svg";
function el(name, attrs, parent) {
  const e = document.createElementNS(SVG, name);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  if (parent) parent.appendChild(e);
  return e;
}
// Seen from above, like a map: north up, east right, horizon at the edge, overhead in the middle.
function xy(az, alt) {
  const r = (90 - Math.max(-5, Math.min(90, alt))) / 90 * 100;
  const a = az * Math.PI / 180;
  return [r * Math.sin(a), -r * Math.cos(a)];
}

let markers = {};
function drawDialFrame() {
  const svg = $("dial");
  el("circle", { cx: 0, cy: 0, r: 100, class: "horizon" }, svg);
  for (const alt of [30, 60]) {
    el("circle", { cx: 0, cy: 0, r: (90 - alt) / 90 * 100, class: "ring" }, svg);
    const t = el("text", { x: 2, y: -(90 - alt) / 90 * 100 - 1.5, class: "alt-label" }, svg);
    t.textContent = alt + "°";
  }
  for (let az = 0; az < 360; az += 30) {
    const [x1, y1] = xy(az, 0), [x2, y2] = xy(az, 6);
    el("line", { x1, y1, x2, y2, class: "tick" }, svg);
  }
  markers.sun = el("circle", { r: 4, class: "sun", visibility: "hidden" }, svg);
  markers.moon = el("circle", { r: 3.2, class: "moon", visibility: "hidden" }, svg);
  markers.target = el("circle", { r: 5.5, class: "target", visibility: "hidden" }, svg);
  markers.solveLine = el("line", { class: "solve-line", visibility: "hidden" }, svg);
  markers.solve = el("circle", { r: 1.8, class: "solve", visibility: "hidden" }, svg);
  markers.cam = el("g", { class: "cam" }, svg);
  markers.field = el("rect", { class: "field" }, markers.cam);
  el("circle", { r: 3.2, class: "camera" }, markers.cam);
  el("circle", { r: 1, class: "camera-dot" }, markers.cam);
  // Compass letters last, so they sit on top of the camera's field box.
  [["N", 0], ["E", 90], ["S", 180], ["W", 270]].forEach(([n, az]) => {
    // Fixed radius outside the horizon ring, clear of the camera box drawn at the horizon.
    const a = az * Math.PI / 180, x = 121 * Math.sin(a), y = -121 * Math.cos(a);
    const t = el("text", { x, y, class: "compass" + (n === "N" ? " compass-n" : "") }, svg);
    t.textContent = n;
  });
}

function place(m, az, alt) {
  if (az === undefined || alt === undefined || az === null || alt === null || alt < -5) {
    m.setAttribute("visibility", "hidden"); return null;
  }
  const [x, y] = xy(az, alt);
  m.setAttribute("cx", x); m.setAttribute("cy", y);
  m.setAttribute("visibility", "visible");
  return [x, y];
}

function drawDial(st) {
  place(markers.sun, st.sun && st.sun.az_deg, st.sun && st.sun.alt_deg);
  place(markers.moon, st.moon && st.moon.az_deg, st.moon && st.moon.alt_deg);
  const t = st.target || {};
  place(markers.target, t.az_deg, t.alt_deg);
  if (st.az_deg !== undefined) {
    const [x, y] = xy(st.az_deg, st.alt_deg);
    markers.cam.style.transform = `translate(${x}px, ${y}px)`;
    // Field of view: 22.7° x 17° for the 16 mm lens; drawn to the dial's scale.
    const sol = st.last_solution && st.last_solution.solution;
    const w = ((sol && sol.fov_width_deg) || 22.7) / 90 * 100, h = ((sol && sol.fov_height_deg) || 17) / 90 * 100;
    const f = markers.field;
    f.setAttribute("x", -w / 2); f.setAttribute("y", -h / 2); f.setAttribute("width", w); f.setAttribute("height", h);
    f.setAttribute("rx", 1.5);
    f.setAttribute("transform", `rotate(${st.az_deg})`);
  }
  const err = st.last_solution && st.last_solution.error;
  const p = err ? place(markers.solve, err.actual_az, err.actual_alt) : place(markers.solve, null, null);
  if (p && st.az_deg !== undefined) {
    const [cx, cy] = xy(st.az_deg, st.alt_deg);
    Object.entries({ x1: cx, y1: cy, x2: p[0], y2: p[1] }).forEach(([k, v]) => markers.solveLine.setAttribute(k, v));
    markers.solveLine.setAttribute("visibility", "visible");
  } else markers.solveLine.setAttribute("visibility", "hidden");
}

// ---------------------------------------------------------------- status

function fmt(v, d = 2) { return (v === undefined || v === null) ? "–" : Number(v).toFixed(d); }

function render(st) {
  status = st;
  $("pos-az").textContent = fmt(st.az_deg);
  $("pos-alt").textContent = fmt(st.alt_deg);
  const t = st.target;
  let line = "No target";
  if (t) {
    line = "Target " + t.name;
    if (t.alt_deg !== undefined) line += t.alt_deg > 0 ? `, ${fmt(t.alt_deg, 1)}° up` : ", below the horizon";
  }
  if (st.session_images) line += ". This session: " + st.session_images;
  $("target-line").textContent = line;

  const busy = st.busy;
  busyNow = !!busy;
  const bl = $("busy-line");
  bl.hidden = !busy && !st.restart_required && st.camera_enabled !== false;
  bl.textContent = st.restart_required ? "Pi-lomar needs a restart before it can move (settings were changed)."
    : busy === "terminal" ? "Pi-lomar's terminal is in use. Controls here wait until it's back at the main menu."
    : busy ? "Working: " + busy.replace(/^web: /, "")
    : st.camera_enabled === false ? "Pi-lomar's camera is disabled: pictures will be simulated star fields." : "";
  document.querySelectorAll("[data-action],[data-nudge],#goto-form button").forEach((b) => { b.disabled = busyNow; });

  $("obs-keys").hidden = !st.observation_running;
  $("auto-centre").checked = !!st.auto_centre;

  $("stop").disabled = !busy && !st.observation_running && !(st.job && st.job.state === "running")
    && !(st.focus && st.focus.running);
  const job = st.job;
  if (job) {
    $("job-title").textContent = job.name + (job.state === "running" ? "…" : "");
    const m = $("job-message");
    m.textContent = job.state === "running"
      ? (job.progress || "Running since " + job.started.slice(11, 19) + " UTC") : job.message;
    m.className = "job-message " + job.state;
    const log = $("job-log");
    const lines = job.log.slice().reverse();
    if (log.dataset.n !== String(job.log.length) || log.dataset.id !== String(job.id)) {
      log.replaceChildren(...lines.map((l) => { const li = document.createElement("li"); li.textContent = l; return li; }));
      log.dataset.n = job.log.length; log.dataset.id = job.id;
    }
  }

  const ls = st.last_solution;
  const fig = $("solved");
  if (ls) {
    fig.hidden = false;
    const img = $("solved-img");
    const src = "/solution-picture?t=" + encodeURIComponent(ls.time + (ls.annotated || ""));
    if (img.dataset.src !== src) { img.src = src; img.dataset.src = src; }
    const s = ls.solution || {};
    let cap = `Solved ${ls.time.slice(11, 19)} UTC: centre RA ${fmt(s.ra_deg, 3)}°, Dec ${fmt(s.dec_deg, 3)}°, field ${fmt(s.fov_width_deg, 1)}° × ${fmt(s.fov_height_deg, 1)}°.`;
    if (ls.error) cap += ` Off by ${fmt(ls.error.separation_deg, 3)}°.`;
    $("solved-caption").textContent = cap;
  } else fig.hidden = true;

  if (st.gps) {
    $("gps-box").hidden = false;
    const g = st.gps;
    $("gps-line").textContent = g.has_fix
      ? `GPS fix: ${fmt(g.lat_deg, 4)}°, ${fmt(g.lon_deg, 4)}° from ${g.satellites ?? "?"} satellites` +
        (g.clock_offset_s !== undefined && g.clock_offset_s !== null ? `. Pi clock is ${fmt(g.clock_offset_s, 1)} s off.` : ".")
      : "GPS: waiting for a fix" + (g.error ? ` (${g.error})` : "");
  }
  drawDial(st);
  renderFocus(st.focus);
  renderObserve(st);
  renderTools(st);
  renderAsk(st);
  renderStatusItems(st);
  renderStorage(st);
}

// ---------------------------------------------------------------- live focus meter

function focusFill(w) {  // Same scale as the terminal's bar: full at 1.5 px, empty at 15 px.
  if (w === null || w === undefined) return 0;
  const lo = Math.log(1.5), hi = Math.log(15);
  return Math.max(0, Math.min(1, (hi - Math.log(Math.max(w, 0.01))) / (hi - lo)));
}

function renderFocus(f) {
  const running = !!(f && f.running);
  $("f-start").disabled = running || busyNow;
  $("f-stop").disabled = !running;
  const busy = status && status.busy;
  const why = !running && busy === "terminal"
    ? "Pi-lomar's terminal is in use. Go back to its main menu, then press Start."
    : !running && busy ? "Waiting for: " + busy.replace(/^web: /, "") + "." : "";
  if (!f) { $("f-info").textContent = why; return; }
  const shown = f.smooth_px !== undefined ? f.smooth_px : f.width_px;
  $("f-width").textContent = shown === null ? "–" : fmt(shown, 2);
  $("f-trend").textContent = running ? (f.guide || "Waiting for stars…") : "Stopped.";
  $("f-trend").className = "focus-trend " + (running ? (f.guide_kind || "") : "");
  renderSteps(f, running);
  $("f-fill").style.width = (focusFill(f.width_px) * 100).toFixed(1) + "%";
  const mark = $("f-best-mark");
  mark.hidden = f.best_px === null;
  if (f.best_px !== null) mark.style.left = (focusFill(f.best_px) * 100).toFixed(1) + "%";
  $("f-best").textContent = f.best_px === null ? "–" : fmt(f.best_px, 2);
  $("f-best-n").textContent = f.best_px === null ? "" : `(reading ${f.best_n} of ${f.n})`;
  $("f-info").textContent = why || (`${f.stars} stars measured · ${f.source}${f.exposure_s ? `, ${f.exposure_s} s` : ""}` + (f.n ? ` · ${f.n} readings` : ""));
  const frame = $("f-frame");
  if (f.frame) {
    const src = "/focus-frame.jpg?n=" + f.started + "-" + f.frame_n;
    if (frame.dataset.src !== src) { frame.src = src; frame.dataset.src = src; }
    frame.hidden = false;
    $("f-frame-empty").hidden = true;
    frame.parentElement.classList.add("has-frame");  // The box then hugs the picture, so the tap mark lines up.
  }
  showFocusZoom(f.frame_n);
}

// Step by step: which way the ring was turned, the V of measurements, and the star now beside its best.
function renderSteps(f, running) {
  const s = f.steps || { points: [], verdict: "", kind: "" };
  const v = $("f-verdict");
  const starsSeen = f.width_px !== null && f.width_px !== undefined;
  v.textContent = running ? (s.points.length || s.busy || starsSeen ? s.verdict : f.guide || "Waiting for stars…")
    : s.points.length ? "Stopped. " + s.verdict : "Point at a patch of sky with plenty of stars, then press Start.";
  v.className = "focus-verdict " + (running ? s.kind : "");
  document.querySelectorAll("[data-turned]").forEach((b) => {
    const none = b.dataset.turned === "none";
    b.hidden = !none && !s.points.length;
    if (none) b.textContent = s.points.length ? "Measure again" : "Measure here";
    b.disabled = !running || s.busy;
  });
  $("f-clear").hidden = !running || !s.points.length;
  drawV(s);
  for (const [id, name] of [["f-now", "now"], ["f-bestimg", "best"]]) {
    const img = $(id);
    img.hidden = !f.pair;
    const src = `/focus-${name}.jpg?n=${f.started}-${name === "now" ? f.n : s.points.length + "-" + s.best + "-" + f.best_n}`;
    if (f.pair && img.dataset.src !== src) { img.src = src; img.dataset.src = src; }
  }
}

function drawV(s) {
  const svg = $("f-v"), P = s.points || [];
  svg.parentElement.hidden = !P.length;
  if (!P.length) { svg.innerHTML = ""; return; }
  const W = 320, H = 170, L = 34, R = 14, T = 24, B = 26;
  const xs = P.map((p) => p.x), ws = P.map((p) => p.w);
  const x0 = Math.min(...xs) - 1, x1 = Math.max(...xs) + 1;
  const top = Math.max(...ws) * 1.08, low = Math.min(...ws) * 0.85, span = Math.max(top - low, 0.5);
  const X = (x) => L + (x - x0) / (x1 - x0) * (W - L - R);
  const Y = (w) => T + (top - w) / span * (H - T - B);
  let out = "";
  for (const w of [Math.min(...ws), Math.max(...ws)]) {
    out += `<line class="grid" x1="${L}" x2="${W - R}" y1="${Y(w).toFixed(1)}" y2="${Y(w).toFixed(1)}"/>` +
      `<text x="${L - 5}" y="${(Y(w) + 4).toFixed(1)}" text-anchor="end">${w.toFixed(1)}</text>`;
    if (Math.max(...ws) - Math.min(...ws) < span * 0.12) break;
  }
  if (s.fit) {
    const c = [];
    for (let i = 0; i <= 40; i++) {
      const x = Math.min(...xs) + (Math.max(...xs) - Math.min(...xs)) * i / 40;
      const w = Math.sqrt(s.fit.low + s.fit.a * (x - s.fit.x0) ** 2);
      c.push(`${X(x).toFixed(1)},${Math.min(H - B, Math.max(T, Y(w))).toFixed(1)}`);
    }
    out += `<polyline class="curve" points="${c.join(" ")}"/>`;
  }
  P.forEach((p, i) => {
    const kind = i === P.length - 1 ? "last" : i === s.best ? "best" : "";
    out += `<line class="err" x1="${X(p.x).toFixed(1)}" x2="${X(p.x).toFixed(1)}" y1="${Y(p.w + p.err).toFixed(1)}" y2="${Y(p.w - p.err).toFixed(1)}"/>` +
      `<circle class="${kind}" cx="${X(p.x).toFixed(1)}" cy="${Y(p.w).toFixed(1)}" r="${kind === "last" ? 7 : 5}"/>`;
  });
  out += `<text x="${L}" y="${H - 6}">◀ left</text><text x="${W - R}" y="${H - 6}" text-anchor="end">right ▶</text>` +
    `<text class="you" x="${X(P[P.length - 1].x).toFixed(1)}" y="${(Y(P[P.length - 1].w) - 12).toFixed(1)}" text-anchor="middle">you</text>`;
  svg.innerHTML = out;
}

// Tap the live picture to enlarge that spot.
let focusZoom = null, focusN = 0;
function showFocusZoom(n) {
  if (n !== undefined) focusN = n;
  const img = $("f-star"), mark = $("f-mark");
  mark.hidden = $("f-tapbox").hidden = !focusZoom;
  if (!focusZoom) return;
  const src = `/focus-zoom.jpg?x=${focusZoom.x.toFixed(4)}&y=${focusZoom.y.toFixed(4)}&n=${focusN}`;
  mark.style.left = (focusZoom.x * 100).toFixed(2) + "%";
  mark.style.top = (focusZoom.y * 100).toFixed(2) + "%";
  if (img.dataset.src !== src) { img.src = src; img.dataset.src = src; }
}

// While focusing, ask for just the meter several times a second; the full status comes more slowly.
let focusTimer = null;
async function focusTick() {
  clearTimeout(focusTimer);
  if ($("view-focus").hidden || !status || !status.focus || !status.focus.running) return;
  try {
    const res = await fetch("/api/focus", { cache: "no-store" });
    if (res.ok) { const f = await res.json(); if (f.started) { status.focus = f; renderFocus(f); } }
  } catch (e) { /* the full status call reports lost links */ }
  focusTimer = setTimeout(focusTick, 300);
}
async function focusStep(turned) {
  const r = await post("focus-step", { turned });
  if (r && r.result) { status.focus = r.result; renderFocus(r.result); }
}
function pickFocusSpot(ev) {
  const r = ev.currentTarget.getBoundingClientRect();
  focusZoom = { x: Math.min(Math.max((ev.clientX - r.left) / r.width, 0), 1),
                y: Math.min(Math.max((ev.clientY - r.top) / r.height, 0), 1) };
  showFocusZoom();
}

// ---------------------------------------------------------------- web app: Observe and Tools

let sessionDirty = false;
const SESSION_FIELDS = { "s-exposure": "exposure_s", "s-gain": "gain", "s-batch": "batch_size", "s-control": "control_batch_size" };

// Settings typed in but not applied yet: compared with what Pi-lomar really uses, so typing the old value back
// clears it, and a change that was refused still shows. A blank box means "leave it as it is".
function pendingSettings() {
  const ses = (status && status.session) || {};
  return Object.keys(SESSION_FIELDS).filter((id) => {
    const now = ses[SESSION_FIELDS[id]];
    const v = $(id).value.trim();
    return now !== undefined && now !== null && v !== "" && Number(v) !== Number(now);
  });
}

function showPending() {
  const job = status && status.job;
  const applying = !!(job && job.state === "running" && job.name === "Session settings");
  const pending = pendingSettings();
  const b = $("s-apply");
  b.classList.toggle("primary", pending.length > 0 && !applying);
  setText("s-apply", applying ? "Applying…" : pending.length ? "Apply changes" : "Apply");
  for (const id of Object.keys(SESSION_FIELDS)) $(id).classList.toggle("pending", pending.includes(id));
  const preset = $("s-gain-preset");
  if (document.activeElement !== preset) {  // Show the preset that matches the Gain box, if one does.
    const match = [...preset.options].find((o) => o.value && Number(o.value) === Number($("s-gain").value));
    preset.value = match ? match.value : "";
  }
  return pending.length > 0;
}
let answeredKey = "";

function lightCount(text) { const m = /light=(\d+)/.exec(text || ""); return m ? Number(m[1]) : 0; }

function renderObserve(st) {
  const t = st.target;
  $("obs-target").textContent = t
    ? "Target " + t.name + (t.alt_deg !== undefined ? (t.alt_deg > 0 ? `, ${fmt(t.alt_deg, 1)}° up` : ", below the horizon") : "")
    : "No target yet: choose one on the Sky tab.";
  const job = st.job;
  const running = !!st.observation_running;
  const webObs = !!(job && job.state === "running" && job.name === "Observation");
  const ses = st.session || {};
  const n = lightCount(st.session_images);
  const otherJob = job && job.state === "running" && job.name !== "Observation" ? job : null;
  $("obs-progress").textContent = running
    ? `${n}${ses.batch_size ? " of " + ses.batch_size : ""} light frames` + (ses.exposure_s ? ` · ${ses.exposure_s} s each` : "")
    : webObs ? "Starting…"
    : otherJob ? (otherJob.progress || "Working: " + otherJob.name + "…")
    : "Ready to begin";
  $("obs-start").disabled = busyNow || running;
  $("obs-stop").disabled = !running && !webObs;
  $("obs-keys-2").hidden = !running;
  const gd = st.guiding || {};
  if (document.activeElement !== $("guiding")) $("guiding").checked = !!gd.enabled;
  $("obs-guide").textContent = guideLine(gd, running);
  const form = $("session-form");
  const applying = !!(job && job.state === "running" && job.name === "Session settings");
  // Apply keeps the focus after a click: only a box being edited holds back the refresh.
  if (!sessionDirty && !applying && (!form.contains(document.activeElement) || document.activeElement === $("s-apply"))) {
    if (ses.exposure_s !== undefined && ses.exposure_s !== null) $("s-exposure").value = ses.exposure_s;
    if (ses.gain !== undefined && ses.gain !== null) $("s-gain").value = ses.gain;
    if (ses.batch_size !== undefined && ses.batch_size !== null) $("s-batch").value = ses.batch_size;
    if (ses.control_batch_size !== undefined && ses.control_batch_size !== null) $("s-control").value = ses.control_batch_size;
  }
  showPending();
  document.querySelectorAll("#session-form button, [data-pilomar]").forEach((b) => { b.disabled = busyNow; });
  const fig = $("obs-latest");
  if (st.newest_picture) {
    fig.hidden = false;
    $("obs-latest-empty").hidden = true;
    const path = encodeURIComponent(st.newest_picture);
    const img = $("obs-latest-img");
    // Phones and tablets: the 320 px thumbnail, as before. Desktop, only while Observe is on screen: the
    // 1600 px viewer copy, because the image is shown large there (the full 10-15 MB picture every frame
    // crawled over Wi-Fi). The link still opens the saved picture itself.
    const big = wideScreen.matches && !$("view-observe").hidden;
    const src = (big ? "/view?path=" : "/thumb?path=") + path;
    const cur = img.dataset.src || "";
    // A new picture always loads; the same picture is only reloaded to go from thumbnail to full size.
    if (big ? cur !== src : !cur.endsWith("?path=" + path)) { img.src = src; img.dataset.src = src; }
    $("obs-latest-link").href = "/picture?path=" + path;
    const parts = st.newest_picture.split("/");
    const name = parts.pop(), folder = parts.length ? parts[parts.length - 1] : "";
    const session = parts.length > 1 ? parts[parts.length - 2].replace(/_/g, " ") : "";
    $("obs-latest-cap").textContent = "Newest picture: " + name + (folder ? ` · ${folder}` : "") + (session ? ` · ${session}` : "");
  } else { fig.hidden = true; $("obs-latest-empty").hidden = false; }
  fig.parentElement.classList.toggle("empty", !st.newest_picture);  // Phones hide the empty panel, as before.
}

// ---------------------------------------------------------------- storage (Observe)

// Decimal units, the way drives are sold: a 128 GB card shows as 128 GB.
function bytesText(b) {
  if (b === null || b === undefined) return "–";
  const units = [["TB", 1e12], ["GB", 1e9], ["MB", 1e6], ["KB", 1e3]];
  for (const [u, n] of units) if (b >= n) { const v = b / n; return (v >= 100 ? v.toFixed(0) : v.toFixed(1)) + " " + u; }
  return b + " B";
}

function renderStorage(st) {
  const s = st.storage;
  const note = $("sto-note");
  if (!s || s.error || !s.total_bytes) {
    ["sto-used", "sto-pct", "sto-free", "sto-session", "sto-frames"].forEach((id) => setText(id, "–"));
    $("sto-fill").style.width = "0%";
    setText("sto-note", s && s.error ? "Couldn't read the disk: " + s.error : "Waiting for Pi-lomar…");
    note.classList.remove("bad");
    return;
  }
  const pct = s.percent_used;
  setText("sto-used", `${bytesText(s.used_bytes)} / ${bytesText(s.total_bytes)}`);
  setText("sto-pct", Math.round(pct) + "%");
  $("sto-fill").style.width = Math.min(100, Math.max(0, pct)).toFixed(1) + "%";
  $("sto-bar").setAttribute("aria-valuenow", String(Math.round(pct)));
  $("sto-bar").classList.toggle("warn", pct >= 85 && pct < 95);
  $("sto-bar").classList.toggle("bad", pct >= 95);
  setText("sto-free", bytesText(s.free_bytes));
  setText("sto-session", s.session_bytes ? bytesText(s.session_bytes) : "Nothing saved yet");
  setText("sto-frames", s.frames_remaining === null || s.frames_remaining === undefined ? "–"
    : s.frames_remaining.toLocaleString("en-US") + " frames");
  // Warn when this observation's remaining light frames won't fit.
  const ses = st.session || {};
  const left = st.observation_running && ses.batch_size ? ses.batch_size - lightCount(st.session_images) : 0;
  const short = left > 0 && s.frames_remaining !== null && s.frames_remaining !== undefined && s.frames_remaining < left;
  const per = s.bytes_per_frame ? bytesText(s.bytes_per_frame) : null;
  setText("sto-note", short ? `Not enough space for the ${left} light frames still to take.`
    : !per ? "The estimate appears once a light frame has been saved."
    : s.basis === "session" ? `Estimate: this session's average light frame, ${per} (all files saved per frame).`
    : `Estimate: the newest saved light frame, ${per} (all files saved per frame).`);
  note.classList.toggle("bad", short);
  note.title = "Drive holding " + s.path;
}

// ---------------------------------------------------------------- status bar summary (wider screens)

function setText(id, text) { const e = $(id); if (e.textContent !== text) e.textContent = text; }

function renderStatusItems(st) {
  const busy = st.busy, job = st.job;
  const jobRunning = !!(job && job.state === "running");
  setText("st-doing", st.restart_required ? "Restart needed"
    : busy === "terminal" ? "Terminal in use"
    : busy ? busy.replace(/^web: /, "")
    : jobRunning ? job.name
    : st.observation_running ? "Observing" : "Idle");
  const t = st.target;
  setText("st-target", t ? t.name + (t.alt_deg !== undefined && t.alt_deg !== null ? (t.alt_deg > 0 ? ` · ${fmt(t.alt_deg, 1)}° up` : " · below horizon") : "") : "None");
  const ses = st.session || {};
  const n = lightCount(st.session_images);
  setText("st-obs", st.observation_running ? `${n}${ses.batch_size ? " of " + ses.batch_size : ""} light frames`
    : (jobRunning && job.name === "Observation") ? "Starting…" : "Not running");
  const gd = st.guiding;
  setText("st-guide", !gd ? "–" : !gd.enabled ? "Off" : !gd.active ? "On, waiting"
    : gd.last ? `Active · off ${fmt(gd.last.sep_deg * 60, 1)}′` : "Active");
  setText("st-exp", ses.exposure_s !== undefined && ses.exposure_s !== null
    ? `${ses.exposure_s} s` + (ses.gain !== undefined && ses.gain !== null ? ` · gain ${ses.gain}` : "") : "–");
}

function setLink(ok) {
  setText("st-link", ok ? "Connected" : "No answer");
  $("st-link").classList.toggle("bad", !ok);
}

function guideLine(gd, running) {
  if (!gd.enabled) return "About once a minute a light frame is plate-solved and the target is nudged back to the centre between frames. Pi-lomar's own drift tracker is paused while this runs.";
  if (!gd.active) return running ? "Guiding is on but not running for this observation (see Pi-lomar's log)." : "Guiding starts with the next observation.";
  const last = gd.last;
  const off = last ? `Last check: off by ${fmt(last.sep_deg * 60, 1)}′ (${fmt(last.sep_px, 0)} px). ` : "Waiting for the first solve. ";
  const rate = (gd.rate_az_deg_h || gd.rate_alt_deg_h) ? ` Tracking speed corrected by ${fmt(gd.rate_az_deg_h, 2)}°/h azimuth, ${fmt(gd.rate_alt_deg_h, 2)}°/h altitude.` : "";
  const jumps = gd.jumps ? ` ${gd.jumps} sudden jump${gd.jumps === 1 ? "" : "s"}: the frames around ${gd.jumps === 1 ? "it are" : "them are"} listed in suspect_frames.txt.` : "";
  return off + `${gd.solves} solved, ${gd.failed} not solved, ${gd.corrections} corrections in ${fmt(gd.minutes, 0)} min.` + rate + jumps;
}

// Tools: Pi-lomar's main menu shown in groups. The numbers stay Pi-lomar's own (its menu order);
// an option not named here still appears, under "Other".
const MENU_GROUPS = [
  ["Telescope and tracking", ["SelectTarget", "BeginObservation", "ProgramStatus", "GotoTarget", "HomeAllMotors", "TrackingMenu", "MotorMenu"]],
  ["Camera and exposure", ["SetExposureTime", "SetLightBatchSize", "SetControlBatchSize", "TakePreviewFrames", "TakeAutoFrames", "SetTimelapseDelay", "CameraMenu"]],
  ["Calibration frames", ["TakeDarkFrameSet", "TakeFlatFrameSet", "TakeBiasFrameSet", "TakeDarkFlatFrameSet"]],
  ["Observation planning and review", ["ScheduleMenu", "ScanForMeteors"]],
  ["Weather and forecasting", ["OvernightForecast", "AuroraForecast"]],
  ["Hardware and diagnostics", ["MicrocontrollerMenu", "MiscMenu"]],
  ["Advanced and development tools", ["DevMenu"]],
];

function menuButton(o, i) {
  const b = document.createElement("button");
  b.type = "button";
  b.dataset.pilomar = o.key;
  if (o.unavailable) { b.dataset.unavailable = "1"; b.title = o.label + " " + o.unavailable; }
  const num = document.createElement("span");
  num.className = "n"; num.textContent = String(i + 1);
  b.append(num, o.label);
  b.onclick = () => runPilomar(o.key);
  return b;
}

function renderTools(st) {
  const list = $("menu-list");
  const menu = st.menu || [];
  if (list.dataset.keys !== menu.map((o) => o.key).join(",")) {
    const numbered = menu.map((o, i) => ({ o, i }));
    const used = new Set();
    const groups = MENU_GROUPS.map(([title, keys]) => {
      const items = numbered.filter(({ o }) => keys.includes(o.key));
      items.forEach(({ o }) => used.add(o.key));
      return [title, items];
    });
    groups.push(["Other", numbered.filter(({ o }) => !used.has(o.key))]);
    list.replaceChildren(...groups.filter(([, items]) => items.length).map(([title, items]) => {
      const sec = document.createElement("section");
      sec.className = "menu-group";
      const h = document.createElement("h3");
      h.textContent = title;
      const box = document.createElement("div");
      box.className = "menu-buttons";
      box.append(...items.map(({ o, i }) => menuButton(o, i)));
      sec.append(h, box);
      return sec;
    }));
    list.dataset.keys = menu.map((o) => o.key).join(",");
  }
  list.querySelectorAll("button").forEach((b) => { b.disabled = busyNow || !!b.dataset.unavailable; });
  const job = st.job;
  const log = $("con-log");
  if (job) {
    $("con-h").textContent = "Output: " + job.name + (job.state === "running" ? "…" : ` (${job.message || job.state})`);
    const key = job.id + ":" + job.log.length;
    if (log.dataset.key !== key) {
      const atEnd = log.scrollTop + log.clientHeight >= log.scrollHeight - 8;
      log.textContent = job.log.join("\n");
      if (atEnd) log.scrollTop = log.scrollHeight;
      log.dataset.key = key;
    }
  }
  const asking = !!(job && job.state === "running" && job.prompt);
  const form = $("con-form");
  if (form.hidden === asking) {
    form.hidden = !asking;
    if (asking && !$("view-tools").hidden) $("con-input").focus();
  }
  if (asking) $("con-q").textContent = job.prompt;
}

function promptKey(job) { return job ? `${job.id}|${job.prompt}|${job.log.length}` : ""; }

// What the question box needs. "yn": Yes and No. "go": Pi-lomar only waits for Enter ("[RETURN] to begin: ",
// "[ENTER] to continue", "<RETURN> to begin ('x' to quit)"), so one button and Cancel. "text": something to type.
const GO_LABELS = { begin: "Start", continue: "Continue", repeat: "Repeat" };
function askKind(prompt) {
  if (/\[\s*y\s*\/\s*n\s*\]/i.test(prompt)) return { kind: "yn" };
  const go = /[[<](?:RETURN|ENTER)[\]>]\s+to\s+(begin|continue|repeat)\b/i.exec(prompt);
  if (go) return { kind: "go", label: GO_LABELS[go[1].toLowerCase()], quits: /'x' to quit/i.test(prompt) };
  return { kind: "text", optional: /\bor RETURN\b/i.test(prompt) };
}

// The four calibration sets: the title and what to do first, in place of "[RETURN] to begin:". Exposures as
// Pi-lomar's DarkSet, FlatSet, BiasSet and DarkFlatSet use them.
function frameSetText(name, ses) {
  const m = /^Take (dark flat|dark|flat|bias)\S* frame set/i.exec(name || "");
  if (!m) return null;
  const kind = m[1].toLowerCase();
  const n = ses.control_batch_size;
  const known = (v) => v !== undefined && v !== null;
  const gain = known(ses.gain) ? ` at gain ${ses.gain}` : "";
  const cap = " Put the lens cap on first.";
  return {
    title: `Take ${known(n) ? n + " " : ""}${kind} frame${n === 1 ? "" : "s"}`,
    help: kind === "dark" ? (known(ses.exposure_s) ? `${ses.exposure_s} s each${gain}, to match your light frames.` : "") + cap
      : kind === "flat" ? `Automatic exposure${gain}. Lens cap off, with an evenly lit white cover over the lens.`
      : `Shortest exposure (1/1000 s)${gain}.` + cap,
  };
}

function renderAsk(st) {
  const d = $("ask");
  const job = st.job;
  const asking = !!(job && job.state === "running" && job.prompt);
  const onTools = !$("view-tools").hidden;
  if (!asking || onTools || promptKey(job) === answeredKey) {
    if (d.open && (!asking || onTools)) d.close();
    return;
  }
  const ask = askKind(job.prompt);
  const set = ask.kind === "go" ? frameSetText(job.name, st.session || {}) : null;
  setText("ask-from", set ? "Ready when you are" : ask.kind === "go" ? job.name : "Pi-lomar asks");
  setText("ask-text", set ? set.title : ask.kind === "go" ? `${ask.label} when you're ready` : job.prompt);
  $("ask-help").hidden = !set;
  setText("ask-help", set ? set.help : "");
  $("ask-yn").hidden = ask.kind !== "yn";
  $("ask-go").hidden = ask.kind !== "go";
  $("ask-form").hidden = ask.kind !== "text";
  $("ask-enter").hidden = ask.kind !== "text";
  $("ask-tools").hidden = !!set;  // Everything Pi-lomar printed for these is in the box already.
  if (ask.kind === "go") setText("ask-start", ask.label);
  setText("ask-enter", ask.optional ? "Leave it as it is" : "Press Enter without typing");
  $("ask-cancel").dataset.quits = ask.quits ? "1" : "";
  if (!d.open) {
    $("ask-input").value = "";
    d.showModal();
    if (ask.kind === "go") $("ask-start").focus();
  }
}

async function answerPrompt(text) {
  const job = status && status.job;
  if (!job) return;
  answeredKey = promptKey(job);
  if ($("ask").open) $("ask").close();
  await post("answer", { job: job.id, text });
}

// Cancel: 'x' where Pi-lomar offers it, so the option ends its own way; otherwise the same as Stop.
async function cancelPrompt() {
  if ($("ask-cancel").dataset.quits) return answerPrompt("x");
  answeredKey = promptKey(status && status.job);
  if ($("ask").open) $("ask").close();
  await post("stop");
}

async function runPilomar(key) {
  const o = ((status && status.menu) || []).find((m) => m.key === key);
  const r = await post("pilomar", { key });
  if (r && r.job && $("view-tools").hidden && !(o && /Take .* set/.test(o.label))) showView("tools");
}

let timer = null;
async function refresh() {
  clearTimeout(timer);
  try {
    const res = await fetch("/api/status", { cache: "no-store" });
    if (res.ok) { render(await res.json()); setLink(true); }
    else { toast("Pi-lomar didn't answer (" + res.status + ")", true); setLink(false); }
  } catch (e) {
    toast("Can't reach Pi-lomar. Is it still running?", true);
    setLink(false);
  }
  const running = status && status.job && status.job.state === "running";
  const focusing = status && status.focus && status.focus.running;
  const asking = status && status.job && status.job.prompt;
  if (focusing) focusTick();
  timer = setTimeout(refresh, asking ? 600 : focusing ? 2000 : running ? 1000 : 3000);
}

// ---------------------------------------------------------------- pictures (after jabb1123's gallery)

let lbList = [], lbIndex = 0;
async function loadSessions() {
  const res = await fetch("/api/pictures", { cache: "no-store" });
  const list = res.ok ? await res.json() : [];
  const box = $("sessions");
  box.replaceChildren();
  if (!list.length) {
    const p = document.createElement("p"); p.className = "empty";
    p.textContent = "No pictures yet. Take preview frames or begin an observation in Pi-lomar.";
    box.appendChild(p); $("session-pictures").replaceChildren(); return;
  }
  list.forEach((s, i) => {
    const b = document.createElement("button");
    b.type = "button";
    b.textContent = s.campaign.replace(/_/g, " ");
    const small = document.createElement("small");
    small.textContent = s.session + ": " + Object.entries(s.folders).map(([k, v]) => (k ? k + " " : "") + v).join(", ");
    b.appendChild(small);
    b.onclick = () => { box.querySelectorAll("button").forEach((x) => x.setAttribute("aria-pressed", "false"));
      b.setAttribute("aria-pressed", "true"); loadSession(s.dir); };
    box.appendChild(b);
    if (i === 0) b.click();
  });
}

async function loadSession(dir) {
  const res = await fetch("/api/session?dir=" + encodeURIComponent(dir), { cache: "no-store" });
  lbList = res.ok ? await res.json() : [];
  const grid = $("session-pictures");
  grid.replaceChildren(...lbList.map((p, i) => {
    const b = document.createElement("button");
    b.type = "button"; b.title = p.folder + "/" + p.name;
    const img = document.createElement("img");
    img.loading = "lazy"; img.alt = p.folder + " " + p.name;
    img.src = "/thumb?path=" + encodeURIComponent(p.path);
    b.appendChild(img);
    b.onclick = () => openLightbox(i);
    return b;
  }));
}

function openLightbox(i) {
  lbIndex = (i + lbList.length) % lbList.length;
  const p = lbList[lbIndex];
  // A 1600 px copy loads quickly even over Wi-Fi; the full picture is one tap away.
  $("lb-img").src = "/view?path=" + encodeURIComponent(p.path);
  $("lb-img").alt = p.name;
  $("lb-meta").textContent = `${p.folder}/${p.name}, ${p.kb} KB, ${new Date(p.mtime * 1000).toLocaleString()} · `;
  const full = document.createElement("a");
  full.href = "/picture?path=" + encodeURIComponent(p.path);
  full.target = "_blank";
  full.rel = "noopener";
  full.textContent = "Full size";
  $("lb-meta").appendChild(full);
  if (!$("lightbox").open) $("lightbox").showModal();
}

// ---------------------------------------------------------------- layout

// Same breakpoint as the side-by-side Observe and Focus layouts in style.css.
const wideScreen = window.matchMedia("(min-width: 900px)");

// The header and the fixed Stop bar change height as they wrap; the page keeps room for both so the
// bar never covers a control. Only sizes are written: nothing here touches inputs or running jobs.
function trackBarHeights() {
  const root = document.documentElement.style;
  const set = () => {
    root.setProperty("--stopbar-h", $("stopbar").offsetHeight + "px");
    root.setProperty("--header-h", document.querySelector(".bar").offsetHeight + "px");
  };
  set();
  if ("ResizeObserver" in window) {
    const ro = new ResizeObserver(set);
    ro.observe($("stopbar")); ro.observe(document.querySelector(".bar"));
  } else window.addEventListener("resize", set);
  const relayout = () => { if (status) renderObserve(status); };
  if (wideScreen.addEventListener) wideScreen.addEventListener("change", relayout);
  else if (wideScreen.addListener) wideScreen.addListener(relayout);  // Older Safari.
}

// ---------------------------------------------------------------- wiring

function setNight(on) {
  document.documentElement.classList.toggle("night", on);
  $("night").setAttribute("aria-pressed", String(on));
  store.set("pilomar-night", on ? "1" : "0");
}

function showView(name) {
  document.querySelectorAll(".view-btn").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.view === name)));
  for (const v of ["sky", "observe", "focus", "pictures", "tools"]) $("view-" + v).hidden = name !== v;
  if (status) render(status);
  if (name === "pictures") loadSessions();
  // Opening Tools while Pi-lomar is asking: bring its answer box into view.
  if (name === "tools" && !$("con-form").hidden) $("con-input").focus();
}

document.addEventListener("DOMContentLoaded", () => {
  drawDialFrame();
  trackBarHeights();
  setNight(store.get("pilomar-night") === "1");
  $("night").onclick = () => setNight(!document.documentElement.classList.contains("night"));
  document.querySelectorAll(".view-btn").forEach((b) => { b.onclick = () => showView(b.dataset.view); });

  $("goto-form").onsubmit = (e) => {
    e.preventDefault();
    const target = $("target-input").value.trim();
    if (!target) { toast("Type a target first, for example m31.", true); return; }
    post("goto", { target, centre: $("goto-centre").checked });
  };
  const confirmFirst = { align: "Start the startup alignment? It visits about 6 targets (10–25 minutes).",
                         backlash: "Measure gear slack now? The telescope should point 30–60° up.",
                         home: "Move both motors to the home position?",
                         "set-level": "Is the camera now level and facing south (or exactly where Pi-lomar thinks it points)? This forgets the nudges made so far." };
  document.querySelectorAll("[data-action]").forEach((b) => {
    b.onclick = () => {
      const a = b.dataset.action;
      if (confirmFirst[a] && !window.confirm(confirmFirst[a])) return;
      post(a, a === "align" ? { min_alt: 30 } : {});
    };
  });
  document.querySelectorAll("[data-nudge]").forEach((b) => {
    b.onclick = () => {
      const [x, y] = b.dataset.nudge.split(",").map(Number);
      const size = Number($("nudge-size").value);
      post("nudge", { d_az: x * size, d_alt: y * size });
    };
  });
  document.querySelectorAll("[data-key]").forEach((b) => { b.onclick = () => post("key", { key: b.dataset.key }); });
  $("auto-centre").onchange = (e) => post("auto-centre", { on: e.target.checked });
  $("guiding").onchange = (e) => post("guiding", { on: e.target.checked });
  $("stop").onclick = () => post("stop");
  $("obs-start").onclick = async () => {
    const ses = (status && status.session) || {};
    const t = status && status.target;
    const text = `Begin observing ${t ? t.name : "the current target"}: ${ses.batch_size ?? "?"} light frames of ${ses.exposure_s ?? "?"} s` + (ses.gain !== undefined && ses.gain !== null ? ` at gain ${ses.gain}` : "") + "?";
    if (await askYes(text, "Begin")) post("observe");
  };
  $("obs-stop").onclick = () => post("stop");
  $("session-form").oninput = (e) => {
    if (e.target.id === "s-gain-preset" && e.target.value) $("s-gain").value = e.target.value;
    sessionDirty = showPending();
  };
  $("session-form").onsubmit = async (e) => {
    e.preventDefault();
    const r = await post("session", { exposure_s: $("s-exposure").value, gain: $("s-gain").value, batch_size: $("s-batch").value,
                                      control_batch_size: $("s-control").value });
    if (r) sessionDirty = false;
    showPending();
  };
  document.querySelectorAll("#view-observe [data-pilomar]").forEach((b) => { b.onclick = () => runPilomar(b.dataset.pilomar); });
  document.querySelectorAll("#ask-yn [data-ans]").forEach((b) => { b.onclick = () => answerPrompt(b.dataset.ans); });
  $("ask-form").onsubmit = (e) => { e.preventDefault(); answerPrompt($("ask-input").value); };
  $("ask-enter").onclick = () => answerPrompt("");
  $("ask-start").onclick = () => answerPrompt("");
  $("ask-cancel").onclick = cancelPrompt;
  $("ask-tools").onclick = () => { $("ask").close(); showView("tools"); };
  $("con-form").onsubmit = (e) => { e.preventDefault(); const v = $("con-input").value; $("con-input").value = ""; answerPrompt(v); };
  $("con-enter").onclick = () => answerPrompt("");
  $("f-start").onclick = async () => { await post("focus"); refresh(); };
  $("f-stop").onclick = () => post("stop");
  $("f-frame").onclick = pickFocusSpot;
  document.querySelectorAll("[data-turned]").forEach((b) => { b.onclick = () => focusStep(b.dataset.turned); });
  $("f-clear").onclick = () => focusStep("clear");
  $("f-zoom-reset").onclick = () => { focusZoom = null; showFocusZoom(); };

  $("lb-prev").onclick = () => openLightbox(lbIndex - 1);
  $("lb-next").onclick = () => openLightbox(lbIndex + 1);
  $("lb-close").onclick = () => $("lightbox").close();
  document.addEventListener("keydown", (e) => {
    if (!$("lightbox").open) return;
    if (e.key === "ArrowLeft") openLightbox(lbIndex - 1);
    if (e.key === "ArrowRight") openLightbox(lbIndex + 1);
  });
  refresh();
});
