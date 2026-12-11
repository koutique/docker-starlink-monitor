import base64
import io
import json
import unittest

from starlink_monitor.monitor import Monitor
from starlink_monitor.settings import Settings
from starlink_monitor.web import Application, LoginThrottle

from .fakes import Clock, FakeDish

ADMIN = "correct horse battery"
VIEWER = "look but do not touch"


def basic(username, password):
    return "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()


class WebCase(unittest.TestCase):
    settings = Settings()

    def setUp(self):
        self.clock = Clock(1000.0)
        self.dish = FakeDish()
        self.monitor = Monitor(self.dish, "test-dish", clock=Clock())
        self.monitor.poll()
        self.app = Application(self.settings, self.monitor, clock=self.clock)

    def request(self, path, method="GET", auth=None, host="localhost:8080", remote="192.168.1.50", body=None, **headers):
        path, _, query = path.partition("?")
        environ = {"REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": query,
                   "HTTP_HOST": host, "REMOTE_ADDR": remote}
        if auth:
            environ["HTTP_AUTHORIZATION"] = auth
        if body is not None:
            raw = json.dumps(body).encode()
            environ.update({"CONTENT_LENGTH": str(len(raw)), "wsgi.input": io.BytesIO(raw)})
        environ.update(headers)
        sent = {}

        def start_response(status, response_headers):
            sent.update(status=int(status.split()[0]), headers=dict(response_headers))

        raw = b"".join(self.app(environ, start_response))
        sent["raw"] = raw
        if sent["headers"]["Content-Type"].startswith("application/json") and raw:
            sent["json"] = json.loads(raw)
        return sent

    def command(self, action, auth=None, **extra):
        return self.request("/api/dish/" + action, "POST", auth=auth, HTTP_X_STARLINK_ACTION=action, **extra)


class WithoutPasswordTest(WebCase):
    def test_only_the_local_machine_is_served(self):
        self.assertEqual(self.request("/api/status")["status"], 200)
        self.assertEqual(self.request("/api/status", host="[::1]:8080")["status"], 200)
        for host in ("192.168.1.10:8080", "dashboard.example.test", "localhost.evil.test", ""):
            with self.subTest(host=host):
                self.assertEqual(self.request("/api/status", host=host)["status"], 403)

    def test_requests_relayed_by_a_proxy_are_refused(self):
        for header in ("HTTP_X_FORWARDED_FOR", "HTTP_X_FORWARDED_HOST", "HTTP_FORWARDED", "HTTP_VIA"):
            with self.subTest(header=header):
                self.assertEqual(self.request("/api/status", **{header: "203.0.113.9"})["status"], 403)

    def test_health_check_needs_no_host_or_password(self):
        self.assertEqual(self.request("/healthz", host="anything")["json"], {"ok": True})

    def test_page_is_read_only(self):
        status = self.request("/api/status")["json"]
        self.assertEqual(status["role"], "local")
        self.assertFalse(status["can_control"])
        self.assertIn("password", status["control_note"])
        self.assertEqual(self.command("reboot")["status"], 403)
        self.assertEqual(self.dish.commands, [])

    def test_static_files_and_headers(self):
        page = self.request("/")
        self.assertEqual(page["status"], 200)
        self.assertIn(b"<title>Starlink Monitor</title>", page["raw"])
        self.assertIn("default-src 'self'", page["headers"]["Content-Security-Policy"])
        self.assertEqual(page["headers"]["X-Content-Type-Options"], "nosniff")
        self.assertEqual(page["headers"]["Cache-Control"], "no-store")
        for path in ("/app.js", "/style.css", "/favicon.svg", "/favicon-alert.svg"):
            self.assertEqual(self.request(path)["status"], 200, path)
        head = self.request("/", method="HEAD")
        self.assertEqual((head["status"], head["raw"]), (200, b""))
        self.assertGreater(int(head["headers"]["Content-Length"]), 0)

    def test_unknown_paths_and_traversal_are_not_found(self):
        for path in ("/nope", "/static/app.js", "/../settings.py", "/api/dish/self-destruct", "/api"):
            self.assertEqual(self.request(path)["status"], 404, path)

    def test_api_endpoints(self):
        self.assertEqual(self.request("/api/history?range=6h")["json"]["step"], 60)
        self.assertEqual(self.request("/api/history")["json"]["range"], "1h")
        self.assertEqual(self.request("/api/history?range=1y")["status"], 400)
        self.assertIn("events", self.request("/api/events")["json"])
        self.assertIn("error", self.request("/api/obstruction-map")["json"])
        metrics = self.request("/metrics")
        self.assertTrue(metrics["headers"]["Content-Type"].startswith("text/plain"))
        self.assertIn(b"starlink_dish_connected 1\n", metrics["raw"])
        self.assertNotIn(b"TEST-DISH", metrics["raw"])


