"""Access to the dish: the bundled gRPC client, or simulated telemetry in demo mode."""

import json
import math
import subprocess
import time

CLIENT = "starlink-dish"
SNOW_MELT_MODES = {"AUTO": "auto", "ALWAYS_ON": "always-on", "ALWAYS_OFF": "always-off"}
ACTIONS = ("reboot", "stow", "unstow", "snow-melt", "clear-obstruction-map")
LIVE_INTERVAL_MS = 100       # live alignment: about ten readings a second

ALERT_FLAGS = (
    "motors_stuck", "thermal_throttle", "thermal_shutdown", "power_supply_thermal_throttle",
    "mast_not_near_vertical", "unexpected_location", "slow_ethernet_speeds",
    "slow_ethernet_speeds_100", "roaming", "install_pending", "is_heating", "is_power_save_idle",
    "moving_while_not_mobile", "moving_too_fast_for_policy", "dbf_telem_stale",
    "low_motor_current", "lower_signal_than_predicted", "obstruction_map_reset",
)


class DishError(Exception):
    """The dish could not be read or did not accept a command."""

    def __init__(self, message, kind="error"):
        super().__init__(message)
        self.kind = kind


class Dish:
    """Runs the gRPC client once per request and returns its JSON answer."""

    def __init__(self, url, run=subprocess.run, popen=subprocess.Popen):
        self.url = url
        self.run = run
        self.popen = popen

    def _call(self, command, *options):
        try:
            process = self.run(
                [CLIENT, command, "-d", self.url, *options],
                capture_output=True, check=True, timeout=12,
            )
            result = json.loads(process.stdout)
        except FileNotFoundError as error:
            raise DishError("The Starlink gRPC client is missing from this installation.", "internal") from error
        except subprocess.TimeoutExpired as error:
            raise DishError("The dish connection timed out.", "timeout") from error
        except (subprocess.CalledProcessError, ValueError) as error:
            raise DishError("The Starlink gRPC client returned an invalid response.", "internal") from error
        if not isinstance(result, dict):
            raise DishError("The Starlink gRPC client returned an invalid response.", "internal")
        if result.get("error"):
            kind = str(result.get("kind") or "error")
            if kind == "unreachable":
                raise DishError("The dashboard could not reach the dish on its gRPC port.", kind)
            raise DishError(str(result["error"]), kind)
        return result

    def sample(self, since=None, obstruction_map=False):
        """Telemetry plus the history samples recorded after counter `since`."""
        options = ["--history"]
        if since is not None:
            options += ["--since", str(int(since))]
        if obstruction_map:
            options.append("--obstruction-map")
        dish = self._call("dish", *options)
        if not dish.get("available"):
            raise DishError("The dish API returned no telemetry.", "invalid")
        return dish

    def watch(self, interval_ms=LIVE_INTERVAL_MS):
        """Alignment readings over one dish connection, as they arrive, until the generator is closed.

        A reading the dish could not give arrives as {"error": ..., "kind": ...}; the client then
        reconnects by itself. Closing the generator ends the client.
        """
        try:
            process = self.popen(
                [CLIENT, "watch", "-d", self.url, "--interval-ms", str(int(interval_ms))],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1,
            )
        except FileNotFoundError as error:
            raise DishError("The Starlink gRPC client is missing from this installation.", "internal") from error
        try:
            for line in process.stdout:
                try:
                    reading = json.loads(line)
                except ValueError:
                    continue
                if isinstance(reading, dict):
                    yield reading
        finally:
            process.kill()
            process.stdout.close()
            process.wait()

    def control(self, action, mode=None):
        if action not in ACTIONS:
            raise DishError("Unknown dish command.", "invalid")
        options = []
        if action == "snow-melt":
            if mode not in SNOW_MELT_MODES:
                raise DishError("Choose a snow melt mode: AUTO, ALWAYS_ON or ALWAYS_OFF.", "invalid")
            options = ["--mode", SNOW_MELT_MODES[mode]]
        result = self._call(action, *options)
        if not result.get("success"):
            raise DishError("The dish did not acknowledge the command.", "invalid")
        return result


