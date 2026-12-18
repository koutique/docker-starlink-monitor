"use strict";

const $ = (id) => document.getElementById(id);
const set = (id, value) => { $(id).textContent = value; };
const blank = "—";
const ranges = ["15m", "1h", "6h", "24h"];

let pollSeconds = 10;
let timer;
let refreshing = false;
let snapshot = null;        // the latest status from the server
let range = "1h";
let trend = null;           // the series for the selected range
let historyLoadedAt = 0;
let logSequence = null;     // which version of the outage and event logs is on screen
let skySequence = null;
let busy = false;           // a dish command is in flight
let reboot = null;          // { at, down } while a requested reboot is being followed
let statusTimer;
const cooldownUntil = {};

try {
  const saved = localStorage.getItem("range");
  if (ranges.includes(saved)) range = saved;
} catch { /* storage is optional */ }

// -- formatting -----------------------------------------------------------------------------

const number = (value, digits = 1) => Number.isFinite(value)
  ? value.toLocaleString(undefined, { minimumFractionDigits: digits, maximumFractionDigits: digits })
  : blank;
const unit = (value, suffix, digits = 1) => Number.isFinite(value) ? number(value, digits) + suffix : blank;
const percent = (fraction, digits = 2) => Number.isFinite(fraction) ? number(fraction * 100, digits) + "%" : blank;
const label = (value) => value
  ? value.toLowerCase().replaceAll("_", " ").replace(/^./, (char) => char.toUpperCase())
  : blank;
const clock = (date, seconds = false) => date.toLocaleTimeString(undefined,
  seconds ? { hour: "2-digit", minute: "2-digit", second: "2-digit" } : { hour: "2-digit", minute: "2-digit" });

function uptime(seconds) {
  if (!Number.isFinite(seconds)) return blank;
  const minutes = Math.floor(seconds / 60);
  const days = Math.floor(minutes / 1440);
  const hours = Math.floor(minutes / 60) % 24;
  if (days) return days + "d " + hours + "h " + minutes % 60 + "m";
  if (hours) return hours + "h " + minutes % 60 + "m";
  return minutes ? minutes + "m" : Math.floor(seconds) + "s";
}

function duration(seconds) {
  if (!Number.isFinite(seconds)) return blank;
  if (seconds < 10) return number(seconds, 1) + " s";
  if (seconds < 60) return Math.round(seconds) + " s";
  if (seconds < 3600) return Math.floor(seconds / 60) + " min " + Math.round(seconds % 60) + " s";
  return Math.floor(seconds / 3600) + " h " + Math.floor(seconds % 3600 / 60) + " min";
}

// Long spans read better without the seconds: "57 min", not "56 min 40 s".
const roughly = (seconds) => seconds >= 600 && seconds < 3600 ? Math.round(seconds / 60) + " min" : duration(seconds);

function when(iso) {
  const date = new Date(iso);
  const today = date.toDateString() === new Date().toDateString();
  return (today ? "" : date.toLocaleDateString(undefined, { month: "short", day: "numeric" }) + " ") + clock(date, true);
}

function element(tag, text, attributes = {}) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  return node;
}

// -- status ---------------------------------------------------------------------------------

// `live` is set for readings from the live stream: they come ten times a second, so the large
// numbers show one decimal (the second one only flickers) and the aiming dot follows them.
function renderAlignment(alignment, live = false) {
  const a = alignment ?? {};
  const azimuth = a.target_azimuth - a.azimuth;
  const rotation = ((azimuth + 180) % 360 + 360) % 360 - 180;
  const tilt = a.target_elevation - a.elevation;
  const complete = [a.elevation, a.target_elevation, a.azimuth, a.target_azimuth].every(Number.isFinite);
  const guidance = complete && (a.elevation !== 0 || a.target_elevation !== 0);
  const aligned = guidance && Math.abs(tilt) < 1 && Math.abs(rotation) < 1;
  set("alignment-note", live
    ? "Live · " + liveRate() + " readings/s · " + (aligned ? "well aligned" : guidance ? "aligning" : "no alignment data")
    : aligned ? "Dish is well aligned" : guidance ? "Dish positioning data" : "Alignment data unavailable");
  const digits = live ? 1 : 2;
  set("tilt-change", guidance ? unit(Math.abs(tilt), tilt < 0 ? "° ↓" : tilt > 0 ? "° ↑" : "°", digits) : blank);
  set("azimuth-change", guidance ? unit(Math.abs(rotation), rotation < 0 ? "° ↶" : rotation > 0 ? "° ↻" : "°", digits) : blank);
  if (live) aim(guidance ? -rotation : null, guidance ? -tilt : null, aligned);
  set("tilt", unit(a.tilt, "°", 2));
  set("alignment-elevation", complete ? unit(a.elevation, "°", 2) + " → " + unit(a.target_elevation, "°", 2) : blank);
  set("azimuth", complete ? unit(a.azimuth, "°", 2) + " → " + unit(a.target_azimuth, "°", 2) : blank);
  set("attitude", label(a.attitude?.replace(/^FILTER_/, "")));
}

