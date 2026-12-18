"""The WSGI application: sign-in, static files, the JSON API and dish commands."""

import base64
import binascii
import hmac
import ipaddress
import json
import logging
import math
import socket
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import metrics
from .dish import ACTIONS, SNOW_MELT_MODES
from .history import RANGES
from .live import LiveStream
from .settings import LOOPBACK

log = logging.getLogger("starlink.web")

STATIC = Path(__file__).resolve().parent.parent / "static"
ASSETS = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
    "/favicon-alert.svg": ("favicon-alert.svg", "image/svg+xml"),
}
SECURITY_HEADERS = (
    ("Cache-Control", "no-store"),
    ("Content-Security-Policy", "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
    ("Referrer-Policy", "no-referrer"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
)
CHALLENGE = ("WWW-Authenticate", 'Basic realm="Starlink Monitor", charset="UTF-8"')
# Headers a reverse proxy adds. Without a password they mean the request came from elsewhere.
PROXY_HEADERS = ("HTTP_X_FORWARDED_FOR", "HTTP_X_FORWARDED_HOST", "HTTP_X_REAL_IP", "HTTP_FORWARDED", "HTTP_VIA")
MAX_BODY_BYTES = 1024


def reply(status, body, content_type="application/json", headers=()):
    if isinstance(body, (dict, list)):
        body = json.dumps(body, separators=(",", ":"), allow_nan=False)
    if isinstance(body, str):
        body = body.encode("utf-8")
    return status, [
        ("Content-Type", content_type + "; charset=utf-8"),
        ("Content-Length", str(len(body))),
        *SECURITY_HEADERS,
        *headers,
    ], body


class LoginThrottle:
    """Slows down password guessing.

    Each address may fail a few times for free. After that every further failure locks the
    address out for twice as long as the one before. A locked-out address is refused without
    its password being looked at, so guessing during a lockout tells an attacker nothing.
    Counts are not reset by a successful sign-in: someone holding the read-only password
    must not be able to use it to keep guessing the other one.
    """

    FREE_FAILURES = 4
    FIRST_LOCK_SECONDS = 30
    LONGEST_LOCK_SECONDS = 900
    FORGET_SECONDS = 3600
    MAX_CLIENTS = 4096

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()
        self.clients = {}  # address -> [failures, locked until, last failure]

    def blocked(self, client):
        """Seconds until `client` may try again, or 0."""
        with self.lock:
            entry = self.clients.get(client)
            return max(0, math.ceil(entry[1] - self.clock())) if entry else 0

    def failure(self, client):
        """Record a failed sign-in. Returns the lockout it caused in seconds, or 0."""
        now = self.clock()
        with self.lock:
            entry = self.clients.get(client)
            if entry is None or now - entry[2] > self.FORGET_SECONDS:
                if len(self.clients) >= self.MAX_CLIENTS:
                    self._make_room(now)
                entry = self.clients[client] = [0, 0.0, now]
            entry[0] += 1
            entry[2] = now
            extra = entry[0] - self.FREE_FAILURES
            if extra <= 0:
                return 0
            seconds = min(self.FIRST_LOCK_SECONDS * 2 ** (extra - 1), self.LONGEST_LOCK_SECONDS)
            entry[1] = now + seconds
            return seconds

    def _make_room(self, now):
        for client in [client for client, entry in self.clients.items() if now - entry[2] > self.FORGET_SECONDS]:
            del self.clients[client]
        while len(self.clients) >= self.MAX_CLIENTS:
            del self.clients[min(self.clients, key=lambda client: self.clients[client][2])]


class Application:
    def __init__(self, settings, monitor, clock=time.monotonic, live=None):
        self.settings = settings
        self.monitor = monitor
        self.live = live
        self.clock = clock
        self.throttle = LoginThrottle(clock)
        self.accounts = [
            (role, username, f"{username}:{password}".encode("utf-8"))
            for role, username, password in (
                ("admin", settings.admin_username, settings.admin_password),
                ("viewer", settings.viewer_username, settings.viewer_password),
            ) if password
        ]
        self.lock = threading.Lock()
        self.signed_in = {}   # (address, role) -> when the sign-in was last logged
        self.resolved = {}    # proxy host name -> (expiry, addresses)

    def __call__(self, environ, start_response):
        try:
            status, headers, body = self.respond(environ)
        except Exception:
            log.exception("Request failed")
            status, headers, body = reply("500 Internal Server Error", {"error": "The dashboard hit an unexpected error."})
        start_response(status, headers)
        if isinstance(body, bytes):
            return [b"" if environ.get("REQUEST_METHOD") == "HEAD" else body]
        if environ.get("REQUEST_METHOD") == "HEAD":   # a stream nobody will read
            body.close()
            return [b""]
        return body

    def respond(self, environ):
        method = environ.get("REQUEST_METHOD", "GET")
        path = environ.get("PATH_INFO", "")
        reading = method in ("GET", "HEAD")
        if path == "/healthz" and reading:
            return reply("200 OK", {"ok": True})

        client = self.client_address(environ)
        role, denied = self.sign_in(environ, client)
        if denied:
            return denied

        if reading:
            if path in ASSETS:
                filename, content_type = ASSETS[path]
                return reply("200 OK", (STATIC / filename).read_bytes(), content_type)
            query = parse_qs(environ.get("QUERY_STRING", ""))
            if path == "/api/status":
                snapshot = self.monitor.refresh() if query.get("refresh") == ["1"] else self.monitor.status()
                allowed, note = self.permission(role)
                return reply("200 OK", dict(snapshot, role=role, can_control=allowed, control_note=note))
            if path == "/api/history":
                name = (query.get("range") or ["1h"])[0]
                if name not in RANGES:
                    return reply("400 Bad Request", {"error": "Choose a range: " + ", ".join(RANGES) + "."})
                return reply("200 OK", self.monitor.series(name))
            if path == "/api/events":
                return reply("200 OK", self.monitor.log_entries())
            if path == "/api/obstruction-map":
                return reply("200 OK", self.monitor.obstruction_map())
            if path == "/api/alignment/live" and self.live is not None:
                return self.live_stream()
            if path == "/metrics":
                text = metrics.render(self.monitor.status(), self.monitor.counters())
                return reply("200 OK", text, "text/plain; version=0.0.4")

        if path.startswith("/api/dish/") and path[len("/api/dish/"):] in ACTIONS:
            return self.command(environ, method, path[len("/api/dish/"):], role, client)
        return reply("404 Not Found", {"error": "Page not found."})

    # -- who is asking ----------------------------------------------------------------------

    def client_address(self, environ):
        """The visitor's address: the peer, or what a trusted reverse proxy says it forwarded for."""
        peer = environ.get("REMOTE_ADDR") or "unknown"
        forwarded = environ.get("HTTP_X_FORWARDED_FOR")
        if forwarded and self.trusted_proxy(peer):
            try:
                return str(ipaddress.ip_address(forwarded.rsplit(",", 1)[-1].strip()))
            except ValueError:
                pass
        return peer

    def trusted_proxy(self, peer):
        if not self.settings.trusted_proxies:
            return False
        try:
            address = ipaddress.ip_address(peer)
        except ValueError:
            return False
        return any(
            address in (self.resolve(proxy) if isinstance(proxy, str) else proxy)
            for proxy in self.settings.trusted_proxies
        )

    def resolve(self, name):
        """Addresses of a proxy given by name, such as a Compose service. Cached for a minute."""
        now = self.clock()
        with self.lock:
            cached = self.resolved.get(name)
            if cached and cached[0] > now:
                return cached[1]
        try:
            found = socket.getaddrinfo(name, None, type=socket.SOCK_STREAM)
            addresses = frozenset(ipaddress.ip_address(item[4][0]) for item in found)
        except (OSError, ValueError):
            addresses = frozenset()
        with self.lock:
            self.resolved[name] = (now + 60, addresses)
        return addresses

    def sign_in(self, environ, client):
        """Returns (role, None) for an accepted visitor, or (None, response) to send instead."""
        if not self.accounts:
            # No password: only the machine itself may look. Checking the Host header keeps a
            # web page on another site from reaching the dashboard through DNS rebinding, and
            # a request relayed by a reverse proxy is by definition not from this machine.
            try:
                hostname = urlsplit("//" + environ.get("HTTP_HOST", "")).hostname
            except ValueError:
                hostname = None
            if hostname not in LOOPBACK or any(environ.get(header) for header in PROXY_HEADERS):
                return None, reply("403 Forbidden", {"error": "Configure a dashboard password for network access."})
            return ("admin" if self.settings.demo else "local"), None

        scheme, _, encoded = environ.get("HTTP_AUTHORIZATION", "").partition(" ")
        if scheme.lower() != "basic" or not encoded.strip():
            return None, reply("401 Unauthorized", {"error": "Sign in to Starlink Monitor."}, headers=(CHALLENGE,))
        wait = self.throttle.blocked(client)
        if wait:
            return None, self.locked_out(wait)
        try:
            supplied = base64.b64decode(encoded.strip(), validate=True)
        except (binascii.Error, ValueError):
            supplied = b""
        role = None
        for candidate, _, expected in self.accounts:  # compare against every account, always
            if hmac.compare_digest(supplied, expected):
                role = candidate
        if role:
            self.note_sign_in(role, client)
            return role, None

        username = supplied.split(b":", 1)[0][:48].decode("utf-8", "replace")
        seconds = self.throttle.failure(client)
        if seconds:
            log.warning("Failed sign-in as %r from %s; address locked out for %d s", username, client, seconds)
            return None, self.locked_out(seconds)
        log.warning("Failed sign-in as %r from %s", username, client)
        return None, reply("401 Unauthorized", {"error": "Sign in to Starlink Monitor."}, headers=(CHALLENGE,))

    def live_stream(self):
        if not self.live.subscribe():
            return reply("503 Service Unavailable",
                         {"error": "Too many pages are following the alignment live. Close one and try again."},
                         headers=(("Retry-After", "5"),))
        # No Content-Length: the body is a stream. X-Accel-Buffering asks proxies not to hold it back.
        return "200 OK", [
            ("Content-Type", "text/event-stream; charset=utf-8"),
            *SECURITY_HEADERS,
            ("X-Accel-Buffering", "no"),
        ], LiveStream(self.live)

    @staticmethod
    def locked_out(seconds):
        return reply("429 Too Many Requests",
                     {"error": f"Too many failed sign-in attempts. Try again in {seconds} seconds.", "retry_after": seconds},
                     headers=(("Retry-After", str(seconds)),))

    def note_sign_in(self, role, client):
        """Log a sign-in the first time an address uses an account, and again after twelve hours."""
        now = self.clock()
        with self.lock:
            last = self.signed_in.get((client, role))
            if last is not None and now - last < 12 * 3600:
                return
            if len(self.signed_in) >= 2048:
                self.signed_in.clear()
            self.signed_in[(client, role)] = now
        log.info("Sign-in as %s from %s", role, client)

    def permission(self, role):
        """Whether this visitor may send dish commands, and the note to show when not."""
        if not self.settings.controls:
            return False, "Dish controls are turned off for this dashboard."
        if role == "admin":
            return True, ""
        if role == "viewer":
            return False, "Signed in with the read-only account."
        return False, "Set a dashboard password to enable dish controls."

    # -- dish commands ----------------------------------------------------------------------

    def same_origin(self, environ):
        """Browsers name the page that sent a POST; it must be this dashboard."""
        origin = environ.get("HTTP_ORIGIN")
        if origin is None:
            return True  # not a browser
        hosts = {environ.get("HTTP_HOST", "").lower()}
        if environ.get("HTTP_X_FORWARDED_HOST") and self.trusted_proxy(environ.get("REMOTE_ADDR") or ""):
            hosts.add(environ["HTTP_X_FORWARDED_HOST"].rsplit(",", 1)[-1].strip().lower())
        try:
            return urlsplit(origin).netloc.lower() in hosts - {""}
        except ValueError:
            return False

    def command(self, environ, method, action, role, client):
        if method != "POST":
            return reply("405 Method Not Allowed", {"error": "Only POST is allowed."}, headers=(("Allow", "POST"),))
        allowed, note = self.permission(role)
        if not allowed:
            return reply("403 Forbidden", {"error": note})
        # A custom header cannot be set by another site without a CORS preflight, which this
        # server never approves. The fetch metadata and Origin checks back that up.
        if (environ.get("HTTP_X_STARLINK_ACTION") != action
                or environ.get("HTTP_SEC_FETCH_SITE") in ("cross-site", "same-site")
                or not self.same_origin(environ)):
            return reply("403 Forbidden", {"error": "Dish commands must be sent from this dashboard."})
        mode = None
        if action == "snow-melt":
            body = self.read_json(environ)
            mode = body.get("mode") if isinstance(body, dict) else None
            if mode not in SNOW_MELT_MODES:
                return reply("400 Bad Request", {"error": "Choose a snow melt mode: " + ", ".join(SNOW_MELT_MODES) + "."})
        account = next((username for candidate, username, _ in self.accounts if candidate == role), "demo")
        status, body = self.monitor.control(action, f"{account} from {client}", mode)
        headers = (("Retry-After", str(body["retry_after"])),) if "retry_after" in body else ()
        return reply(status, body, headers=headers)

    @staticmethod
    def read_json(environ):
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
            if not 0 < length <= MAX_BODY_BYTES:
                return None
            return json.loads(environ["wsgi.input"].read(length))
        except (KeyError, ValueError, OSError):
            return None