class DemoTest(WebCase):
    settings = Settings(demo=True)

    def test_demo_allows_simulated_commands_locally(self):
        self.assertTrue(self.request("/api/status")["json"]["can_control"])
        self.assertEqual(self.command("reboot")["status"], 200)
        self.assertEqual(self.command("reboot", host="192.168.1.10")["status"], 403)


class WithPasswordsTest(WebCase):
    settings = Settings(web_bind="0.0.0.0", admin_password=ADMIN, viewer_password=VIEWER)
    admin = basic("admin", ADMIN)
    viewer = basic("viewer", VIEWER)

    def test_sign_in_is_required_everywhere_but_the_health_check(self):
        for path in ("/", "/app.js", "/api/status", "/api/history", "/api/events", "/api/obstruction-map", "/metrics"):
            response = self.request(path, host="192.168.1.10:8080")
            self.assertEqual(response["status"], 401, path)
            self.assertIn("Basic", response["headers"]["WWW-Authenticate"])
        self.assertEqual(self.request("/healthz")["status"], 200)
        self.assertEqual(self.command("reboot")["status"], 401)

    def test_roles(self):
        admin = self.request("/api/status", auth=self.admin, host="192.168.1.10:8080")["json"]
        self.assertEqual((admin["role"], admin["can_control"]), ("admin", True))
        viewer = self.request("/api/status", auth=self.viewer)["json"]
        self.assertEqual((viewer["role"], viewer["can_control"]), ("viewer", False))
        self.assertIn("read-only", viewer["control_note"])

    def test_wrong_credentials_are_rejected(self):
        attempts = (basic("admin", "wrong"), basic("viewer", ADMIN), basic("admin", VIEWER),
                    basic("admin", ""), "Basic !!!not-base64!!!", "Bearer " + ADMIN, "Basic")
        for number, auth in enumerate(attempts):
            with self.subTest(auth=auth):   # one address each, so the lockout stays out of this test
                self.assertEqual(self.request("/api/status", auth=auth, remote=f"10.0.0.{number}")["status"], 401)

    def test_viewer_cannot_send_commands(self):
        for action in ("reboot", "stow", "unstow", "snow-melt", "clear-obstruction-map"):
            self.assertEqual(self.command(action, auth=self.viewer)["status"], 403, action)
        self.assertEqual(self.dish.commands, [])

    def test_admin_commands_reach_the_dish_and_are_logged(self):
        self.assertEqual(self.command("stow", auth=self.admin)["status"], 200)
        self.assertEqual(self.command("unstow", auth=self.admin)["status"], 200)
        self.assertEqual(self.command("clear-obstruction-map", auth=self.admin)["status"], 200)
        ok = self.command("snow-melt", auth=self.admin, body={"mode": "ALWAYS_ON"})
        self.assertEqual(ok["status"], 200)
        self.assertEqual(self.dish.commands, [("stow", None), ("unstow", None), ("clear-obstruction-map", None),
                                              ("snow-melt", "ALWAYS_ON")])
        newest = self.request("/api/events", auth=self.viewer)["json"]["events"][0]
        self.assertEqual(newest["kind"], "command")
        self.assertIn("admin from 192.168.1.50", newest["message"])

    def test_snow_melt_needs_a_valid_mode(self):
        for body in (None, {}, {"mode": "MELT_EVERYTHING"}, ["ALWAYS_ON"]):
            self.assertEqual(self.command("snow-melt", auth=self.admin, body=body)["status"], 400, body)
        self.assertEqual(self.dish.commands, [])

    def test_commands_must_come_from_the_dashboard_page(self):
        self.assertEqual(self.request("/api/dish/reboot", "POST", auth=self.admin)["status"], 403)
        self.assertEqual(self.request("/api/dish/reboot", "POST", auth=self.admin,
                                      HTTP_X_STARLINK_ACTION="stow")["status"], 403)
        for site in ("cross-site", "same-site"):
            self.assertEqual(self.command("reboot", auth=self.admin, HTTP_SEC_FETCH_SITE=site)["status"], 403)
        self.assertEqual(self.command("reboot", auth=self.admin, HTTP_ORIGIN="https://evil.example")["status"], 403)
        self.assertEqual(self.command("reboot", auth=self.admin, HTTP_ORIGIN="null")["status"], 403)
        self.assertEqual(self.request("/api/dish/reboot", auth=self.admin)["status"], 405)
        self.assertEqual(self.dish.commands, [])
        accepted = self.command("reboot", auth=self.admin, HTTP_ORIGIN="http://localhost:8080",
                                HTTP_SEC_FETCH_SITE="same-origin")
        self.assertEqual(accepted["status"], 200)
        self.assertEqual(self.dish.commands, [("reboot", None)])

    def test_reboot_has_a_cooldown(self):
        self.assertEqual(self.command("reboot", auth=self.admin)["json"]["cooldown"], 30)
        again = self.command("reboot", auth=self.admin)
        self.assertEqual(again["status"], 429)
        self.assertIn("Retry-After", again["headers"])
        self.assertEqual(self.dish.commands, [("reboot", None)])

    def test_repeated_failures_lock_the_address_out(self):
        wrong = basic("admin", "guess")
        for _ in range(4):
            self.assertEqual(self.request("/api/status", auth=wrong)["status"], 401)
        locked = self.request("/api/status", auth=wrong)
        self.assertEqual((locked["status"], locked["headers"]["Retry-After"]), (429, "30"))
        # While locked out even the right password is refused, so guessing teaches nothing.
        self.assertEqual(self.request("/api/status", auth=self.admin)["status"], 429)
        # Other addresses, and requests without credentials, are unaffected.
        self.assertEqual(self.request("/api/status", auth=self.admin, remote="192.168.1.51")["status"], 200)
        self.assertEqual(self.request("/api/status")["status"], 401)
        self.clock.advance(31)
        self.assertEqual(self.request("/api/status", auth=self.admin)["status"], 200)
        # A valid sign-in does not wipe the slate: the next failure doubles the lockout.
        self.assertEqual(self.request("/api/status", auth=wrong)["headers"]["Retry-After"], "60")

    def test_requests_without_credentials_never_count_as_failures(self):
        for _ in range(20):
            self.assertEqual(self.request("/api/status")["status"], 401)
        self.assertEqual(self.request("/api/status", auth=self.admin)["status"], 200)