class DemoDish:
    """A simulated dish with the same interface, so the whole dashboard can be tried without hardware.

    Telemetry is a pure function of the clock, which keeps backfilled history and live readings
    consistent. Commands change the simulation the way they change a real dish.
    """

    HISTORY_SECONDS = 24 * 3600      # a real dish keeps 15 minutes; the demo fills the whole chart
    OUTAGE_PERIOD = 1740
    OUTAGE_CAUSES = ("OBSTRUCTED", "NO_SATS", "NO_DOWNLINK")
    SILENT_SECONDS = 20              # after a reboot the API does not answer
    BOOT_SECONDS = 45                # ... and the link returns after this long
    MAP_SIZE = 123

    def __init__(self, clock=time.time, sleep=time.sleep):
        self.clock = clock
        self.sleep = sleep
        self.started_at = clock() - 502423   # when the simulated dish booted
        self.online_at = self.started_at     # when its link came up
        self.rebooted = False
        self.stowed = False
        self.snow_melt = "AUTO"
        self.map_cleared_at = None

    def _outage(self, moment):
        """The scripted outage covering `moment`, as (start, duration, cause), or None."""
        slot = int(moment // self.OUTAGE_PERIOD)
        start = slot * self.OUTAGE_PERIOD + 600 + slot * 37 % 400
        duration = 4 + slot * 13 % 22
        if start <= moment < start + duration:
            return start, duration, self.OUTAGE_CAUSES[slot % len(self.OUTAGE_CAUSES)]
        return None

    def _reading(self, moment):
        """(down_bps, up_bps, latency_ms, drop_rate, power_w) for one second."""
        if moment < self.online_at or self._outage(moment):
            return 0.0, 0.0, 0.0, 1.0, 38.0
        busy = 0.72 + 0.28 * math.sin(moment * math.tau / 86400 - 2.1)   # a daily rhythm
        down = (88e6 + math.sin(moment / 240) * 38e6 + math.sin(moment / 47) * 17e6 + math.sin(moment / 7.3) * 6e6) * busy
        up = (12e6 + math.cos(moment / 180) * 5e6 + math.sin(moment / 29) * 2.5e6) * busy
        latency = 27 + math.sin(moment / 95) * 4 + math.sin(moment / 11) * 1.5
        drop = 0.02 if int(moment) % 211 == 0 else 0.0
        power = (64.0 if self.snow_melt == "ALWAYS_ON" else 46.0) + math.sin(moment / 240) * 4
        return down, up, latency, drop, power

    def _history(self, now, since):
        current = int(now - self.started_at)
        available = min(current, self.HISTORY_SECONDS)
        count = min(current - since, available) if since is not None and since <= current else available
        readings = [self._reading(now - age) for age in range(count - 1, -1, -1)]
        outages = []
        slot = int(now // self.OUTAGE_PERIOD)
        for index in range(slot - self.HISTORY_SECONDS // self.OUTAGE_PERIOD, slot + 1):
            start = index * self.OUTAGE_PERIOD + 600 + index * 37 % 400
            duration = 4 + index * 13 % 22
            if self.online_at <= start and start + duration <= now:
                cause = self.OUTAGE_CAUSES[index % len(self.OUTAGE_CAUSES)]
                outages.append({"cause": cause, "start": float(start), "duration": float(duration), "did_switch": False})
        return {
            "current": current,
            "count": count,
            "down": [round(reading[0]) for reading in readings],
            "up": [round(reading[1]) for reading in readings],
            "latency": [round(reading[2], 1) for reading in readings],
            "drop": [reading[3] for reading in readings],
            "power": [round(reading[4], 1) for reading in readings],
            "outages": outages,
        }

    def _map(self, now):
        size = self.MAP_SIZE
        centre = (size - 1) / 2
        learning = self.map_cleared_at is not None and now - self.map_cleared_at < 90
        cells = []
        for row in range(size):
            for col in range(size):
                x, y = col - centre, row - centre
                radius = math.hypot(x, y)
                if radius > centre - 6 or learning:
                    cells.append(-1)
                    continue
                # A tree line low on one side of the sky.
                tree = math.hypot(x + 34, y - 30)
                cells.append(max(0, min(100, round((tree - 9) * 7))) if tree < 24 else 100)
        return {"rows": size, "cols": size, "max_theta_deg": 70.0, "reference_frame": "FRAME_EARTH", "cells": cells}

    def sample(self, since=None, obstruction_map=False):
        now = self.clock()
        if self.rebooted and now - self.started_at < self.SILENT_SECONDS:
            raise DishError("The dashboard could not reach the dish on its gRPC port.", "unreachable")
        booting = now < self.online_at
        scripted = None if booting else self._outage(now)
        if booting:
            outage = {"cause": "BOOTING", "start": self.started_at, "duration": now - self.started_at, "did_switch": False}
        elif self.stowed:
            outage = {"cause": "STOWED", "start": now, "duration": 0.0, "did_switch": False}
        elif scripted:
            outage = {"cause": scripted[2], "start": float(scripted[0]), "duration": now - scripted[0], "did_switch": False}
        else:
            outage = None
        down, up, latency, drop, power = self._reading(now)
        if outage:
            down, up, latency, drop = 0.0, 0.0, None, 1.0
        alerts = dict.fromkeys(ALERT_FLAGS, False)
        alerts["is_heating"] = self.snow_melt == "ALWAYS_ON"
        alerts["obstruction_map_reset"] = self.map_cleared_at is not None and now - self.map_cleared_at < 90
        dish = {
            "available": True,
            "state": outage["cause"] if outage else "CONNECTED",
            "disablement": "OKAY",
            "outage": outage,
            "uptime": max(0, int(now - self.started_at)),
            "hardware": "rev4_panda_prod2",
            "software": "2026.11.17.example",
            "dish_id": "DEMO-TERMINAL",
            "country_code": "XX",
            "bootcount": 43 if self.rebooted else 42,
            "latency_ms": latency,
            "drop_rate": drop,
            "downlink_bps": down,
            "uplink_bps": up,
            "snr_above_noise": not outage,
            "snr_persistently_low": False,
            "eth_speed_mbps": 1000,
            "gps_sats": 13,
            "gps_valid": True,
            "elevation_deg": 68.2,
            "azimuth_deg": 14.3,
            "power_w": round(power, 1),
            "obstruction": {
                "fraction": 0.0012, "time_fraction": 0.0004, "currently": bool(scripted and scripted[2] == "OBSTRUCTED"),
                "valid_s": 86000.0, "patches_valid": 8000, "avg_duration_s": 1.6, "avg_interval_s": 3400.0,
            },
            "alignment": {
                "attitude": "FILTER_CONVERGED", "actuator_state": "ACTUATOR_STATE_IDLE", "tilt": 13.4,
                "elevation": 68.2, "target_elevation": 68.6, "azimuth": 14.3, "target_azimuth": 14.9,
            },
            "has_actuators": "HAS_ACTUATORS_NO",
            "stow_requested": self.stowed,
            "alerts": alerts,
            "software_update": "IDLE",
            "update": {"reboot_ready": False, "requires_reboot": False, "progress": 0.0},
            "restrictions": {"downlink": "NO_LIMIT", "uplink": "NO_LIMIT"},
            "mobility_class": "STATIONARY",
            "class_of_service": "CONSUMER",
            "cell_disabled": False,
            "snow_melt": self.snow_melt,
            "history": self._history(now, since),
        }
        if obstruction_map:
            dish["obstruction_map"] = self._map(now)
        return dish

    def watch(self, interval_ms=LIVE_INTERVAL_MS):
        """Live alignment as if someone were turning and tilting the dish towards its target."""
        while True:
            now = self.clock()
            if self.rebooted and now - self.started_at < self.SILENT_SECONDS:
                yield {"error": "The dashboard could not reach the dish on its gRPC port.", "kind": "unreachable"}
            else:
                # Large swings that settle near the target and start again every two minutes.
                settle = math.exp(-(now % 120) / 30)
                tilt = 6 * settle * math.cos(now / 2.3) + 0.15 * math.sin(now * 7)
                rotation = 11 * settle * math.sin(now / 3.1) + 0.2 * math.sin(now * 5)
                yield {
                    "alignment": {
                        "attitude": "FILTER_CONVERGED", "actuator_state": "ACTUATOR_STATE_IDLE",
                        "tilt": round(13.4 + tilt, 3), "elevation": round(68.6 - tilt, 3), "target_elevation": 68.6,
                        "azimuth": round(14.9 - rotation, 3), "target_azimuth": 14.9,
                    },
                    "state": "STOWED" if self.stowed else "CONNECTED",
                    "obstructed": False,
                }
            self.sleep(interval_ms / 1000)

    def control(self, action, mode=None):
        now = self.clock()
        if action == "reboot":
            self.started_at = now
            self.online_at = now + self.BOOT_SECONDS
            self.rebooted = True
            self.stowed = False
        elif action in ("stow", "unstow"):
            self.stowed = action == "stow"
        elif action == "snow-melt":
            if mode not in SNOW_MELT_MODES:
                raise DishError("Choose a snow melt mode: AUTO, ALWAYS_ON or ALWAYS_OFF.", "invalid")
            self.snow_melt = mode
        elif action == "clear-obstruction-map":
            self.map_cleared_at = now
        else:
            raise DishError("Unknown dish command.", "invalid")
        return {"success": True, "demo": True}
