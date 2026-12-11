"""Delivers events to a webhook from a background thread, so sampling never waits on it.

Deliveries that fail are retried for an hour. That matters here more than usual: the most
interesting event is the connection going down, and that is when a webhook on the internet
cannot be reached.
"""

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timezone
from urllib.parse import urlsplit

log = logging.getLogger("starlink.notify")


class Notifier:
    RETRY_SECONDS = 60
    MAX_AGE_SECONDS = 3600
    TIMEOUT_SECONDS = 8

    def __init__(self, url, style="json", clock=time.time, post=None):
        self.url = url
        self.style = style
        self.clock = clock
        self.post = post or self._post
        self.pending = deque(maxlen=100)
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.thread = None
        self.host = urlsplit(url).hostname if url else None  # the full address may hold a token

    def notify(self, event):
        """Queue an event dict (time, kind, level, message) for delivery."""
        if not self.url:
            return
        with self.lock:
            self.pending.append(dict(event, queued=self.clock()))
            if self.thread is None:
                self.thread = threading.Thread(target=self._run, name="webhook", daemon=True)
                self.thread.start()
        self.wake.set()

    def payload(self, event, now):
        """The request body and content type for one event."""
        text = "Starlink: " + event["message"]
        if now - event["queued"] > 120:
            happened = datetime.fromtimestamp(event["queued"], timezone.utc)
            text += happened.strftime(" (delayed; happened at %H:%M UTC)")
        if self.style == "text":
            return text.encode("utf-8"), "text/plain; charset=utf-8"
        body = {
            "source": "starlink-monitor",
            "event": event["kind"],
            "level": event["level"],
            "message": event["message"],
            "text": text,
            "time": event["time"],
        }
        return json.dumps(body).encode("utf-8"), "application/json"

    def _post(self, body, content_type):
        request = urllib.request.Request(
            self.url, data=body, method="POST",
            headers={"Content-Type": content_type, "User-Agent": "starlink-monitor"},
        )
        with urllib.request.urlopen(request, timeout=self.TIMEOUT_SECONDS) as response:
            response.read(1024)

    def deliver(self):
        """Send queued events in order. Returns False when one must be retried later."""
        while True:
            with self.lock:
                if not self.pending:
                    return True
                event = self.pending[0]
            now = self.clock()
            retry = False
            if now - event["queued"] > self.MAX_AGE_SECONDS:
                log.warning("Giving up on the webhook for: %s", event["message"])
            else:
                try:
                    self.post(*self.payload(event, now))
                except urllib.error.HTTPError as error:
                    # The receiver answered and said no; sending the same body again will not help.
                    retry = error.code >= 500 or error.code in (408, 429)
                    log.warning("Webhook at %s answered HTTP %s for: %s%s", self.host, error.code, event["message"],
                                "; will retry." if retry else "")
                except (OSError, ValueError) as error:
                    retry = True
                    log.warning("Webhook at %s is unreachable (%s); will retry.", self.host, error.__class__.__name__)
            if retry:
                return False
            with self.lock:
                if self.pending and self.pending[0] is event:
                    self.pending.popleft()

    def _run(self):
        while True:
            self.wake.wait()
            self.wake.clear()
            while not self.deliver():
                time.sleep(self.RETRY_SECONDS)
