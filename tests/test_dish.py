import json
import subprocess
import unittest
import urllib.error

from starlink_monitor.dish import DemoDish, Dish, DishError
from starlink_monitor.notify import Notifier

from .fakes import Clock


class Runner:
    """Stands in for subprocess.run and answers with a canned client output."""

    def __init__(self, output=None, error=None):
        self.output = output
        self.error = error
        self.commands = []

    def __call__(self, command, **options):
        self.commands.append(command)
        if self.error:
            raise self.error
        stdout = self.output if isinstance(self.output, bytes) else json.dumps(self.output).encode()
        return subprocess.CompletedProcess(command, 0, stdout, b"")


class DishClientTest(unittest.TestCase):
    def test_sample_builds_the_command_line(self):
        run = Runner({"available": True, "state": "CONNECTED"})
        dish = Dish("http://192.168.100.1:9200", run)
        self.assertEqual(dish.sample()["state"], "CONNECTED")
        dish.sample(since=1234, obstruction_map=True)
        self.assertEqual(run.commands, [
            ["starlink-dish", "dish", "-d", "http://192.168.100.1:9200", "--history"],
            ["starlink-dish", "dish", "-d", "http://192.168.100.1:9200", "--history", "--since", "1234", "--obstruction-map"],
        ])

    def test_commands_and_modes(self):
        run = Runner({"success": True})
        dish = Dish("http://dish:9200", run)
        dish.control("reboot")
        dish.control("snow-melt", "ALWAYS_OFF")
        self.assertEqual([command[1:2] + command[4:] for command in run.commands],
                         [["reboot"], ["snow-melt", "--mode", "always-off"]])
        for action, mode in (("format-disk", None), ("snow-melt", None), ("snow-melt", "--help")):
            with self.assertRaises(DishError) as raised:
                dish.control(action, mode)
            self.assertEqual(raised.exception.kind, "invalid")
        self.assertEqual(len(run.commands), 2)

    def test_errors_are_translated(self):
        cases = (
            (Runner({"error": "Could not connect", "kind": "unreachable"}), "unreachable", "could not reach the dish"),
            (Runner({"error": "The dish refused the request.", "kind": "denied"}), "denied", "refused"),
            (Runner({"success": False}), "invalid", "did not acknowledge"),
            (Runner(b"not json"), "internal", "invalid response"),
            (Runner([1, 2]), "internal", "invalid response"),
            (Runner(error=FileNotFoundError()), "internal", "missing"),
            (Runner(error=subprocess.TimeoutExpired("starlink-dish", 12)), "timeout", "timed out"),
            (Runner(error=subprocess.CalledProcessError(2, "starlink-dish")), "internal", "invalid response"),
        )
        for run, kind, text in cases:
            with self.subTest(kind=kind, text=text), self.assertRaises(DishError) as raised:
                Dish("http://dish:9200", run).control("reboot")
            self.assertEqual(raised.exception.kind, kind)
            self.assertIn(text, str(raised.exception))
        with self.assertRaisesRegex(DishError, "no telemetry"):
            Dish("http://dish:9200", Runner({"available": False})).sample()


class DemoDishTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.dish = DemoDish(self.clock)

    def test_first_sample_backfills_a_day_and_later_ones_only_add_new_seconds(self):
        first = self.dish.sample()
        block = first["history"]
        self.assertEqual(block["count"], 86400)
        self.assertEqual({len(block[name]) for name in ("down", "up", "latency", "drop", "power")}, {86400})
        self.assertGreater(len(block["outages"]), 40)
        self.clock.advance(10)
        later = self.dish.sample(since=block["current"])["history"]
        self.assertEqual((later["count"], later["current"]), (10, block["current"] + 10))

    def test_scripted_outages_show_in_status_and_history(self):
        start, duration, cause = next(
            outage for outage in (self.dish._outage(self.clock.now + offset) for offset in range(0, 4000)) if outage
        )
        self.clock.now = start + 1
        sample = self.dish.sample()
        self.assertEqual((sample["state"], sample["outage"]["cause"], sample["latency_ms"]), (cause, cause, None))
        self.assertEqual(sample["history"]["drop"][-1], 1.0)
        self.clock.now = start + duration + 1
        self.assertEqual(self.dish.sample()["state"], "CONNECTED")

    def test_commands_change_the_simulation(self):
        self.dish.control("snow-melt", "ALWAYS_ON")
        sample = self.dish.sample()
        self.assertEqual((sample["snow_melt"], sample["alerts"]["is_heating"]), ("ALWAYS_ON", True))
        self.dish.control("stow")
        self.assertEqual(self.dish.sample()["state"], "STOWED")
        self.dish.control("unstow")
        self.dish.control("clear-obstruction-map")
        self.assertEqual(set(self.dish.sample(obstruction_map=True)["obstruction_map"]["cells"]), {-1})
        self.clock.advance(120)
        cells = self.dish.sample(obstruction_map=True)["obstruction_map"]["cells"]
        self.assertEqual(len(cells), 123 * 123)
        self.assertTrue({-1, 0, 100} <= set(cells))
        with self.assertRaises(DishError):
            self.dish.control("snow-melt", "TROPICAL")

    def test_reboot_goes_silent_then_boots_then_reconnects(self):
        counter = self.dish.sample()["history"]["current"]
        self.dish.control("reboot")
        with self.assertRaises(DishError) as raised:
            self.dish.sample(since=counter)
        self.assertEqual(raised.exception.kind, "unreachable")
        self.clock.advance(DemoDish.SILENT_SECONDS + 5)
        booting = self.dish.sample(since=counter)
        self.assertEqual((booting["state"], booting["uptime"]), ("BOOTING", 25))
        self.assertEqual(booting["history"]["count"], 25)       # the counter restarted with the dish
        self.clock.advance(DemoDish.BOOT_SECONDS)
        self.assertEqual(self.dish.sample(since=25)["state"] in ("CONNECTED", "OBSTRUCTED", "NO_SATS", "NO_DOWNLINK"), True)


class NotifierTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.sent = []
        self.failures = []

        def post(body, content_type):
            if self.failures:
                raise self.failures.pop(0)
            self.sent.append((body, content_type))

        self.post = post

    def notifier(self, style="json"):
        notifier = Notifier("https://hooks.example.test/secret-token", style, clock=self.clock, post=self.post)
        notifier.thread = object()      # deliver by hand instead of from the worker thread
        return notifier

    EVENT = {"id": 3, "time": "2027-01-15T08:00:00+00:00", "kind": "offline", "level": "warning",
             "message": "The dish is not connected: no sats (for 1 min 0 s)."}

    def test_json_and_text_payloads(self):
        notifier = self.notifier()
        notifier.notify(self.EVENT)
        self.assertTrue(notifier.deliver())
        body, content_type = self.sent[0]
        self.assertEqual(content_type, "application/json")
        self.assertEqual(json.loads(body), {
            "source": "starlink-monitor", "event": "offline", "level": "warning",
            "message": self.EVENT["message"], "text": "Starlink: " + self.EVENT["message"],
            "time": "2027-01-15T08:00:00+00:00",
        })
        plain = self.notifier("text")
        plain.notify(self.EVENT)
        plain.deliver()
        self.assertEqual(self.sent[1], (("Starlink: " + self.EVENT["message"]).encode(), "text/plain; charset=utf-8"))

    def test_network_failures_are_retried_in_order_and_marked_as_delayed(self):
        notifier = self.notifier("text")
        self.failures = [OSError("network is unreachable")]
        notifier.notify(self.EVENT)
        notifier.notify(dict(self.EVENT, kind="online", message="Back online after 5 min 0 s."))
        self.assertFalse(notifier.deliver())
        self.assertEqual(self.sent, [])
        self.clock.advance(300)
        self.assertTrue(notifier.deliver())
        self.assertEqual(len(self.sent), 2)
        self.assertIn(b"(delayed; happened at 08:00 UTC)", self.sent[0][0])
        self.assertIn(b"Back online", self.sent[1][0])

    def test_rejections_and_stale_events_are_dropped(self):
        notifier = self.notifier()
        self.failures = [urllib.error.HTTPError("https://hooks.example.test", 404, "Not Found", None, None)]
        notifier.notify(self.EVENT)
        self.assertTrue(notifier.deliver())
        self.assertEqual((self.sent, len(notifier.pending)), ([], 0))
        self.failures = [urllib.error.HTTPError("https://hooks.example.test", 503, "Busy", None, None)]
        notifier.notify(self.EVENT)
        self.assertFalse(notifier.deliver())
        self.clock.advance(Notifier.MAX_AGE_SECONDS + 1)
        self.assertTrue(notifier.deliver())
        self.assertEqual(self.sent, [])

    def test_the_webhook_address_is_never_logged(self):
        notifier = self.notifier()
        self.failures = [OSError("down")]
        notifier.notify(self.EVENT)
        with self.assertLogs("starlink.notify", "WARNING") as logs:
            notifier.deliver()
        self.assertIn("hooks.example.test", logs.output[0])
        self.assertNotIn("secret-token", logs.output[0])

    def test_nothing_is_queued_without_an_address(self):
        notifier = Notifier("")
        notifier.notify(self.EVENT)
        self.assertEqual((len(notifier.pending), notifier.thread), (0, None))


if __name__ == "__main__":
    unittest.main()
