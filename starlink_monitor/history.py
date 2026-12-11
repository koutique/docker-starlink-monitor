"""Per-second dish readings folded into ten-second buckets and kept in memory for a day."""

STEP = 10
RETENTION = 24 * 3600
FIELDS = ("down", "up", "latency", "drop", "power")
DIGITS = {"down": 0, "up": 0, "latency": 1, "drop": 4, "power": 1}
# Range name -> (seconds shown, seconds per point). Every range draws at most 360 points.
RANGES = {"15m": (900, 10), "1h": (3600, 10), "6h": (6 * 3600, 60), "24h": (24 * 3600, 240)}


class History:
    def __init__(self, retention=RETENTION, step=STEP):
        self.retention = retention
        self.step = step
        self.buckets = {}  # bucket number -> [sum, count] for each of FIELDS

    def add(self, moment, values):
        """Record one reading; `values` follows FIELDS and holds None where nothing was measured."""
        index = int(moment // self.step)
        bucket = self.buckets.get(index)
        if bucket is None:
            bucket = self.buckets[index] = [0.0] * (2 * len(FIELDS))
        for position, value in enumerate(values):
            if value is not None:
                bucket[2 * position] += value
                bucket[2 * position + 1] += 1

    def prune(self, now):
        oldest = int((now - self.retention) // self.step)
        for index in [index for index in self.buckets if index < oldest]:
            del self.buckets[index]

    def series(self, now, span, step):
        """Averages for the `span` seconds up to `now`, one point per `step` seconds, None for gaps."""
        ratio = max(1, step // self.step)
        step = ratio * self.step
        last = int(now // step)
        count = max(1, span // step)
        columns = {field: [] for field in FIELDS}
        for slot in range(last - count + 1, last + 1):
            totals = [0.0] * (2 * len(FIELDS))
            for index in range(slot * ratio, (slot + 1) * ratio):
                bucket = self.buckets.get(index)
                if bucket:
                    for position, value in enumerate(bucket):
                        totals[position] += value
            for position, field in enumerate(FIELDS):
                samples = totals[2 * position + 1]
                if not samples:
                    columns[field].append(None)
                    continue
                mean = totals[2 * position] / samples
                columns[field].append(round(mean, DIGITS[field]) if DIGITS[field] else round(mean))
        return {"start": (last - count + 1) * step, "step": step, "count": count, **columns}