function renderHealth(checks) {
  const order = { critical: 0, warning: 1, info: 2, ok: 3 };
  const rows = [...checks].sort((a, b) => order[a.level] - order[b.level]);
  const alerts = rows.filter((row) => row.level === "critical" || row.level === "warning").length;
  const notices = rows.filter((row) => row.level === "info").length;
  set("health-summary", !rows.length ? "Health data unavailable"
    : (alerts ? alerts + (alerts === 1 ? " active alert" : " active alerts") : "No active alerts")
      + (notices ? " · " + notices + (notices === 1 ? " notice" : " notices") : ""));
  $("alerts").replaceChildren(...rows.map((row) => {
    const item = element("li", undefined, { "data-level": row.level });
    item.append(element("i"), row.label);
    return item;
  }));
}

function renderStatus() {
  const dish = snapshot.dish;
  const online = dish.available && dish.state === "CONNECTED";
  const stateText = online ? "Connected" : dish.available ? label(dish.state) : "Dish unreachable";
  $("connection").dataset.status = online ? (snapshot.demo ? "limited" : "online") : dish.available ? "limited" : "offline";
  set("connection-text", snapshot.demo && online ? "Demo mode" : stateText);
  document.title = (online ? "" : "⚠ " + stateText + " · ") + "Starlink Monitor";
  $("favicon").href = online ? "/favicon.svg" : "/favicon-alert.svg";

  if (snapshot.target) set("target", snapshot.target);
  set("cadence", pollSeconds + " s refresh");
  const since = snapshot.offline_since ? " since " + clock(new Date(snapshot.offline_since)) : "";
  const problem = !dish.available ? dish.error || "The dish is unreachable."
    : online ? "" : "The dish is not connected: " + label(dish.state).toLowerCase() + since + ".";
  $("connection-error").hidden = !problem;
  set("connection-error", problem);

  set("downlink", number(Number.isFinite(dish.downlink_bps) ? dish.downlink_bps / 1e6 : null));
  set("uplink", number(Number.isFinite(dish.uplink_bps) ? dish.uplink_bps / 1e6 : null));
  set("latency", number(dish.latency_ms));
  const obstruction = dish.obstruction ?? {};
  set("obstruction", number(Number.isFinite(obstruction.fraction) ? obstruction.fraction * 100 : null, 2));
  set("obstruction-note", obstruction.currently === true ? "Currently obstructed" : "Sky obstruction");

  set("state", dish.available ? stateText : blank);
  set("uptime", uptime(dish.uptime));
  set("drop", percent(dish.drop_rate));
  set("snr", dish.snr_above_noise == null ? blank : dish.snr_above_noise ? "Yes" : "No");
  set("ethernet", unit(dish.eth_speed_mbps, " Mbps", 0));
  set("gps", dish.gps_valid === false ? "No fix" : number(dish.gps_sats, 0));
  set("power", unit(dish.power_w, " W", 0));
  const plan = [dish.class_of_service, dish.mobility_class]
    .filter((value) => value && !value.startsWith("UNKNOWN")).map(label);
  set("plan", plan.length ? plan.join(" · ") : blank);
  set("hardware-top", dish.hardware || "Starlink terminal");
  set("hardware", dish.hardware || blank);
  set("software", dish.software || blank);
  set("dish-id", dish.dish_id || blank);

  set("sky-fraction", percent(obstruction.fraction));
  set("sky-time", percent(obstruction.time_fraction));
  set("sky-interruption", Number.isFinite(obstruction.avg_duration_s) && Number.isFinite(obstruction.avg_interval_s)
    ? duration(obstruction.avg_duration_s) + " every " + roughly(obstruction.avg_interval_s) : blank);

  if (!liveMode) renderAlignment(dish.alignment);   // in alignment mode the live stream owns the card
  renderHealth(snapshot.health ?? []);
  renderControls();
  followReboot(online, dish);

  const names = { admin: "full access", viewer: "read-only", local: "local, read-only" };
  set("session", "Starlink Monitor" + (names[snapshot.role] ? " · " + names[snapshot.role] : ""));
  set("last-update", snapshot.checked_at
    ? "Last checked " + clock(new Date(snapshot.checked_at), true) : "Last check failed");
}

