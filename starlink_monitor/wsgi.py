"""Gunicorn entry point: `gunicorn starlink_monitor.wsgi:application`.

The sampler lives in this process, so the service must run with a single worker.
"""

import logging
import os
import sys

from .dish import DemoDish, Dish
from .live import LiveAlignment
from .monitor import Monitor
from .notify import Notifier
from .settings import SettingsError, load
from .web import Application

log = logging.getLogger("starlink")


def create(environ):
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        settings = load(environ)
    except SettingsError as error:
        log.critical("Configuration error: %s", error)
        raise SystemExit(4) from error  # gunicorn's "app failed to load" code stops the service

    dish = DemoDish() if settings.demo else Dish(settings.dish_url)
    notifier = Notifier(settings.webhook_url, settings.webhook_format) if settings.webhook_url else None
    monitor = Monitor(
        dish,
        target="Sample data" if settings.demo else settings.dish_address,
        demo=settings.demo,
        outage_alert_seconds=settings.outage_alert_seconds,
        notifier=notifier,
    )
    monitor.start()
    accounts = [name for name, password in (
        (settings.admin_username, settings.admin_password),
        (settings.viewer_username + " (read-only)", settings.viewer_password),
    ) if password]
    if not settings.controls:
        controls = "off"
    elif settings.admin_password or (settings.demo and not accounts):
        controls = "on"
    else:
        controls = "off (no administrator password)"
    log.info(
        "Starlink Monitor started: dish=%s, sign-in=%s, dish controls=%s, webhook=%s",
        "demo data" if settings.demo else settings.dish_address,
        ", ".join(accounts) if accounts else "none (this machine only)",
        controls,
        "on" if notifier else "off",
    )
    return Application(settings, monitor, live=LiveAlignment(dish))


application = create(os.environ)
