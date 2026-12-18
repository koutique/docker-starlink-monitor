"""Live alignment: the dish's attitude streamed to the page while someone is aligning the dish.

The sampler reads the dish every ten seconds, far too slowly to follow a hand moving the dish.
While at least one page is in alignment mode, a reader thread keeps one dish connection open
and passes on every reading, about ten a second. All pages share that one reader, and it stops
a few seconds after the last page leaves, so the dish is not queried for nobody.
"""

import json
import logging
import threading
import time

from .dish import DishError

log = logging.getLogger("starlink.live")

MAX_VIEWERS = 4          # each open stream holds one of gunicorn's eight threads
LINGER_SECONDS = 5       # a page reload should not have to start a new dish client
RESTART_SECONDS = 2      # pause before restarting a dish client that exited
KEEPALIVE_SECONDS = 15   # a comment line keeps idle proxies from closing a quiet stream
FRIENDLY = {
    "unreachable": "The dashboard could not reach the dish on its gRPC port.",
    "timeout": "The dish did not answer in time.",
}


class LiveAlignment:
    def __init__(self, dish, clock=time.monotonic, sleep=time.sleep):
        self.dish = dish
        self.clock = clock
        self.sleep = sleep
        self.lock = threading.Condition()   # guards everything below
        self.viewers = 0
        self.left_at = None                 # when the last viewer left
        self.sequence = 0
        self.reading = None
        self.thread = None

    # -- viewers ----------------------------------------------------------------------------

    def subscribe(self):
        """Count a new viewer and make sure the reader runs. False when too many are watching."""
        with self.lock:
            if self.viewers >= MAX_VIEWERS:
                return False
            self.viewers += 1
            self.left_at = None
            if self.thread is None:
                self.thread = threading.Thread(target=self._run, name="live-alignment", daemon=True)
                self.thread.start()
            return True

    def unsubscribe(self):
        with self.lock:
            self.viewers = max(0, self.viewers - 1)
            if self.viewers == 0:
                self.left_at = self.clock()

    def wait(self, after, timeout):
        """The newest reading later than sequence `after`, or None if none arrives in `timeout` s."""
        deadline = time.monotonic() + timeout
        with self.lock:
            while self.reading is None or self.sequence <= after:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.lock.wait(remaining)
            return self.reading

    # -- the reader -------------------------------------------------------------------------

    def _keep_going(self):
        """Whether anyone still wants readings. When not, the reader is retired in the same step,
        so a viewer arriving now starts a fresh one instead of waiting on a reader that is leaving."""
        with self.lock:
            if self.viewers > 0 or (self.left_at is not None and self.clock() - self.left_at < LINGER_SECONDS):
                return True
            self.thread = None
            self.reading = None
            return False

    def _run(self):
        while self._keep_going():
            stream = None
            try:
                stream = self.dish.watch()
                for reading in stream:
                    self._publish(reading)
                    if not self._keep_going():
                        return
            except DishError as error:
                self._publish({"error": str(error)})
            except Exception:  # the reader must survive anything the client throws
                log.exception("Live alignment reading failed unexpectedly")
                self._publish({"error": "Live alignment failed unexpectedly."})
            finally:
                if stream is not None:
                    stream.close()
            self.sleep(RESTART_SECONDS)  # the client exited by itself; start it again

    def _publish(self, reading):
        if reading.get("error"):
            reading = {"error": FRIENDLY.get(reading.get("kind"), str(reading["error"]))}
        with self.lock:
            self.sequence += 1
            self.reading = dict(reading, sequence=self.sequence)
            self.lock.notify_all()


class LiveStream:
    """One page's text/event-stream of live readings.

    The WSGI server iterates it for as long as the page stays connected and calls close() when
    the page goes away, which releases the viewer.
    """

    def __init__(self, live, keepalive=KEEPALIVE_SECONDS):
        self.live = live
        self.keepalive = keepalive
        self.closed = False

    def __iter__(self):
        yield b"retry: 2000\n\n"
        sequence = 0
        while not self.closed:
            reading = self.live.wait(sequence, self.keepalive)
            if reading is None:
                yield b": waiting for the dish\n\n"
                continue
            sequence = reading["sequence"]
            yield b"data: " + json.dumps(reading, separators=(",", ":")).encode("utf-8") + b"\n\n"

    def close(self):
        if not self.closed:
            self.closed = True
            self.live.unsubscribe()
