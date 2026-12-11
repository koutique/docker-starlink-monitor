"""The background sampler: latest telemetry, history, outage and event logs, and dish commands.

One thread reads the dish every few seconds. Web requests only ever read what it stored, so a
slow or unreachable dish cannot hold them up.
"""

import logging
import math
import threading
import time
from collections import deque
from datetime import datetime, timezone

from . import health
from .dish import DishError
from .history import FIELDS, RANGES, RETENTION, History

log = logging.getLogger("starlink.monitor")

POLL_SECONDS = 10
MIN_POLL_GAP = 1.0            # a manual refresh may not hit the dish more often than this
MAP_SECONDS = 300             # the obstruction map changes slowly
GPS_EPOCH = 315964800         # 6 January 1980 as Unix time
GPS_LEAP_SECONDS = 18
MAX_EVENTS = 300
MAX_OUTAGES = 1000
HISTORY_FAILURES_BEFORE_FALLBACK = 3
COOLDOWN_SECONDS = {"reboot": 30}
DEFAULT_COOLDOWN_SECONDS = 3
ACTION_LABELS = {
    "reboot": "Reboot",
    "stow": "Stow",
    "unstow": "Unstow",
    "snow-melt": "Snow melt mode change",
    "clear-obstruction-map": "Obstruction map reset",
}


def iso(moment):
    return datetime.fromtimestamp(moment, timezone.utc).isoformat(timespec="seconds")


def span(seconds):
    """A short human duration such as '42 s', '3 min 5 s' or '2 h 10 min'."""
    seconds = max(0, int(round(seconds)))
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min {seconds % 60} s"
    return f"{seconds // 3600} h {seconds % 3600 // 60} min"