// -- live alignment -------------------------------------------------------------------------

const LIVE_LIMIT_MS = 30 * 60 * 1000;   // a forgotten page should not keep the dish busy for ever
const LIVE_STALE_MS = 3000;
const AIM_RADIUS = 96;                  // the outer ring of the aiming circle, in SVG units
const AIM_RANGE = 20;                   // ... and the degrees it stands for

let liveMode = false;       // alignment mode is switched on
let liveSource = null;      // the open event stream, while the page is visible
let liveSince = 0;          // when alignment mode was switched on
let liveAt = 0;             // when the last live reading arrived
let liveArrivals = [];      // arrival times within the last second, for the rate shown
let liveCheck;
let liveRetry;

// The dot shows where the dish points relative to its target, as seen from behind the dish:
// x is the azimuth error (right: turned too far clockwise), y the elevation error (up: too high).
// The scale is a square root, so the last degree near the centre is as easy to see as the
// first ten at the edge.
function aim(x, y, aligned) {
  const dot = $("aim-dot");
  if (!Number.isFinite(x) || !Number.isFinite(y)) {
    dot.dataset.state = "stale";
    return;
  }
  const distance = Math.hypot(x, y);
  const scale = distance > 0 ? AIM_RADIUS * Math.sqrt(Math.min(distance, AIM_RANGE) / AIM_RANGE) / distance : 0;
  dot.setAttribute("cx", (x * scale).toFixed(1));
  dot.setAttribute("cy", (-y * scale).toFixed(1));
  dot.dataset.state = aligned ? "aligned" : distance > AIM_RANGE ? "outside" : "off";
}

// From the spacing of the last second's readings, so it does not flicker between 10 and 11.
function liveRate() {
  const count = liveArrivals.length;
  return count > 1 ? Math.round((count - 1) * 1000 / (liveArrivals[count - 1] - liveArrivals[0] || 1)) : count;
}

function openLive() {
  if (!liveMode || liveSource || document.hidden) return;
  clearTimeout(liveRetry);
  const source = new EventSource("/api/alignment/live");
  liveSource = source;
  source.onmessage = (event) => {
    let reading;
    try { reading = JSON.parse(event.data); } catch { return; }
    const now = Date.now();
    liveAt = now;
    liveArrivals.push(now);
    while (liveArrivals[0] <= now - 1000) liveArrivals.shift();
    if (reading.error) {
      set("alignment-note", "Live · " + reading.error);
      $("aim-dot").dataset.state = "stale";
    } else {
      renderAlignment(reading.alignment, true);
    }
  };
  source.onerror = () => {
    // The browser reconnects by itself after a dropped stream. A refused one (too many pages
    // following, or signed out) is closed for good, so try again a little later.
    if (source.readyState === EventSource.CLOSED) {
      closeLive();
      set("alignment-note", "Live · the stream was refused, trying again…");
      liveRetry = setTimeout(openLive, 5000);
    }
  };
}

function closeLive() {
  liveSource?.close();
  liveSource = null;
  clearTimeout(liveRetry);
}

function checkLive() {
  const now = Date.now();
  if (now - liveSince > LIVE_LIMIT_MS) {
    setLive(false, "Live alignment stopped after 30 minutes.");
    return;
  }
  while (liveArrivals.length && liveArrivals[0] <= now - 1000) liveArrivals.shift();
  if (liveSource && now - liveAt > LIVE_STALE_MS) {
    $("aim-dot").dataset.state = "stale";
    set("alignment-note", liveAt ? "Live · waiting for the dish…" : "Live · connecting…");
  }
}

