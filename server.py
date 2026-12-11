import base64
import binascii
import hmac
import json
import math
import os
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

STATIC = Path(__file__).with_name("static")
ASSETS = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
}

DEMO = os.getenv("DEMO_MODE", "").strip().lower() in {"true", "1"}
TARGET = os.getenv("DISH_ADDRESS", "192.168.100.1:9200")
USERNAME = os.getenv("DASHBOARD_USERNAME", "admin")
PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")
LOOPBACK = {"127.0.0.1", "::1", "[::1]", "localhost"}

if os.getenv("WEB_BIND", "127.0.0.1") not in LOOPBACK and not PASSWORD:
    raise ValueError("Set DASHBOARD_PASSWORD when publishing the dashboard on the network.")

DISH_URL = TARGET if "://" in TARGET else "http://" + TARGET
if not DEMO:
    parsed = urlsplit(DISH_URL)
    if (parsed.scheme != "http" or not parsed.hostname or not parsed.port or
            parsed.username is not None or parsed.path not in ("", "/") or
            parsed.query or parsed.fragment):
        raise ValueError("Set DISH_ADDRESS to the dish host and gRPC port, for example 192.168.100.1:9200.")

CONTROL_ENABLED = bool(PASSWORD) or DEMO
AUTH_CREDENTIALS = f"{USERNAME}:{PASSWORD}".encode("utf-8")
CACHE_SECONDS = 8
REBOOT_COOLDOWN = 30


class DishError(Exception):
    pass


def call_dish(command):
    try:
        process = subprocess.run(
            ["starlink-dish", command, "-d", DISH_URL],
            capture_output=True, check=True, timeout=10,
        )
        result = json.loads(process.stdout)
    except FileNotFoundError as error:
        raise DishError("The Starlink gRPC client is missing from this installation.") from error
    except subprocess.TimeoutExpired as error:
        raise DishError("The dish connection timed out.") from error
    except (subprocess.CalledProcessError, ValueError) as error:
        raise DishError("The Starlink gRPC client returned an invalid response.") from error
    if not isinstance(result, dict):
        raise DishError("The Starlink gRPC client returned an invalid response.")
    if result.get("error"):
        if result["error"] == "transport error":
            raise DishError("The dashboard could not reach the dish on its gRPC port.")
        raise DishError(str(result["error"]))
    return result


def demo_status():
    phase = time.monotonic() / 31
    return {
        "available": True, "state": "CONNECTED", "uptime": 502423,
        "hardware": "rev4_panda_prod2", "software": "2026.11.17.example",
        "dish_id": "DEMO-TERMINAL", "latency_ms": 24.7 + math.sin(phase) * 5,
        "drop_rate": 0.0007, "fraction_obstructed": 0.0012,
        "currently_obstructed": False, "snr_above_noise": True,
        "downlink_bps": 81e6 + math.sin(phase * 2) * 36e6 + math.cos(phase * 5) * 9e6,
        "uplink_bps": 11e6 + math.cos(phase * 3) * 8e6, "eth_speed_mbps": 1000,
        "gps_sats": 13, "gps_valid": True, "elevation_deg": 68.2,
        "alignment": {
            "attitude": "FILTER_CONVERGED", "tilt": 13.4, "elevation": 68.2,
            "target_elevation": 68.6, "azimuth": 14.3, "target_azimuth": 14.9,
        },
        "alerts": dict.fromkeys((
            "heating", "throttle", "shutdown", "psu_throttle", "motors", "mast",
            "slow_ethernet", "roaming",
        ), False),
        "disablement": "OKAY", "software_update": "IDLE", "snow_melt": "AUTO",
    }


