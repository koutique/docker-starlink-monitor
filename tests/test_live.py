import io
import threading
import time
import unittest

from starlink_monitor import live as live_module
from starlink_monitor.dish import DemoDish, Dish, DishError
from starlink_monitor.live import LiveAlignment, LiveStream
from starlink_monitor.monitor import Monitor
from starlink_monitor.settings import Settings
from starlink_monitor.web import Application

from .fakes import Clock, FakeDish
from .test_web import ADMIN, basic


def reading(tilt=1.0):
    return {"alignment": {"elevation": 60.0 + tilt, "target_elevation": 60.0, "azimuth": 10.0, "target_azimuth": 10.0},
            "state": "CONNECTED", "obstructed": False}


class Process:
    """Stands in for the Popen of `starlink-dish watch`."""

    def __init__(self, lines):
        self.stdout = io.StringIO("".join(line + "\n" for line in lines))
        self.killed = False
        self.waited = False

    def kill(self):
        self.killed = True

    def wait(self):
        self.waited = True


class WatchingDish:
    """A dish whose watch() yields the given readings, then repeats the last one until closed."""

    def __init__(self, *readings, fail=None):
        self.readings = list(readings) or [reading()]
        self.fail = fail
        self.opened = 0
        self.closed = 0

    def watch(self):
        if self.fail:
            raise self.fail
        self.opened += 1
        try:
            for item in self.readings:
                yield item
            while True:
                time.sleep(0.002)
                yield self.readings[-1]
        finally:
            self.closed += 1


def eventually(condition, seconds=3.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.005)
    return False


class DishWatchTest(unittest.TestCase):
    def test_streams_readings_and_ends_the_client_when_closed(self):
        process = Process(['{"alignment": {"tilt": 1}}', "not json", "[1, 2]", '{"error": "x", "kind": "timeout"}'])
        commands = []

        def popen(command, **options):
            commands.append(command)
            self.assertTrue(options["text"])
            return process

        stream = Dish("http://192.168.100.1:9200", popen=popen).watch(interval_ms=50)
        self.assertEqual(list(stream), [{"alignment": {"tilt": 1}}, {"error": "x", "kind": "timeout"}])
        self.assertEqual(commands, [["starlink-dish", "watch", "-d", "http://192.168.100.1:9200", "--interval-ms", "50"]])
        self.assertTrue(process.killed and process.waited)

    def test_closing_early_also_ends_the_client(self):
        process = Process(['{"a": 1}', '{"a": 2}'])
        stream = Dish("http://dish:9200", popen=lambda command, **options: process).watch()
        self.assertEqual(next(stream), {"a": 1})
        stream.close()
        self.assertTrue(process.killed)

    def test_missing_client(self):
        def popen(command, **options):
            raise FileNotFoundError(command[0])

        with self.assertRaises(DishError):
            next(Dish("http://dish:9200", popen=popen).watch())


class DemoWatchTest(unittest.TestCase):
    def test_readings_move_and_settle_towards_the_target(self):
        clock = Clock(1_800_000_000.0 - 1_800_000_000.0 % 120)
        dish = DemoDish(clock=clock, sleep=clock.advance)
        stream = dish.watch(interval_ms=100)
        error = lambda a: abs(a["elevation"] - a["target_elevation"]) + abs(a["azimuth"] - a["target_azimuth"])
        errors = [error(next(stream)["alignment"]) for _ in range(1150)]   # 115 s of one two-minute cycle
        self.assertGreater(max(errors[:100]), 3, "large swings at the start")
        self.assertLess(max(errors[1000:]), 1.5, "close to the target at the end")

    def test_rebooting_dish_cannot_be_read(self):
        clock = Clock()
        dish = DemoDish(clock=clock, sleep=clock.advance)
        dish.control("reboot")
        self.assertEqual(next(dish.watch())["kind"], "unreachable")


class LiveAlignmentTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock(100.0)

    def live(self, dish):
        return LiveAlignment(dish, clock=self.clock, sleep=lambda seconds: time.sleep(0.01))

    def test_reader_runs_only_while_someone_watches(self):
        dish = WatchingDish(reading(2.0), reading(3.0))
        live = self.live(dish)
        self.assertEqual(dish.opened, 0)
        self.assertTrue(live.subscribe())
        first = live.wait(0, 3)
        self.assertIn(first["alignment"]["elevation"], (62.0, 63.0))
        newer = live.wait(first["sequence"], 3)   # always the newest reading, never a backlog
        self.assertGreater(newer["sequence"], first["sequence"])
        self.assertEqual(newer["alignment"]["elevation"], 63.0)

        live.unsubscribe()
        time.sleep(0.05)
        self.assertIsNotNone(live.thread, "a reload within the linger time keeps the reader")
        self.clock.advance(live_module.LINGER_SECONDS + 1)
        self.assertTrue(eventually(lambda: live.thread is None))
        self.assertEqual((dish.opened, dish.closed), (1, 1))
        self.assertIsNone(live.reading)

        self.assertTrue(live.subscribe())   # a later viewer starts a fresh reader
        self.assertIsNotNone(live.wait(0, 3))
        self.assertEqual(dish.opened, 2)
        live.unsubscribe()
        self.clock.advance(live_module.LINGER_SECONDS + 1)
        self.assertTrue(eventually(lambda: live.thread is None))

    def test_viewers_are_limited(self):
        live = self.live(WatchingDish())
        for _ in range(live_module.MAX_VIEWERS):
            self.assertTrue(live.subscribe())
        self.assertFalse(live.subscribe())
        live.unsubscribe()
        self.assertTrue(live.subscribe())
        for _ in range(live_module.MAX_VIEWERS):
            live.unsubscribe()
        self.clock.advance(live_module.LINGER_SECONDS + 1)
        self.assertTrue(eventually(lambda: live.thread is None))

    def test_errors_are_passed_on_in_plain_words(self):
        dish = WatchingDish(reading(), {"error": "transport error", "kind": "unreachable"})
        live = self.live(dish)
        live.subscribe()
        self.assertTrue(eventually(lambda: (live.wait(0, 1) or {}).get("error") == live_module.FRIENDLY["unreachable"]))
        live.unsubscribe()
        self.clock.advance(live_module.LINGER_SECONDS + 1)
        self.assertTrue(eventually(lambda: live.thread is None))

    def test_a_client_that_cannot_start_is_reported_and_retried(self):
        dish = WatchingDish(fail=DishError("The Starlink gRPC client is missing from this installation.", "internal"))
        live = self.live(dish)
        live.subscribe()
        first = live.wait(0, 3)
        self.assertIn("missing", first["error"])
        self.assertIsNotNone(live.wait(first["sequence"], 3), "the reader tries again")
        live.unsubscribe()
        self.clock.advance(live_module.LINGER_SECONDS + 1)
        self.assertTrue(eventually(lambda: live.thread is None))

    def test_wait_times_out_without_readings(self):
        live = self.live(WatchingDish())
        self.assertIsNone(live.wait(0, 0.05))


class LiveEndpointTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock(100.0)
        self.live = LiveAlignment(WatchingDish(reading(2.5)), clock=self.clock, sleep=lambda seconds: time.sleep(0.01))
        monitor = Monitor(FakeDish(), "test-dish", clock=Clock())
        self.app = Application(Settings(admin_password=ADMIN), monitor, clock=Clock(), live=self.live)

    def tearDown(self):
        self.clock.advance(live_module.LINGER_SECONDS + 1)
        self.assertTrue(eventually(lambda: self.live.thread is None))

    def open(self, method="GET", auth=basic("admin", ADMIN)):
        environ = {"REQUEST_METHOD": method, "PATH_INFO": "/api/alignment/live", "QUERY_STRING": "",
                   "HTTP_HOST": "starlink.example", "REMOTE_ADDR": "192.168.1.50"}
        if auth:
            environ["HTTP_AUTHORIZATION"] = auth
        sent = {}

        def start_response(status, headers):
            sent.update(status=int(status.split()[0]), headers=dict(headers))

        body = self.app(environ, start_response)
        return sent, body

    def test_stream_sends_readings_until_closed(self):
        sent, body = self.open()
        self.assertEqual(sent["status"], 200)
        self.assertTrue(sent["headers"]["Content-Type"].startswith("text/event-stream"))
        self.assertNotIn("Content-Length", sent["headers"])
        chunks = iter(body)
        self.assertEqual(next(chunks), b"retry: 2000\n\n")
        event = next(chunks)
        self.assertTrue(event.startswith(b"data: {") and event.endswith(b"\n\n"))
        self.assertIn(b'"elevation":62.5', event)
        self.assertEqual(self.live.viewers, 1)
        body.close()
        body.close()
        self.assertEqual(self.live.viewers, 0)

    def test_sign_in_is_required(self):
        sent, body = self.open(auth=None)
        self.assertEqual(sent["status"], 401)
        self.assertEqual(self.live.viewers, 0)

    def test_head_releases_the_viewer_at_once(self):
        sent, body = self.open(method="HEAD")
        self.assertEqual((sent["status"], body), (200, [b""]))
        self.assertEqual(self.live.viewers, 0)

    def test_too_many_viewers_are_turned_away(self):
        streams = [self.open()[1] for _ in range(live_module.MAX_VIEWERS)]
        sent, body = self.open()
        self.assertEqual(sent["status"], 503)
        self.assertEqual(sent["headers"]["Retry-After"], "5")
        for stream in streams:
            stream.close()
        self.assertEqual(self.live.viewers, 0)

    def test_without_a_live_reader_the_endpoint_does_not_exist(self):
        app = Application(Settings(admin_password=ADMIN), Monitor(FakeDish(), "test-dish", clock=Clock()), clock=Clock())
        environ = {"REQUEST_METHOD": "GET", "PATH_INFO": "/api/alignment/live", "QUERY_STRING": "",
                   "HTTP_HOST": "starlink.example", "REMOTE_ADDR": "192.168.1.50",
                   "HTTP_AUTHORIZATION": basic("admin", ADMIN)}
        sent = {}
        b"".join(app(environ, lambda status, headers: sent.update(status=status)))
        self.assertTrue(sent["status"].startswith("404"))


class KeepAliveTest(unittest.TestCase):
    def test_quiet_stream_sends_comments(self):
        class Silent:
            def wait(self, after, timeout):
                return None

            def unsubscribe(self):
                pass

        chunks = iter(LiveStream(Silent(), keepalive=0))
        next(chunks)
        self.assertTrue(next(chunks).startswith(b":"))


if __name__ == "__main__":
    unittest.main()