function setLive(on, note) {
  liveMode = on;
  $("live-toggle").setAttribute("aria-pressed", String(on));
  $("aim").hidden = !on;
  $("alignment").classList.toggle("alignment-live", on);
  clearInterval(liveCheck);
  if (on) {
    liveSince = Date.now();
    liveAt = 0;
    liveArrivals = [];
    $("aim-dot").dataset.state = "stale";
    set("alignment-note", "Live · connecting…");
    openLive();
    liveCheck = setInterval(checkLive, 500);
  } else {
    closeLive();
    renderAlignment(snapshot?.dish?.alignment);
    if (note) set("alignment-note", note);
  }
}

$("live-toggle").addEventListener("click", () => setLive(!liveMode));

// -- charts ---------------------------------------------------------------------------------

const charts = [
  { id: "chart-traffic", unit: " Mbps", digits: 1, scale: 1e-6, floor: 10,
    series: [["down", "chart-down", "Downlink"], ["up", "chart-up", "Uplink"]] },
  { id: "chart-latency", unit: " ms", digits: 0, scale: 1, floor: 40,
    series: [["latency", "chart-latency", "Latency"]] },
  { id: "chart-drop", unit: "%", digits: 1, scale: 100, floor: 1, ceiling: 100,
    series: [["drop", "chart-drop", "Packet drop"]] },
];

function svg(tag, attributes, content) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  if (content !== undefined) node.textContent = content;
  return node;
}

function drawChart(chart) {
  const box = $(chart.id);
  const plot = box.querySelector("svg");
  const status = box.querySelector(".plot-status");
  const { width, height } = plot.getBoundingClientRect();
  if (width < 50 || height < 30) return;

  const count = trend ? trend.count : 0;
  const columns = chart.series.map(([key]) => (trend?.[key] ?? []).map((value) =>
    Number.isFinite(value) ? Math.max(0, value * chart.scale) : null));
  const values = columns.flat().filter(Number.isFinite);
  const peak = Math.min(chart.ceiling ?? Infinity, Math.max(chart.floor, ...values));
  const magnitude = 10 ** Math.floor(Math.log10(peak / 4));
  const step = Math.min(Math.ceil(peak / 4 / magnitude) * magnitude, (chart.ceiling ?? Infinity) / 4);
  const left = 44;
  const right = width - 8;
  const top = 8;
  const bottom = height - 20;
  const x = (index) => left + (count > 1 ? index / (count - 1) : 0.5) * (right - left);
  const y = (value) => bottom - Math.min(value, step * 4) / (step * 4) * (bottom - top);
  const nodes = [];
  plot.setAttribute("viewBox", [0, 0, width, height].join(" "));

  for (let tick = 0; tick <= 4; tick++) {
    const value = tick * step;
    const row = y(value);
    const text = value >= 10000 ? number(value / 1000, 0) + "k" : number(value, step < 1 ? 1 : 0);
    nodes.push(svg("line", { x1: left, y1: row, x2: right, y2: row, class: "chart-grid" }));
    nodes.push(svg("text", { x: left - 7, y: row + 3, "text-anchor": "end", class: "chart-label" }, text));
  }
  if (count > 1) {
    const ticks = width < 420 ? 2 : 4;
    for (let tick = 0; tick <= ticks; tick++) {
      const index = Math.round(tick / ticks * (count - 1));
      const anchor = tick === 0 ? "start" : tick === ticks ? "end" : "middle";
      const time = clock(new Date((trend.start + index * trend.step) * 1000));
      nodes.push(svg("text", { x: x(index), y: height - 4, "text-anchor": anchor, class: "chart-label" }, time));
    }
  }
  chart.series.forEach(([, style], position) => {
    let path = "";
    let drawing = false;
    columns[position].forEach((value, index) => {
      if (value === null) {
        drawing = false;
        return;
      }
      path += (drawing ? "L" : "M") + x(index).toFixed(1) + "," + y(value).toFixed(1);
      // A reading with gaps on both sides would otherwise leave no mark.
      if (!drawing && columns[position][index + 1] == null) path += "h0.01";
      drawing = true;
    });
    nodes.push(svg("path", { d: path, class: "chart-line " + style }));
  });
  nodes.push(svg("g", { class: "chart-hover" }));
  plot.replaceChildren(...nodes);

  status.hidden = values.length > 0;
  status.textContent = trend ? "No readings in this period yet." : "Waiting for dish readings…";
  chart.geometry = { left, right, top, bottom, count, x, y, columns };
  if (chart.hoverIndex != null) showHover(chart, chart.hoverIndex);
}