def number(value):
    """A finite float, or None for anything the dish did not really measure."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


class Monitor:
    def __init__(self, dish, target, demo=False, outage_alert_seconds=60, notifier=None,
                 clock=time.time, poll_seconds=POLL_SECONDS):
        self.dish = dish
        self.target = target
        self.demo = demo
        self.outage_alert_seconds = outage_alert_seconds
        self.notifier = notifier
        self.clock = clock
        self.poll_seconds = poll_seconds

        self.lock = threading.Condition()      # guards all state below
        self.control_lock = threading.Lock()   # one dish command at a time
        self.history = History()
        self.events = deque(maxlen=MAX_EVENTS)
        self.outages = {}                       # start in ms -> outage reported by the dish
        self.outage_count = 0
        self.outage_seconds = 0.0
        self.sequence = 0                       # grows whenever events or outages change
        self.sky = None
        self.sky_error = None
        self.sky_checked = None
        self.sky_wanted = True
        self.sky_sequence = 0
        self.counter = None                     # the dish's history sample counter
        self.history_failures = 0
        self.previous = None                    # last telemetry the dish answered with
        self.raised = {}                        # check key -> wording, for alerts already logged
        self.offline_since = None
        self.offline_logged = False
        self.cooldowns = {}
        self.outbox = []
        self.polls_started = 0
        self.polls_done = 0
        self.snapshot = self._snapshot({"available": False, "error": "Waiting for the first dish reading."}, [], None)

        self.thread = None
        self._wake = threading.Event()
        self._stop = threading.Event()

    # -- sampling ---------------------------------------------------------------------------

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, name="dish-sampler", daemon=True)
            self.thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()

    def _run(self):
        while not self._stop.is_set():
            started = time.monotonic()
            self._wake.clear()
            try:
                self.poll()
            except Exception:  # the sampler must survive anything a poll throws
                log.exception("Reading the dish failed unexpectedly")
            if self._wake.wait(max(0.0, started + self.poll_seconds - time.monotonic())):
                self._stop.wait(max(0.0, started + MIN_POLL_GAP - time.monotonic()))

    def poll(self):
        """Read the dish once and fold the answer into the stored state."""
        with self.lock:
            self.polls_started += 1
            number_of_poll = self.polls_started
            since = self.counter
            now = self.clock()
            want_sky = self.sky_wanted or self.sky_checked is None or now - self.sky_checked >= MAP_SECONDS
        try:
            dish = self.dish.sample(since=since, obstruction_map=want_sky)
        except DishError as error:
            dish = {"available": False, "error": str(error)}
        now = self.clock()
        with self.lock:
            self._apply(dish, now, want_sky)
            self.polls_done = number_of_poll
            self.lock.notify_all()
        self._send_notifications()

    def _apply(self, dish, now, wanted_sky):
        history = dish.pop("history", None)
        sky = dish.pop("obstruction_map", None)
        checks = health.checks(dish)
        if dish.get("available"):
            self._ingest_history(dish, history, now)
            if wanted_sky:
                self._store_sky(sky, now)
            self._track(dish, checks, now)
        self._connectivity(dish, now)
        self.history.prune(now)
        self.snapshot = self._snapshot(dish, checks, now)

    def _snapshot(self, dish, checks, now):
        return {
            "dish": dish,
            "health": checks,
            "checked_at": iso(now) if now is not None else None,
            "target": self.target,
            "demo": self.demo,
            "poll_seconds": self.poll_seconds,
            "offline_since": iso(self.offline_since) if self.offline_since is not None else None,
            "sequence": self.sequence,
            "sky_sequence": self.sky_sequence,
        }

    def _ingest_history(self, dish, history, now):
        series = {}
        count = 0
        usable = (isinstance(history, dict) and not history.get("error")
                  and isinstance(history.get("current"), int) and isinstance(history.get("count"), int))
        if usable:
            count = history["count"]
            for field in FIELDS:
                values = history.get(field)
                if isinstance(values, list) and len(values) == count:
                    series[field] = values
            usable = "down" in series and "up" in series
        if not usable:
            # Firmware without history gets one reading per poll instead. A single failed
            # request is skipped: the next answer covers the gap from the dish's own buffer.
            self.history_failures += 1
            if self.counter is None or self.history_failures >= HISTORY_FAILURES_BEFORE_FALLBACK:
                self.history.add(now, (
                    number(dish.get("downlink_bps")), number(dish.get("uplink_bps")),
                    number(dish.get("latency_ms")), number(dish.get("drop_rate")), number(dish.get("power_w")),
                ))
            return
        self.history_failures = 0
        columns = [series.get(field) for field in FIELDS]
        for position in range(count):
            down, up, latency, drop, power = (
                number(column[position]) if column else None for column in columns
            )
            # The dish reports 0 ms for a second in which every ping was lost.
            if latency is not None and (latency <= 0 or (drop is not None and drop >= 1)):
                latency = None
            self.history.add(now - (count - 1 - position), (down, up, latency, drop, power))
        self.counter = history["current"]
        self._ingest_outages(history.get("outages"), now)

    def _ingest_outages(self, outages, now):
        if not isinstance(outages, list):
            return
        for outage in outages:
            if not isinstance(outage, dict):
                continue
            start, length = number(outage.get("start")), number(outage.get("duration"))
            if start is None or length is None or length < 0:
                continue
            # Dishes stamp outages in GPS time. Unix time read as GPS lands ten years ahead.
            moment = start + GPS_EPOCH - GPS_LEAP_SECONDS
            if moment > now + 86400:
                moment = start
            if not now - RETENTION <= moment <= now + 60:
                continue  # too old to show, or the dish clock was not set yet
            key = round(start * 1000)
            known = self.outages.get(key)
            if known is None:
                self.outages[key] = {
                    "time": iso(moment), "at": moment, "duration": round(length, 2),
                    "cause": str(outage.get("cause") or "UNKNOWN"), "switched": outage.get("did_switch") is True,
                }
                self.outage_count += 1
                self.outage_seconds += length
                self.sequence += 1
            elif abs(known["duration"] - length) >= 0.01:
                self.outage_seconds += length - known["duration"]
                known["duration"] = round(length, 2)
                self.sequence += 1
        expired = [key for key, outage in self.outages.items() if outage["at"] < now - RETENTION]
        for key in expired:
            del self.outages[key]
        for key in sorted(self.outages)[:max(0, len(self.outages) - MAX_OUTAGES)]:
            del self.outages[key]

    def _store_sky(self, sky, now):
        self.sky_checked = now
        self.sky_wanted = False
        if isinstance(sky, dict) and isinstance(sky.get("cells"), list) and not sky.get("error"):
            if self.sky is None or self.sky["cells"] != sky["cells"]:
                self.sky = dict(sky, updated_at=iso(now))
                self.sky_sequence += 1
            self.sky_error = None
        else:
            self.sky_error = str((sky or {}).get("error") or "The dish did not return an obstruction map.")

    def _track(self, dish, checks, now):
        """Log what changed since the previous reading."""
        active = {row["key"]: row for row in checks if row["active"]}
        for key, row in active.items():
            if key in health.QUIET or row["level"] == "info" or self.raised.get(key) == row["label"]:
                continue
            self.raised[key] = row["label"]
            self._event("alert", row["level"], row["label"] + ".", now, notify=True)
        for key in [key for key in self.raised if key not in active]:
            self._event("alert_cleared", "info", "Cleared: " + self.raised.pop(key) + ".", now, notify=True)

        previous = self.previous
        if previous is not None:
            before, after = number(previous.get("uptime")), number(dish.get("uptime"))
            if before is not None and after is not None and after + 30 < before:
                self._event("restart", "info", "The dish restarted.", now, notify=True)
            old, new = previous.get("software"), dish.get("software")
            if old and new and old != new:
                self._event("firmware", "info", f"Firmware changed from {old} to {new}.", now, notify=True)
        self.previous = dish

    def _connectivity(self, dish, now):
        """Report a loss of service once it has lasted long enough to matter."""
        if dish.get("available") and dish.get("state") == "CONNECTED":
            if self.offline_logged:
                self._event("online", "info", f"Back online after {span(now - self.offline_since)}.", now, notify=True)
            self.offline_since = None
            self.offline_logged = False
            return
        if self.offline_since is None:
            self.offline_since = now
        if self.offline_logged or now - self.offline_since < self.outage_alert_seconds:
            return
        self.offline_logged = True
        if dish.get("available"):
            kind, reason = "offline", "The dish is not connected: " + health.label(dish.get("state") or "unknown").lower()
        else:
            kind, reason = "unreachable", (dish.get("error") or "The dish is unreachable.").rstrip(".")
        lasted = now - self.offline_since
        suffix = f" (for {span(lasted)})." if lasted >= 1 else "."
        self._event(kind, "warning", reason + suffix, now, notify=True)

    def _event(self, kind, level, message, now, notify=False):
        self.sequence += 1
        event = {"id": self.sequence, "time": iso(now), "kind": kind, "level": level, "message": message}
        self.events.appendleft(event)
        log.log(logging.INFO if level == "info" else logging.WARNING, "event: %s", message)
        if notify and self.notifier is not None:
            self.outbox.append(event)

    def _send_notifications(self):
        with self.lock:
            outbox, self.outbox = self.outbox, []
        for event in outbox:
            self.notifier.notify(event)

    # -- what the web layer reads -----------------------------------------------------------

    def status(self):
        with self.lock:
            return self.snapshot

    def refresh(self, wait=4.0):
        """Ask for a new reading now and wait briefly for it; falls back to the stored one."""
        deadline = time.monotonic() + wait
        with self.lock:
            if self.thread is None:
                return self.snapshot
            wanted = self.polls_started + 1
            self._wake.set()
            while self.polls_done < wanted:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.lock.wait(remaining)
            return self.snapshot

    def series(self, name):
        seconds, step = RANGES[name]
        with self.lock:
            return dict(self.history.series(self.clock(), seconds, step), range=name)

    def log_entries(self):
        with self.lock:
            outages = sorted(self.outages.values(), key=lambda outage: outage["at"], reverse=True)
            return {
                "sequence": self.sequence,
                "events": list(self.events)[:100],
                "outages": [{key: value for key, value in outage.items() if key != "at"} for outage in outages[:200]],
                "outage_count": len(outages),
                "outage_seconds": round(sum(outage["duration"] for outage in outages), 1),
            }

    def obstruction_map(self):
        with self.lock:
            if self.sky is not None:
                return dict(self.sky, sequence=self.sky_sequence)
            return {"error": self.sky_error or "The obstruction map has not been read yet."}

    def counters(self):
        """Totals since the monitor started, for metrics."""
        with self.lock:
            return {"outages": self.outage_count, "outage_seconds": self.outage_seconds}

    # -- commands ---------------------------------------------------------------------------

    def control(self, action, actor, mode=None):
        """Send a command to the dish. Returns an HTTP status line and a JSON body."""
        cooldown = COOLDOWN_SECONDS.get(action, DEFAULT_COOLDOWN_SECONDS)
        with self.control_lock:
            remaining = self.cooldowns.get(action, 0.0) - time.monotonic()
            if remaining > 0:
                wait = math.ceil(remaining)
                message = ("A reboot was already requested. Wait for the dish to reconnect." if action == "reboot"
                           else f"That was just requested. Try again in {wait} s.")
                return "429 Too Many Requests", {"error": message, "retry_after": wait}
            try:
                self.dish.control(action, mode)
            except DishError as error:
                log.warning("command: %s by %s failed: %s", action, actor, error)
                invalid = error.kind == "invalid"
                return ("400 Bad Request" if invalid else "502 Bad Gateway"), {"error": str(error)}
            self.cooldowns[action] = time.monotonic() + cooldown
        detail = ACTION_LABELS[action]
        if action == "snow-melt":
            detail = "Snow melt mode set to " + health.label(mode).lower()
        with self.lock:
            self._event("command", "info", f"{detail} · requested by {actor}.", self.clock())
            if action == "clear-obstruction-map":
                self.sky_wanted = True
        self._wake.set()
        return "200 OK", {"success": True, "demo": self.demo, "cooldown": cooldown}