class Dashboard:
    def __init__(self):
        self.lock = threading.Lock()
        self.snapshot = None
        self.expires = 0
        self.rebooted_at = None

    def status(self, fresh=False):
        with self.lock:
            ttl = self.expires - time.monotonic()
            if ttl > 0 and (not fresh or ttl > CACHE_SECONDS - 1):
                return self.snapshot
            try:
                dish = demo_status() if DEMO else call_dish("dish")
                if not dish.get("available"):
                    raise DishError("The dish API returned no telemetry.")
            except DishError as error:
                dish = {"available": False, "error": str(error)}
            self.snapshot = {
                "dish": dish,
                "checked_at": datetime.now(timezone.utc).isoformat(),
                "target": "Sample data" if DEMO else TARGET,
                "demo": DEMO,
                "can_reboot": CONTROL_ENABLED,
            }
            self.expires = time.monotonic() + CACHE_SECONDS
            return self.snapshot

    def reboot(self):
        with self.lock:
            if self.rebooted_at is not None and time.monotonic() - self.rebooted_at < REBOOT_COOLDOWN:
                return "429 Too Many Requests", {"error": "A reboot was already requested. Wait for the dish to reconnect."}
            try:
                result = {"success": True} if DEMO else call_dish("reboot")
                if not result.get("success"):
                    raise DishError("The dish did not acknowledge the reboot.")
            except DishError as error:
                return "502 Bad Gateway", {"error": str(error)}
            self.rebooted_at = time.monotonic()
            self.expires = 0
            return "200 OK", {"success": True, "demo": DEMO}


dashboard = Dashboard()


def authenticated(environ):
    scheme, _, credentials = environ.get("HTTP_AUTHORIZATION", "").partition(" ")
    if scheme.lower() != "basic":
        return False
    try:
        return hmac.compare_digest(base64.b64decode(credentials, validate=True), AUTH_CREDENTIALS)
    except (binascii.Error, ValueError):
        return False


def respond(start_response, status, body, content_type="application/json", headers=()):
    if isinstance(body, dict):
        body = json.dumps(body, separators=(",", ":"), allow_nan=False).encode("utf-8")
    start_response(status, [
        ("Content-Type", content_type + "; charset=utf-8"),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
        ("Content-Security-Policy", "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"),
        ("Referrer-Policy", "no-referrer"),
        ("X-Content-Type-Options", "nosniff"),
        *headers,
    ])
    return [body]


def application(environ, start_response):
    path = environ["PATH_INFO"]
    method = environ["REQUEST_METHOD"]
    if path == "/healthz" and method == "GET":
        return respond(start_response, "200 OK", {"ok": True})

    if PASSWORD:
        if not authenticated(environ):
            return respond(start_response, "401 Unauthorized", {"error": "Sign in to Starlink Monitor."},
                           headers=(("WWW-Authenticate", 'Basic realm="Starlink Monitor", charset="UTF-8"'),))
    else:
        try:
            hostname = urlsplit("//" + environ.get("HTTP_HOST", "")).hostname
        except ValueError:
            hostname = None
        if hostname not in LOOPBACK:
            return respond(start_response, "403 Forbidden", {"error": "Configure a dashboard password for network access."})

    if method == "GET":
        if path in ASSETS:
            filename, content_type = ASSETS[path]
            return respond(start_response, "200 OK", (STATIC / filename).read_bytes(), content_type)
        if path == "/api/status":
            return respond(start_response, "200 OK", dashboard.status(environ.get("QUERY_STRING") == "refresh=1"))

    if path == "/api/dish/reboot":
        if method != "POST":
            return respond(start_response, "405 Method Not Allowed", {"error": "Only POST is allowed."},
                           headers=(("Allow", "POST"),))
        if not CONTROL_ENABLED:
            return respond(start_response, "403 Forbidden", {"error": "Set DASHBOARD_PASSWORD to enable reboot."})
        if (environ.get("HTTP_X_STARLINK_ACTION") != "reboot" or
                environ.get("HTTP_SEC_FETCH_SITE") in {"cross-site", "same-site"}):
            return respond(start_response, "403 Forbidden", {"error": "Reboot requires a same-origin dashboard request."})
        status, body = dashboard.reboot()
        return respond(start_response, status, body)

    return respond(start_response, "404 Not Found", {"error": "Page not found."})
