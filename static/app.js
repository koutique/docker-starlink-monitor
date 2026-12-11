"use strict";

const $ = (id) => document.getElementById(id);
const set = (id, value) => { $(id).textContent = value; };
const blank = "—";
const interval = 10_000;
const period = 5 * 60_000;
const samples = [];
let lastSample;
let refreshing = false;
let rebooting = false;
let canReboot = false;
let timer;

const number = (value, digits = 1) => Number.isFinite(value)
  ? value.toLocaleString(undefined, { minimumFractionDigits: digits, maximumFractionDigits: digits })
  : blank;
const unit = (value, suffix, digits = 1) => Number.isFinite(value)
  ? number(value, digits) + suffix
  : blank;
const label = (value) => value
  ? value.toLowerCase().replaceAll("_", " ").replace(/^./, char => char.toUpperCase())
  : blank;

function uptime(seconds) {
  if (!Number.isFinite(seconds)) return blank;
  const minutes = Math.floor(seconds / 60);
  const days = Math.floor(minutes / 1440);
  const hours = Math.floor(minutes / 60) % 24;
  if (days) return days + "d " + hours + "h " + minutes % 60 + "m";
  if (hours) return hours + "h " + minutes % 60 + "m";
  return minutes ? minutes + "m" : Math.floor(seconds) + "s";
}

function renderAlignment(alignment) {
  const a = alignment ?? {};
  const azimuth = a.target_azimuth - a.azimuth;
  const rotation = ((azimuth + 180) % 360 + 360) % 360 - 180;
  const tilt = a.target_elevation - a.elevation;
  const complete = [a.elevation, a.target_elevation, a.azimuth, a.target_azimuth].every(Number.isFinite);
  const guidance = complete && (a.elevation !== 0 || a.target_elevation !== 0);
  const aligned = guidance && Math.abs(tilt) < 1 && Math.abs(rotation) < 1;
  set("alignment-note", aligned ? "Dish is well aligned" : guidance ? "Dish positioning data" : "Alignment data unavailable");
  set("tilt-change", guidance ? unit(Math.abs(tilt), tilt < 0 ? "° ↓" : tilt > 0 ? "° ↑" : "°", 2) : blank);
  set("azimuth-change", guidance ? unit(Math.abs(rotation), rotation < 0 ? "° ↶" : rotation > 0 ? "° ↻" : "°", 2) : blank);
  set("tilt", unit(a.tilt, "°", 2));
  set("alignment-elevation", complete ? unit(a.elevation, "°", 2) + " → " + unit(a.target_elevation, "°", 2) : blank);
  set("azimuth", complete ? unit(a.azimuth, "°", 2) + " → " + unit(a.target_azimuth, "°", 2) : blank);
  set("attitude", label(a.attitude?.replace(/^FILTER_/, "")));
}

const alertRows = [
  ["heating", "Heater idle", "Heater active"],
  ["throttle", "Normal temperature", "Thermal throttling"],
  ["shutdown", "No thermal shutdown", "Thermal shutdown"],
  ["psu_throttle", "PSU temperature normal", "PSU thermal throttling"],
  ["motors", "No motor alert", "Motors stuck"],
  ["mast", "No mast alert", "Mast is not vertical"],
  ["slow_ethernet", "No Ethernet alert", "Slow Ethernet"],
  ["roaming", "No roaming alert", "Moving too fast"],
  ["update", "No software update in progress", "Update"],
  ["obstructed", "No obstruction alert", "Dish obstructed"],
  ["disabled", "Service enabled", "Service state"],
];

function renderAlerts(dish) {
  const flags = {
    ...dish.alerts,
    update: dish.software_update ? dish.software_update !== "IDLE" : null,
    obstructed: dish.currently_obstructed === true || dish.fraction_obstructed >= 0.005
      ? true : dish.currently_obstructed ?? null,
    disabled: dish.disablement && dish.disablement !== "UNKNOWN_REASON" ? dish.disablement !== "OKAY" : null,
  };
  const supported = alertRows.filter(([key]) => typeof flags[key] === "boolean");
  const count = supported.filter(([key]) => flags[key]).length;
  set("health-summary", !supported.length ? "Health data unavailable"
    : count ? count + (count === 1 ? " active alert" : " active alerts") : "No active alerts");
  const rows = supported.map(([key, normal, alert]) => {
    const row = document.createElement("li");
    const dot = document.createElement("i");
    row.dataset.level = dot.dataset.level = flags[key] ? "alert" : "normal";
    const display = key === "update" && flags[key] ? alert + " · " + label(dish.software_update)
      : key === "disabled" && flags[key] ? alert + " · " + label(dish.disablement)
        : flags[key] ? alert : normal;
    row.append(dot, display);
    return row;
  });
  $("alerts").replaceChildren(...rows);
  set("snow", label(dish.snow_melt));
}