class ControlsDisabledTest(WebCase):
    settings = Settings(admin_password=ADMIN, controls=False)

    def test_nobody_can_send_commands(self):
        auth = basic("admin", ADMIN)
        status = self.request("/api/status", auth=auth)["json"]
        self.assertFalse(status["can_control"])
        self.assertEqual(self.command("reboot", auth=auth)["status"], 403)
        self.assertEqual(self.dish.commands, [])


class ProxyTest(WebCase):
    settings = Settings(admin_password=ADMIN)

    def test_forwarded_address_is_ignored_from_untrusted_peers(self):
        environ = {"REMOTE_ADDR": "192.168.1.50", "HTTP_X_FORWARDED_FOR": "10.9.9.9"}
        self.assertEqual(self.app.client_address(environ), "192.168.1.50")

    def test_forwarded_address_is_used_from_trusted_proxies(self):
        import ipaddress
        settings = Settings(admin_password=ADMIN, trusted_proxies=(ipaddress.ip_network("172.20.0.0/16"), "proxy.test"))
        app = Application(settings, self.monitor, clock=self.clock)
        app.resolved["proxy.test"] = (self.clock() + 60, frozenset({ipaddress.ip_address("10.0.0.7")}))
        for peer in ("172.20.0.3", "10.0.0.7"):
            environ = {"REMOTE_ADDR": peer, "HTTP_X_FORWARDED_FOR": "spoofed, 203.0.113.9"}
            self.assertEqual(app.client_address(environ), "203.0.113.9")
        self.assertEqual(app.client_address({"REMOTE_ADDR": "172.21.0.3", "HTTP_X_FORWARDED_FOR": "203.0.113.9"}),
                         "172.21.0.3")
        self.assertEqual(app.client_address({"REMOTE_ADDR": "172.20.0.3", "HTTP_X_FORWARDED_FOR": "not-an-ip"}),
                         "172.20.0.3")
        # The proxy's own view of the host is accepted for the same-origin check.
        environ = {"REMOTE_ADDR": "172.20.0.3", "HTTP_HOST": "starlink:8080", "HTTP_ORIGIN": "https://dish.example.test",
                   "HTTP_X_FORWARDED_HOST": "dish.example.test"}
        self.assertTrue(app.same_origin(environ))
        self.assertFalse(app.same_origin(dict(environ, REMOTE_ADDR="192.168.1.50")))


class ThrottleTest(unittest.TestCase):
    def test_lockouts_double_up_to_a_ceiling_and_are_forgotten(self):
        clock = Clock(0.0)
        throttle = LoginThrottle(clock)
        self.assertEqual([throttle.failure("a") for _ in range(4)], [0, 0, 0, 0])
        locks = []
        for _ in range(8):
            locks.append(throttle.failure("a"))
            clock.advance(locks[-1] + 1)
        self.assertEqual(locks, [30, 60, 120, 240, 480, 900, 900, 900])
        self.assertEqual(throttle.blocked("a"), 0)
        clock.advance(LoginThrottle.FORGET_SECONDS + 1)
        self.assertEqual(throttle.failure("a"), 0)

    def test_table_size_is_bounded(self):
        clock = Clock(0.0)
        throttle = LoginThrottle(clock)
        for index in range(LoginThrottle.MAX_CLIENTS + 50):
            throttle.failure(f"client-{index}")
            clock.advance(0.001)
        self.assertLessEqual(len(throttle.clients), LoginThrottle.MAX_CLIENTS)


if __name__ == "__main__":
    unittest.main()
