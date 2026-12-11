"""Turns dish telemetry into a list of health checks shared by the page, events and metrics."""

# key, wording while clear, wording while raised, level
ALERTS = (
    ("thermal_shutdown", "No thermal shutdown", "Thermal shutdown", "critical"),
    ("thermal_throttle", "Normal temperature", "Thermal throttling", "warning"),
    ("power_supply_thermal_throttle", "PSU temperature normal", "PSU thermal throttling", "warning"),
    ("motors_stuck", "No motor alert", "Motors stuck", "warning"),
    ("low_motor_current", "Motor current normal", "Low motor current", "warning"),
    ("mast_not_near_vertical", "Mast is vertical", "Mast is not vertical", "warning"),
    ("slow_ethernet_speeds", "Ethernet speed normal", "Slow Ethernet link", "warning"),
    ("slow_ethernet_speeds_100", "No 100 Mbps Ethernet limit", "Ethernet limited to 100 Mbps", "warning"),
    ("lower_signal_than_predicted", "Signal as predicted", "Signal lower than predicted", "warning"),
    ("unexpected_location", "Location as expected", "Unexpected location", "warning"),
    ("moving_while_not_mobile", "No movement alert", "Moving without a mobility plan", "warning"),
    ("moving_too_fast_for_policy", "Speed within plan limits", "Moving too fast for the service plan", "warning"),
    ("roaming", "Not roaming", "Roaming", "info"),
    ("install_pending", "No install pending", "Software install pending", "info"),
    ("is_heating", "Heater idle", "Heater active", "info"),
    ("is_power_save_idle", "Not in power save", "Power save idle", "info"),
    ("dbf_telem_stale", "Beam telemetry current", "Beam telemetry stale", "info"),
    ("obstruction_map_reset", "Obstruction map intact", "Obstruction map was reset", "info"),
)

# Checks that flap in normal operation; they are shown but never logged or notified.
QUIET = frozenset({"obstructed"})
# Sky obstruction above this share is worth an alert (the Starlink app uses a similar bar).
OBSTRUCTION_THRESHOLD = 0.005
NOT_RESTRICTED = frozenset({"NO_LIMIT", "UNKNOWN"})
NOT_UPDATING = frozenset({"IDLE", "DISABLED", "SOFTWARE_UPDATE_STATE_UNKNOWN"})
NOT_DISABLED = frozenset({"OKAY", "UNKNOWN_STATE"})


def label(value):
    """PROTO_NAME -> 'Proto name'."""
    text = str(value or "").replace("_", " ").strip().lower()
    return text[:1].upper() + text[1:]


def _check(key, active, clear, raised, level):
    return {"key": key, "active": active, "label": raised if active else clear, "level": level if active else "ok"}


def checks(dish):
    """Every check this dish reports, as dicts with key, active, label and level."""
    if not dish.get("available"):
        return []
    rows = []
    alerts = dish.get("alerts") or {}
    for key, clear, raised, level in ALERTS:
        if isinstance(alerts.get(key), bool):
            rows.append(_check(key, alerts[key], clear, raised, level))

    obstruction = dish.get("obstruction") or {}
    fraction = obstruction.get("fraction")
    if isinstance(obstruction.get("currently"), bool) or isinstance(fraction, (int, float)):
        blocked = obstruction.get("currently") is True
        obstructed = blocked or (fraction or 0) >= OBSTRUCTION_THRESHOLD
        raised = "Obstructed right now" if blocked else f"Sky partly obstructed · {(fraction or 0) * 100:.1f} %"
        rows.append(_check("obstructed", obstructed, "No obstruction alert", raised, "warning"))

    if isinstance(dish.get("snr_persistently_low"), bool):
        rows.append(_check("snr_persistently_low", dish["snr_persistently_low"],
                           "Signal strength normal", "Signal persistently low", "warning"))

    update = dish.get("software_update")
    if update:
        rows.append(_check("update", update not in NOT_UPDATING, "No software update in progress",
                           "Update · " + label(update), "info"))
    details = dish.get("update") or {}
    if isinstance(details.get("reboot_ready"), bool):
        ready = details["reboot_ready"] or details.get("requires_reboot") is True or update == "REBOOT_REQUIRED"
        rows.append(_check("update_reboot", ready, "No update waiting for a reboot",
                           "Update ready · reboot to install", "info"))

    restrictions = dish.get("restrictions") or {}
    for direction, name in (("downlink", "Download"), ("uplink", "Upload")):
        reason = restrictions.get(direction)
        if reason:
            rows.append(_check("restricted_" + direction, reason not in NOT_RESTRICTED,
                               name + " speed not limited", name + " speed limited · " + label(reason), "warning"))

    if isinstance(dish.get("cell_disabled"), bool):
        rows.append(_check("cell_disabled", dish["cell_disabled"], "Service cell enabled",
                           "Service cell disabled", "critical"))
    disablement = dish.get("disablement")
    if disablement and disablement != "UNKNOWN_STATE":
        rows.append(_check("service", disablement not in NOT_DISABLED, "Service enabled",
                           "Service state · " + label(disablement), "critical"))
    return rows