function renderStatus(snapshot) {
  const dish = snapshot.dish;
  const online = dish.available && dish.state === "CONNECTED";
  $("connection").dataset.status = snapshot.demo ? "limited" : online ? "online" : dish.available ? "limited" : "offline";
  set("connection-text", snapshot.demo ? "Demo mode" : online ? "Connected" : dish.available ? label(dish.state) : "Dish unreachable");
  if (snapshot.target) set("target", snapshot.target);
  $("connection-error").hidden = dish.available;
  set("connection-error", dish.error ?? "");
  set("downlink", number(Number.isFinite(dish.downlink_bps) ? dish.downlink_bps / 1e6 : null));
  set("uplink", number(Number.isFinite(dish.uplink_bps) ? dish.uplink_bps / 1e6 : null));
  set("latency", number(dish.latency_ms));
  set("obstruction", number(dish.fraction_obstructed == null ? null : dish.fraction_obstructed * 100, 2));
  set("obstruction-note", dish.currently_obstructed === true ? "Currently obstructed" : "Sky obstruction");
  set("uptime", uptime(dish.uptime));
  set("drop", unit(dish.drop_rate == null ? null : dish.drop_rate * 100, "%", 2));
  set("snr", dish.snr_above_noise == null ? blank : dish.snr_above_noise ? "Yes" : "No");
  set("ethernet", unit(dish.eth_speed_mbps, " Mbps", 0));
  set("gps", dish.gps_valid === false ? "No fix" : number(dish.gps_sats, 0));
  set("elevation", unit(dish.elevation_deg, "°"));
  set("hardware-top", dish.hardware || "Starlink terminal");
  set("hardware", dish.hardware || blank);
  set("software", dish.software || blank);
  set("dish-id", dish.dish_id || blank);
  renderAlignment(dish.alignment);
  renderAlerts(dish);

  canReboot = Boolean(snapshot.can_reboot && dish.available);
  $("reboot").disabled = !canReboot || rebooting;
  set("reboot-note", snapshot.can_reboot === false ? "Set a dashboard password to enable reboot." : "");

  if (snapshot.checked_at) {
    set("last-update", "Last checked " + new Date(snapshot.checked_at).toLocaleTimeString());
  } else {
    set("last-update", "Last check failed");
  }
  if (!snapshot.checked_at || snapshot.checked_at !== lastSample) {
    const down = dish.downlink_bps;
    const up = dish.uplink_bps;
    samples.push({
      time: Date.now(),
      down: Number.isFinite(down) ? Math.max(0, down / 1e6) : null,
      up: Number.isFinite(up) ? Math.max(0, up / 1e6) : null,
    });
    lastSample = snapshot.checked_at;
  }
  drawChart();
}

function svg(tag, attributes, content) {
  const element = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attributes)) element.setAttribute(key, value);
  if (content !== undefined) element.textContent = content;
  return element;
}

function drawChart() {
  const plot = $("plot");
  const { width, height } = plot.getBoundingClientRect();
  if (width < 50 || height < 30) return;

  const start = Date.now() - period;
  while (samples.length && samples[0].time < start) samples.shift();
  const values = samples.flatMap(({ down, up }) => [down, up]).filter(Number.isFinite);
  const max = Math.max(10, ...values);
  const magnitude = 10 ** Math.floor(Math.log10(max / 4));
  const step = Math.ceil(max / 4 / magnitude) * magnitude;
  const left = 40;
  const right = width - 4;
  const top = 7;
  const bottom = height - 8;
  const x = (time) => left + (time - start) / period * (right - left);
  const y = (value) => bottom - value / (step * 4) * (bottom - top);
  const nodes = [];
  plot.setAttribute("viewBox", [0, 0, width, height].join(" "));

  for (let tick = 0; tick <= 4; tick++) {
    const value = tick * step;
    const row = y(value);
    const tickLabel = value >= 10000 ? number(value / 1000, 0) + "k" : number(value, 0);
    nodes.push(svg("line", { x1: left, y1: row, x2: right, y2: row, class: "chart-grid" }));
    nodes.push(svg("text", { x: left - 7, y: row + 3, "text-anchor": "end", class: "chart-label" }, tickLabel));
  }
  for (const series of ["down", "up"]) {
    let path = "";
    let previous;
    for (const sample of samples) {
      if (sample[series] === null) {
        previous = undefined;
        continue;
      }
      const point = [x(sample.time), y(sample[series])];
      const contiguous = previous && sample.time - previous.time < 3 * interval;
      path += (contiguous ? "L" : "M") + point.join(",");
      nodes.push(svg("circle", { cx: point[0], cy: point[1], r: 2.5, class: "chart-dot-" + series }));
      previous = sample;
    }
    nodes.push(svg("path", { d: path, class: "chart-line chart-" + series }));
  }

  plot.replaceChildren(...nodes);
  const readingCount = samples.filter(sample => sample.down !== null || sample.up !== null).length;
  $("plot-status").hidden = readingCount >= 2;
  set("plot-status", readingCount ? "Collecting traffic readings…" : "Waiting for dish readings…");
}

async function request(path, options) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 20_000);
  try {
    const response = await fetch(path, { ...options, signal: controller.signal, cache: "no-store" });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "Request failed.");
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
    renderStatus(await request("/api/status" + (fresh ? "?refresh=1" : "")));
  } catch {
    renderStatus({ dish: { available: false, error: "Could not load telemetry from the dashboard server." } });
  } finally {
    refreshing = false;
    $("refresh").disabled = false;
    timer = setTimeout(refresh, interval);
  }
}

const dialog = $("reboot-dialog");
$("refresh").addEventListener("click", () => refresh(true));
$("reboot").addEventListener("click", () => dialog.showModal());
$("reboot-cancel").addEventListener("click", () => dialog.close());
$("reboot-confirm").addEventListener("click", async () => {
  dialog.close();
  rebooting = true;
  $("reboot").disabled = true;
  $("action-status").hidden = false;
  set("action-status", "Sending reboot request…");
  try {
    const result = await request("/api/dish/reboot", {
      method: "POST",
      headers: { "X-Starlink-Action": "reboot" },
    });
    set("action-status", result.demo ? "Demo reboot acknowledged." : "Reboot acknowledged. Waiting for the dish to reconnect.");
    refresh(true);
  } catch (error) {
    set("action-status", error.name === "AbortError" ? "The reboot request timed out." : error.message);
  } finally {
    rebooting = false;
    $("reboot").disabled = !canReboot;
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
new ResizeObserver(drawChart).observe($("chart"));
updateNav();
refresh();
