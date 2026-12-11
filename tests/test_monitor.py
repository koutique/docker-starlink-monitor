import unittest

from starlink_monitor import health, metrics
from starlink_monitor.dish import DishError
from starlink_monitor.history import History
from starlink_monitor.monitor import GPS_EPOCH, GPS_LEAP_SECONDS, Monitor, span

from .fakes import Clock, FakeDish, telemetry


class Recorder:
    def __init__(self):
        self.events = []

    def notify(self, event):
        self.events.append(event)


def history(current, down, **series):
    count = len(down)
    block = {"current": current, "count": count, "down": down, "up": [1e6] * count,
             "latency": [30.0] * count, "drop": [0.0] * count, "power": None, "outages": []}
    block.update(series)
    return block


class MonitorCase(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.dish = FakeDish()
        self.notifier = Recorder()
        self.monitor = Monitor(self.dish, "test-dish", notifier=self.notifier, clock=self.clock)

    def poll(self, advance=10, **changes):
        self.clock.advance(advance)
        if changes:
            self.dish.next = telemetry(**changes)
        self.monitor.poll()
        return self.monitor.status()

    def kinds(self):
        return [event["kind"] for event in self.monitor.log_entries()["events"]]


class HistoryTest(MonitorCase):
    def test_dish_history_is_ingested_once_and_resumed_from_the_counter(self):
        self.poll(history=history(100, [10e6] * 20))
        self.assertEqual(self.dish.calls[-1][0], None)
        self.poll(history=history(110, [30e6] * 10))
        self.assertEqual(self.dish.calls[-1][0], 100)
        series = self.monitor.series("15m")
        values = [value for value in series["down"] if value is not None]
        self.assertEqual(sum(values) / len(values) > 10e6, True)
        self.assertEqual(max(values), 30e6)
        self.assertEqual(min(values), 10e6)
        self.assertEqual(series["count"], 90)
        self.assertTrue(all(value is None for value in series["power"]))

    def test_lost_pings_do_not_count_as_latency(self):
        # Nine seconds on, the ten samples fill exactly one ten-second bucket.
        self.poll(advance=9, history=history(10, [1e6] * 10, latency=[0.0] * 5 + [40.0] * 5, drop=[1.0] * 5 + [0.0] * 5))
        series = self.monitor.series("15m")
        self.assertEqual([value for value in series["latency"] if value is not None], [40.0])
        self.assertEqual([value for value in series["drop"] if value is not None], [0.5])

    def test_firmware_without_history_falls_back_to_one_reading_per_poll(self):
        self.poll(downlink_bps=20e6)
        self.poll(downlink_bps=40e6, history={"error": "unsupported", "kind": "unsupported"})
        series = self.monitor.series("15m")
        self.assertEqual(sorted(value for value in series["down"] if value is not None), [20e6, 40e6])

    def test_a_single_history_failure_is_bridged_by_the_next_answer(self):
        self.poll(history=history(100, [10e6] * 10))
        self.poll(history={"error": "timeout"})
        self.assertEqual(self.monitor.counter, 100)
        self.poll(history=history(120, [10e6] * 20))
        self.assertEqual(self.dish.calls[-1][0], 100)

    def test_mismatched_series_are_ignored(self):
        self.poll(history=history(50, [10e6] * 10, latency=[30.0] * 3))
        series = self.monitor.series("15m")
        self.assertTrue(any(value is not None for value in series["down"]))
        self.assertTrue(all(value is None for value in series["latency"]))

    def test_buckets_average_and_ranges_downsample(self):
        store = History()
        for second in range(120):
            store.add(6000 + second, (100.0 if second < 60 else 300.0, None, None, None, None))
        fine = store.series(6119, 120, 10)
        self.assertEqual(fine["down"], [100] * 6 + [300] * 6)
        coarse = store.series(6119, 120, 60)
        self.assertEqual((coarse["down"], coarse["start"], coarse["step"]), ([100, 300], 6000, 60))
        store.prune(6000 + 86400 + 70)
        self.assertEqual(min(store.buckets) * 10, 6070)


class OutageTest(MonitorCase):
    def test_gps_and_unix_timestamps_both_land_on_wall_time(self):
        happened = self.clock.now - 300
        gps = happened - GPS_EPOCH + GPS_LEAP_SECONDS
        self.poll(history=history(10, [1e6] * 10, outages=[
            {"cause": "OBSTRUCTED", "start": gps, "duration": 4.2, "did_switch": False},
            {"cause": "NO_SATS", "start": happened + 100, "duration": 12.0, "did_switch": True},
        ]))
        log = self.monitor.log_entries()
        self.assertEqual([outage["cause"] for outage in log["outages"]], ["NO_SATS", "OBSTRUCTED"])
        self.assertEqual(log["outages"][1]["time"], "2027-01-15T07:55:00+00:00")
        self.assertEqual(log["outages"][0]["time"], "2027-01-15T07:56:40+00:00")
        self.assertEqual((log["outage_count"], log["outage_seconds"]), (2, 16.2))
        self.assertNotIn("at", log["outages"][0])

    def test_outages_are_not_duplicated_and_grow_in_place(self):
        outage = {"cause": "NO_SATS", "start": self.clock.now, "duration": 5.0, "did_switch": False}
        self.poll(history=history(10, [1e6] * 10, outages=[outage]))
        before = self.monitor.status()["sequence"]
        self.poll(history=history(20, [1e6] * 10, outages=[outage]))
        self.assertEqual(self.monitor.status()["sequence"], before)
        self.poll(history=history(30, [1e6] * 10, outages=[dict(outage, duration=9.0)]))
        log = self.monitor.log_entries()
        self.assertEqual((log["outage_count"], log["outages"][0]["duration"]), (1, 9.0))
        self.assertEqual(self.monitor.counters(), {"outages": 1, "outage_seconds": 9.0})

    def test_nonsense_timestamps_are_dropped(self):
        self.poll(history=history(10, [1e6] * 10, outages=[
            {"cause": "BOOTING", "start": 12.0, "duration": 3.0},        # dish clock not set
            {"cause": "BOOTING", "start": "soon", "duration": 3.0},
            {"cause": "BOOTING", "start": self.clock.now, "duration": -1},
            "not an outage",
        ]))
        self.assertEqual(self.monitor.log_entries()["outages"], [])


class EventTest(MonitorCase):
    def test_short_dropouts_are_not_reported(self):
        self.poll()
        self.poll(state="SEARCHING")
        self.poll(state="SEARCHING")
        self.poll()
        self.assertEqual(self.kinds(), [])
        self.assertEqual(self.notifier.events, [])

    def test_a_sustained_loss_is_reported_once_and_then_the_recovery(self):
        self.poll()
        for _ in range(8):
            status = self.poll(state="NO_SATS")
        self.assertIsNotNone(status["offline_since"])
        self.assertEqual(self.kinds(), ["offline"])
        self.assertIn("no sats", self.monitor.log_entries()["events"][0]["message"])
        status = self.poll(state="CONNECTED")
        self.assertIsNone(status["offline_since"])
        self.assertEqual(self.kinds(), ["online", "offline"])
        self.assertIn("1 min 20 s", self.monitor.log_entries()["events"][0]["message"])
        self.assertEqual([event["kind"] for event in self.notifier.events], ["offline", "online"])

    def test_an_unreachable_dish_is_reported_with_the_reason(self):
        self.poll()
        self.dish.next = DishError("The dashboard could not reach the dish on its gRPC port.", "unreachable")
        for _ in range(7):
            status = self.poll()
        self.assertFalse(status["dish"]["available"])
        self.assertEqual(status["health"], [])
        self.assertEqual(self.kinds(), ["unreachable"])
        self.assertIn("could not reach the dish", self.monitor.log_entries()["events"][0]["message"])

    def test_alerts_are_logged_when_raised_and_cleared(self):
        self.poll()
        alerts = dict(telemetry()["alerts"], thermal_throttle=True, is_heating=True)
        self.poll(alerts=alerts, obstruction={"fraction": 0.2, "currently": True})
        self.poll(alerts=alerts)
        self.assertEqual(self.kinds(), ["alert"])     # the heater and obstruction are not news
        self.assertEqual(self.monitor.log_entries()["events"][0]["message"], "Thermal throttling.")
        self.poll(alerts=telemetry()["alerts"])
        self.assertEqual(self.kinds(), ["alert_cleared", "alert"])
        self.assertEqual(len(self.notifier.events), 2)

    def test_alerts_survive_a_gap_in_readings(self):
        alerts = dict(telemetry()["alerts"], motors_stuck=True)
        self.poll(alerts=alerts)
        self.dish.next = DishError("gone", "unreachable")
        self.poll()
        self.poll(alerts=alerts)
        self.assertEqual(self.kinds(), ["alert"])

    def test_restart_firmware_and_service_changes_are_logged(self):
        self.poll(uptime=90000, software="fw-1")
        self.poll(uptime=40, software="fw-2", disablement="ACCOUNT_DISABLED", state="DISABLED")
        self.assertEqual(sorted(self.kinds()), ["alert", "firmware", "restart"])
        messages = " ".join(event["message"] for event in self.monitor.log_entries()["events"])
        self.assertIn("fw-1 to fw-2", messages)
        self.assertIn("Service state · Account disabled", messages)

    def test_zero_threshold_reports_every_loss(self):
        monitor = Monitor(self.dish, "test-dish", outage_alert_seconds=0, clock=self.clock)
        self.dish.next = telemetry(state="OBSTRUCTED")
        monitor.poll()
        self.assertEqual([event["kind"] for event in monitor.log_entries()["events"]], ["offline"])


class StateTest(MonitorCase):
    def test_snapshot_before_the_first_reading(self):
        status = self.monitor.status()
        self.assertFalse(status["dish"]["available"])
        self.assertIsNone(status["checked_at"])

    def test_history_and_map_are_not_left_in_the_status(self):
        status = self.poll(history=history(10, [1e6] * 10), obstruction_map={"rows": 1, "cols": 1, "cells": [100]})
        self.assertNotIn("history", status["dish"])
        self.assertNotIn("obstruction_map", status["dish"])

    def test_obstruction_map_is_read_rarely_and_after_a_reset(self):
        sky = {"rows": 2, "cols": 2, "cells": [-1, 0, 50, 100]}
        self.poll(obstruction_map=sky)
        self.assertTrue(self.dish.calls[-1][1])
        stored = self.monitor.obstruction_map()
        self.assertEqual((stored["cells"], stored["sequence"]), (sky["cells"], 1))
        self.poll(obstruction_map=sky)
        self.assertFalse(self.dish.calls[-1][1])
        self.assertEqual(self.monitor.control("clear-obstruction-map", "tester")[0], "200 OK")
        self.poll(obstruction_map=dict(sky, cells=[-1, -1, -1, -1]))
        self.assertTrue(self.dish.calls[-1][1])
        self.assertEqual(self.monitor.obstruction_map()["sequence"], 2)
        self.poll(advance=400, obstruction_map={"error": "unsupported"})
        self.assertTrue(self.dish.calls[-1][1])
        self.assertEqual(self.monitor.obstruction_map()["sequence"], 2)   # the last good map is kept

    def test_missing_map_reports_why(self):
        self.poll(obstruction_map={"error": "This dish firmware does not support the request."})
        self.assertIn("does not support", self.monitor.obstruction_map()["error"])

    def test_commands_report_dish_errors(self):
        self.dish.command_error = DishError("The dish refused the request.", "denied")
        status, body = self.monitor.control("stow", "tester")
        self.assertEqual((status, body["error"]), ("502 Bad Gateway", "The dish refused the request."))
        self.assertEqual(self.kinds(), [])

    def test_durations_read_naturally(self):
        self.assertEqual([span(4.4), span(75), span(3725)], ["4 s", "1 min 15 s", "1 h 2 min"])


class HealthAndMetricsTest(unittest.TestCase):
    def test_checks_cover_alerts_and_derived_conditions(self):
        rows = {row["key"]: row for row in health.checks(telemetry())}
        self.assertEqual(len([key for key in rows if key in dict.fromkeys(telemetry()["alerts"])]), 18)
        self.assertFalse(any(row["active"] for row in rows.values()))
        self.assertEqual(rows["roaming"]["label"], "Not roaming")
        raised = {row["key"]: row for row in health.checks(telemetry(
            alerts=dict(telemetry()["alerts"], roaming=True, moving_too_fast_for_policy=True),
            software_update="REBOOT_REQUIRED", update={"reboot_ready": True},
            restrictions={"downlink": "OVERAGE_LIMIT", "uplink": "NO_LIMIT"},
            disablement="ROAM_RESTRICTED", snr_persistently_low=True,
            obstruction={"fraction": 0.02, "currently": False},
        ))}
        self.assertEqual(raised["roaming"]["label"], "Roaming")
        self.assertEqual(raised["moving_too_fast_for_policy"]["label"], "Moving too fast for the service plan")
        self.assertEqual(raised["restricted_downlink"]["label"], "Download speed limited · Overage limit")
        self.assertFalse(raised["restricted_uplink"]["active"])
        self.assertEqual(raised["service"]["label"], "Service state · Roam restricted")
        self.assertEqual(raised["service"]["level"], "critical")
        for key in ("update", "update_reboot", "snr_persistently_low", "obstructed"):
            self.assertTrue(raised[key]["active"], key)
        self.assertEqual(raised["obstructed"]["label"], "Sky partly obstructed · 2.0 %")
        blocked = {row["key"]: row for row in health.checks(telemetry(obstruction={"fraction": 0.0, "currently": True}))}
        self.assertEqual(blocked["obstructed"]["label"], "Obstructed right now")

    def test_unreported_values_produce_no_rows(self):
        self.assertEqual(health.checks({"available": False, "error": "x"}), [])
        self.assertEqual(health.checks({"available": True}), [])
        self.assertEqual(health.checks({"available": True, "disablement": "UNKNOWN_STATE"}), [])

    def test_metrics_page(self):
        monitor = Monitor(FakeDish(), "test-dish", clock=Clock())
        offline = metrics.render(monitor.status(), monitor.counters())
        self.assertIn("starlink_dish_reachable 0\n", offline)
        self.assertNotIn("starlink_dish_uptime_seconds", offline)
        monitor.poll()
        page = metrics.render(monitor.status(), monitor.counters())
        for line in ("starlink_dish_reachable 1", "starlink_dish_connected 1", "starlink_dish_uptime_seconds 5000",
                     "starlink_dish_downlink_bits_per_second 50000000.0", "starlink_dish_pop_ping_latency_seconds 0.03",
                     'starlink_dish_info{hardware="rev-test",software="fw-1"} 1',
                     'starlink_dish_state{state="CONNECTED"} 1',
                     'starlink_dish_alert{alert="thermal_throttle"} 0', "starlink_dish_outages_total 0",
                     "starlink_dish_last_poll_timestamp_seconds 1800000000"):
            self.assertIn(line + "\n", page)
        self.assertNotIn("TEST-DISH", page)
        for line in page.splitlines():
            self.assertRegex(line, r'^(# (HELP|TYPE) \w+ .+|\w+(\{[^}]*\})? -?[0-9.e+-]+)$')


if __name__ == "__main__":
    unittest.main()