function showHover(chart, index) {
  const box = $(chart.id);
  const tip = box.querySelector(".tip");
  const layer = box.querySelector(".chart-hover");
  const geometry = chart.geometry;
  if (!geometry || !layer || geometry.count < 2 || index == null) {
    chart.hoverIndex = null;
    tip.hidden = true;
    layer?.replaceChildren();
    return;
  }
  index = Math.max(0, Math.min(geometry.count - 1, index));
  chart.hoverIndex = index;
  const column = geometry.x(index);
  const marks = [svg("line", { x1: column, y1: geometry.top, x2: column, y2: geometry.bottom, class: "chart-cursor" })];
  const start = new Date((trend.start + index * trend.step) * 1000);
  const rows = [element("time", when(start.toISOString()))];
  chart.series.forEach(([, style, name], position) => {
    const value = geometry.columns[position][index];
    if (value !== null) marks.push(svg("circle", { cx: column, cy: geometry.y(value), r: 3.5, class: "chart-point " + style }));
    const row = element("div");
    const title = element("span");
    title.append(element("i", undefined, { class: style }), name);
    row.append(title, element("strong", value === null ? "no data" : number(value, chart.digits) + chart.unit));
    rows.push(row);
  });
  layer.replaceChildren(...marks);
  tip.replaceChildren(...rows);
  tip.hidden = false;
  const flip = column > (geometry.left + geometry.right) / 2;
  tip.dataset.side = flip ? "left" : "right";
  tip.style.left = (flip ? column - 10 : column + 10) + "px";
}

function drawCharts() {
  charts.forEach(drawChart);
}

for (const chart of charts) {
  const box = $(chart.id);
  const point = (event) => {
    const geometry = chart.geometry;
    if (!geometry || geometry.count < 2) return;
    const offset = event.clientX - box.getBoundingClientRect().left;
    const index = Math.round((offset - geometry.left) / (geometry.right - geometry.left) * (geometry.count - 1));
    // Hovering one chart moves the cursor on all of them, so readings line up in time.
    charts.forEach((other) => showHover(other, index));
  };
  box.addEventListener("pointermove", point);
  box.addEventListener("pointerdown", point);
  box.addEventListener("pointerleave", () => charts.forEach((other) => showHover(other, null)));
}

function renderRanges() {
  for (const button of document.querySelectorAll(".ranges button")) {
    button.setAttribute("aria-pressed", String(button.dataset.range === range));
  }
}

async function loadHistory() {
  const wanted = range;
  try {
    const data = await request("/api/history?range=" + wanted);
    if (wanted !== range) return;   // the range changed while this was loading
    trend = data;
    historyLoadedAt = Date.now();
    drawCharts();
  } catch { /* the status refresh reports connection problems */ }
}

// -- outages, events and the sky map -------------------------------------------------------

function logRow(time, text, detail, level) {
  const row = element("li", undefined, level ? { "data-level": level } : {});
  row.append(element("time", when(time), { datetime: time }), element("span", text), element("span", detail));
  return row;
}

async function loadLog() {
  try {
    const log = await request("/api/events");
    logSequence = log.sequence;
    set("events-summary", log.outage_count
      ? log.outage_count + (log.outage_count === 1 ? " outage" : " outages") + " · " + duration(log.outage_seconds)
        + " without service in the last 24 h"
      : "No outages in the last 24 h");
    const outages = log.outages.slice(0, 80).map((outage) =>
      logRow(outage.time, label(outage.cause), duration(outage.duration)));
    $("outages").replaceChildren(...(outages.length ? outages : [element("li", "No outages recorded.", { class: "muted" })]));
    const events = log.events.map((event) => logRow(event.time, event.message, "", event.level));
    $("event-log").replaceChildren(...(events.length ? events : [element("li", "Nothing has happened yet.", { class: "muted" })]));
  } catch { /* shown again on the next refresh */ }
}

function drawSky(map) {
  const canvas = $("sky-map");
  canvas.width = map.cols;
  canvas.height = map.rows;
  const context = canvas.getContext("2d");
  const image = context.createImageData(map.cols, map.rows);
  const clear = [111, 174, 90];
  const partial = [240, 194, 121];
  const blocked = [255, 123, 107];
  map.cells.forEach((cell, index) => {
    if (cell < 0) return;   // no data: leave the pixel transparent
    const share = cell / 100;
    const [from, to, mix] = share < 0.5 ? [blocked, partial, share * 2] : [partial, clear, share * 2 - 1];
    for (let channel = 0; channel < 3; channel++) {
      image.data[index * 4 + channel] = Math.round(from[channel] + (to[channel] - from[channel]) * mix);
    }
    image.data[index * 4 + 3] = 255;
  });
  context.putImageData(image, 0, 0);
}

