"""The latest reading in Prometheus text format."""

import math
from datetime import datetime


def _escape(value):
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


class _Page:
    def __init__(self):
        self.lines = []

    def add(self, name, kind, text, value, labels=None):
        if isinstance(value, bool):
            value = int(value)
        if not isinstance(value, (int, float)) or not math.isfinite(value):
            return
        self.lines.append(f"# HELP {name} {text}")
        self.lines.append(f"# TYPE {name} {kind}")
        self.sample(name, value, labels)

    def sample(self, name, value, labels=None):
        if labels:
            pairs = ",".join(f'{key}="{_escape(item)}"' for key, item in labels.items())
            name = f"{name}{{{pairs}}}"
        self.lines.append(f"{name} {value!r}")


def render(snapshot, counters):
    """Metrics for one status snapshot. Identifiers such as the dish ID are left out on purpose."""
    dish = snapshot.get("dish") or {}
    available = bool(dish.get("available"))
    page = _Page()
    page.add("starlink_dish_reachable", "gauge", "Whether the monitor can read the dish API.", available)
    page.add("starlink_dish_connected", "gauge", "Whether the dish reports a working satellite link.",
             available and dish.get("state") == "CONNECTED")
    if snapshot.get("checked_at"):
        page.add("starlink_dish_last_poll_timestamp_seconds", "gauge", "Unix time of the latest reading.",
                 int(datetime.fromisoformat(snapshot["checked_at"]).timestamp()))
    page.add("starlink_dish_outages_total", "counter",
             "Outages reported by the dish since the monitor started.", counters.get("outages"))
    page.add("starlink_dish_outage_seconds_total", "counter",
             "Total length of those outages.", float(counters.get("outage_seconds") or 0))
    if not available:
        return "\n".join(page.lines) + "\n"

    page.add("starlink_dish_info", "gauge", "Dish hardware and firmware.", 1, {
        "hardware": dish.get("hardware") or "", "software": dish.get("software") or "",
    })
    page.add("starlink_dish_state", "gauge", "The connection state the dish reports.", 1, {
        "state": dish.get("state") or "UNKNOWN",
    })
    obstruction = dish.get("obstruction") or {}
    latency = dish.get("latency_ms")
    for name, text, value in (
        ("starlink_dish_uptime_seconds", "Time since the dish booted.", dish.get("uptime")),
        ("starlink_dish_downlink_bits_per_second", "Current download throughput.", dish.get("downlink_bps")),
        ("starlink_dish_uplink_bits_per_second", "Current upload throughput.", dish.get("uplink_bps")),
        ("starlink_dish_pop_ping_latency_seconds", "Round trip time to the Starlink point of presence.",
         latency / 1000 if isinstance(latency, (int, float)) else None),
        ("starlink_dish_pop_ping_drop_ratio", "Share of pings to the point of presence that were lost.",
         dish.get("drop_rate")),
        ("starlink_dish_obstruction_ratio", "Share of the sky the dish sees as obstructed.",
         obstruction.get("fraction")),
        ("starlink_dish_obstruction_time_ratio", "Share of time the dish was obstructed.",
         obstruction.get("time_fraction")),
        ("starlink_dish_currently_obstructed", "Whether the dish is obstructed right now.",
         obstruction.get("currently")),
        ("starlink_dish_gps_satellites", "GPS satellites in view.", dish.get("gps_sats")),
        ("starlink_dish_ethernet_speed_mbps", "Negotiated Ethernet link speed.", dish.get("eth_speed_mbps")),
        ("starlink_dish_power_watts", "Power drawn by the dish.", dish.get("power_w")),
    ):
        page.add(name, "gauge", text, value)

    checks = snapshot.get("health") or []
    if checks:
        page.lines.append("# HELP starlink_dish_alert Whether a dish health alert is raised.")
        page.lines.append("# TYPE starlink_dish_alert gauge")
        for check in checks:
            page.sample("starlink_dish_alert", int(check["active"]), {"alert": check["key"]})
    return "\n".join(page.lines) + "\n"
