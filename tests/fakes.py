"""Stand-ins shared by the tests: a settable clock and a scriptable dish."""

from starlink_monitor.dish import ALERT_FLAGS, DishError


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def telemetry(**changes):
    dish = {
        "available": True, "state": "CONNECTED", "disablement": "OKAY", "outage": None,
        "uptime": 5000, "hardware": "rev-test", "software": "fw-1", "dish_id": "TEST-DISH",
        "latency_ms": 30.0, "drop_rate": 0.0, "downlink_bps": 50e6, "uplink_bps": 5e6,
        "snr_persistently_low": False, "power_w": 40.0,
        "obstruction": {"fraction": 0.001, "currently": False},
        "alerts": dict.fromkeys(ALERT_FLAGS, False),
        "software_update": "IDLE", "update": {"reboot_ready": False},
        "restrictions": {"downlink": "NO_LIMIT", "uplink": "NO_LIMIT"},
        "cell_disabled": False, "snow_melt": "AUTO",
    }
    dish.update(changes)
    return dish


class FakeDish:
    """Returns whatever `self.next` holds; raises it when it is a DishError."""

    def __init__(self):
        self.next = telemetry()
        self.calls = []
        self.commands = []
        self.command_error = None

    def sample(self, since=None, obstruction_map=False):
        self.calls.append((since, obstruction_map))
        if isinstance(self.next, DishError):
            raise self.next
        return dict(self.next)

    def control(self, action, mode=None):
        if self.command_error:
            raise self.command_error
        self.commands.append((action, mode))
        return {"success": True}