async function loadSky() {
  try {
    const map = await request("/api/obstruction-map");
    const usable = Array.isArray(map.cells) && map.cells.length === map.rows * map.cols;
    skySequence = snapshot?.sky_sequence ?? null;
    $("sky-status").hidden = usable && map.cells.some((cell) => cell >= 0);
    if (usable) {
      drawSky(map);
      set("sky-status", "The dish is still mapping the sky.");
      set("sky-note", "Obstruction map from the dish · updated " + clock(new Date(map.updated_at)));
    } else {
      set("sky-status", map.error || "No obstruction map available.");
    }
  } catch { /* shown again on the next refresh */ }
}

// -- dish commands --------------------------------------------------------------------------

const dialog = $("confirm-dialog");

function confirmAction(title, text, action) {
  return new Promise((resolve) => {
    set("confirm-title", title);
    set("confirm-text", text);
    set("confirm-ok", action);
    dialog.returnValue = "";
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "ok"), { once: true });
    dialog.showModal();
  });
}

function showAction(text, clearAfter = 0) {
  clearTimeout(statusTimer);
  $("action-status").hidden = !text;
  set("action-status", text);
  if (text && clearAfter) statusTimer = setTimeout(() => showAction(""), clearAfter * 1000);
}

function renderControls() {
  const dish = snapshot?.dish ?? {};
  const ready = Boolean(snapshot?.can_control && dish.available) && !busy;
  const cooling = (action) => (cooldownUntil[action] ?? 0) > Date.now();
  $("reboot").disabled = !ready || cooling("reboot") || reboot !== null;
  $("clear-map").disabled = !ready || cooling("clear-obstruction-map");
  const stow = $("stow");
  stow.hidden = dish.has_actuators !== "HAS_ACTUATORS_YES";
  stow.disabled = !ready || cooling("stow") || cooling("unstow");
  stow.textContent = dish.stow_requested ? "Unstow dish" : "Stow dish";
  const snow = $("snow-mode");
  snow.disabled = !ready || !dish.snow_melt || cooling("snow-melt");
  if (dish.snow_melt && document.activeElement !== snow && !busy) snow.value = dish.snow_melt;
  set("control-note", snapshot?.control_note ?? "");
}

async function command(action, body, progress) {
  busy = true;
  renderControls();
  showAction(progress);
  try {
    const result = await request("/api/dish/" + action, {
      method: "POST",
      headers: { "X-Starlink-Action": action, ...(body ? { "Content-Type": "application/json" } : {}) },
      body: body ? JSON.stringify(body) : undefined,
    });
    if (result.cooldown) {
      cooldownUntil[action] = Date.now() + result.cooldown * 1000;
      setTimeout(renderControls, result.cooldown * 1000 + 50);
    }
    return result;
  } catch (error) {
    showAction(error.name === "AbortError" ? "The request timed out." : error.message, 20);
    return null;
  } finally {
    busy = false;
    renderControls();
  }
}

function followReboot(online, dish) {
  if (!reboot) return;
  const elapsed = (Date.now() - reboot.at) / 1000;
  if (!online) {
    reboot.down = true;
    showAction("The dish is restarting… " + duration(elapsed) + " so far.");
  } else if (reboot.down || (Number.isFinite(dish.uptime) && dish.uptime < elapsed + 20)) {
    reboot = null;
    showAction("The dish is back online after " + duration(elapsed) + ".", 60);
    renderControls();
  } else if (elapsed > 180) {
    reboot = null;
    showAction("The dish acknowledged the reboot but has not restarted.", 60);
    renderControls();
  }
}

$("reboot").addEventListener("click", async () => {
  if (!await confirmAction("Reboot the dish?", "Internet service will be interrupted while the dish restarts.", "Reboot dish")) return;
  if (await command("reboot", null, "Sending reboot request…")) {
    reboot = { at: Date.now(), down: false };
    showAction("Reboot acknowledged. Waiting for the dish to restart…");
    renderControls();
    refresh(true);
  }
});

$("stow").addEventListener("click", async () => {
  const unstow = Boolean(snapshot?.dish.stow_requested);
  const confirmed = unstow
    ? await confirmAction("Unstow the dish?", "The dish will point back at the sky and reconnect.", "Unstow dish")
    : await confirmAction("Stow the dish?", "The dish will fold flat and go offline until it is unstowed.", "Stow dish");
  if (confirmed && await command(unstow ? "unstow" : "stow", null, "Sending request…")) {
    snapshot.dish.stow_requested = !unstow;
    showAction(unstow ? "Unstow requested." : "Stow requested.", 30);
    refresh(true);
  }
});

$("clear-map").addEventListener("click", async () => {
  const confirmed = await confirmAction("Reset the obstruction map?",
    "The dish will forget what it has learned about obstructions and map the sky again over the next hours.", "Reset map");
  if (confirmed && await command("clear-obstruction-map", null, "Sending request…")) {
    showAction("Obstruction map reset.", 30);
    refresh(true);
  }
});

$("snow-mode").addEventListener("change", async (event) => {
  const mode = event.target.value;
  const confirmed = await confirmAction("Change snow melt mode?",
    "Set the dish heater to " + label(mode).toLowerCase() + ".", "Change mode");
  if (confirmed && await command("snow-melt", { mode }, "Sending request…")) {
    snapshot.dish.snow_melt = mode;
    showAction("Snow melt mode set to " + label(mode).toLowerCase() + ".", 30);
  } else if (snapshot?.dish.snow_melt) {
    event.target.value = snapshot.dish.snow_melt;
  }
  event.target.blur();
  refresh(true);
});

$("confirm-ok").addEventListener("click", () => dialog.close("ok"));
$("confirm-cancel").addEventListener("click", () => dialog.close(""));

// -- loading --------------------------------------------------------------------------------

async function request(path, options = {}) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 20_000);
  try {
    const response = await fetch(path, { ...options, signal: controller.signal, cache: "no-store" });
    const data = await response.json().catch(() => null);
    if (!response.ok) {
      const error = new Error(data?.error || "Request failed.");
      error.status = response.status;
      throw error;
    }
    return data;
  } finally {
    clearTimeout(timeout);
  }
}

async function refresh(fresh = false) {
  if (refreshing) return;
  refreshing = true;
  $("refresh").disabled = true;
  clearTimeout(timer);
  try {
    snapshot = await request("/api/status" + (fresh === true ? "?refresh=1" : ""));
    pollSeconds = Number.isFinite(snapshot.poll_seconds) ? snapshot.poll_seconds : pollSeconds;
  } catch (error) {
    const message = error.status === 401 ? "You are signed out. Reload the page to sign in again."
      : error.status === 429 ? error.message
        : "Could not load telemetry from the dashboard server.";
    snapshot = { dish: { available: false, error: message }, health: [], role: snapshot?.role };
  }
  try {
    renderStatus();
    if (snapshot.checked_at) {
      const stale = Date.now() - historyLoadedAt >= Math.max(pollSeconds, trend?.step ?? 0) * 1000 - 500;
      if (!trend || stale || fresh === true) loadHistory();
      if (snapshot.sequence !== logSequence) loadLog();
      if (snapshot.sky_sequence !== skySequence) loadSky();
    }
  } finally {
    refreshing = false;
    $("refresh").disabled = false;
    if (!document.hidden) timer = setTimeout(refresh, pollSeconds * 1000);
  }
}

$("refresh").addEventListener("click", () => refresh(true));
for (const button of document.querySelectorAll(".ranges button")) {
  button.addEventListener("click", () => {
    range = button.dataset.range;
    try { localStorage.setItem("range", range); } catch { /* storage is optional */ }
    renderRanges();
    loadHistory();
  });
}

// A hidden tab stops polling; the server keeps recording, so nothing is lost.
document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    clearTimeout(timer);
    closeLive();   // the dish reader stops when no page is following it
  } else {
    refresh();
    openLive();
  }
});

function updateNav() {
  const current = window.location.hash || "#overview";
  for (const link of document.querySelectorAll("nav a")) {
    if (link.hash === current) link.setAttribute("aria-current", "location");
    else link.removeAttribute("aria-current");
  }
}
window.addEventListener("hashchange", updateNav);
new ResizeObserver(drawCharts).observe($("chart-traffic"));
updateNav();
renderRanges();
refresh();
