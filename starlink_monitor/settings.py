"""Configuration, read once from the environment and checked before the service starts."""

import ipaddress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

LOOPBACK = frozenset({"127.0.0.1", "::1", "[::1]", "localhost"})
MIN_PASSWORD_LENGTH = 8
# Not a password policy, only a guard against the first things anyone would try.
WEAK_PASSWORDS = frozenset({
    "password", "password1", "passw0rd", "starlink", "starlink1", "dashboard", "changeme",
    "12345678", "123456789", "1234567890", "qwertyui", "qwerty123", "admin123", "administrator",
    "letmein1", "iloveyou",
})
TRUE = frozenset({"1", "true", "yes", "on"})
FALSE = frozenset({"", "0", "false", "no", "off"})


class SettingsError(ValueError):
    """The configuration is unusable; the message tells the operator what to change."""


@dataclass(frozen=True)
class Settings:
    demo: bool = False
    dish_address: str = "192.168.100.1:9200"
    dish_url: str = "http://192.168.100.1:9200"
    web_bind: str = "127.0.0.1"
    admin_username: str = "admin"
    admin_password: str = ""
    viewer_username: str = "viewer"
    viewer_password: str = ""
    controls: bool = True
    webhook_url: str = ""
    webhook_format: str = "json"
    outage_alert_seconds: int = 60
    trusted_proxies: tuple = ()

    @property
    def protected(self):
        """Whether visitors must sign in."""
        return bool(self.admin_password or self.viewer_password)


def _flag(environ, name, default):
    value = environ.get(name, "").strip().lower()
    if value in TRUE:
        return True
    if value in FALSE:
        return default if value == "" else False
    raise SettingsError(f"Set {name} to true or false.")


def _secret(environ, name):
    """A secret from NAME, or from the file that NAME_FILE points to (for Docker secrets)."""
    value = environ.get(name, "")
    path = environ.get(name + "_FILE", "").strip()
    if not path:
        return value
    if value:
        raise SettingsError(f"Set either {name} or {name}_FILE, not both.")
    try:
        return Path(path).read_text(encoding="utf-8").rstrip("\r\n")
    except (OSError, UnicodeDecodeError) as error:
        raise SettingsError(f"Could not read {name}_FILE ({path}): {error}") from error


def _check_account(label, username, password):
    if not username or ":" in username or username != username.strip():
        raise SettingsError(f"The {label} username must not be empty or contain a colon.")
    if not password:
        return
    if len(password) < MIN_PASSWORD_LENGTH:
        raise SettingsError(f"The {label} password must be at least {MIN_PASSWORD_LENGTH} characters long.")
    if password.lower() in WEAK_PASSWORDS or password.lower() == username.lower():
        raise SettingsError(f"The {label} password is too easy to guess. Choose another one.")


def _proxies(value):
    """Addresses, networks or host names whose X-Forwarded-For header is believed."""
    entries = []
    for item in value.replace(",", " ").split():
        try:
            entries.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            entries.append(item.lower())
    return tuple(entries)


def load(environ):
    """Build Settings from an environment mapping, raising SettingsError on bad values."""
    demo = _flag(environ, "DEMO_MODE", False)
    address = environ.get("DISH_ADDRESS", "").strip() or "192.168.100.1:9200"
    url = address if "://" in address else "http://" + address
    if not demo:
        try:
            parsed = urlsplit(url)
            valid = (parsed.scheme == "http" and parsed.hostname and parsed.port
                     and parsed.username is None and parsed.path in ("", "/")
                     and not parsed.query and not parsed.fragment)
        except ValueError:
            valid = False
        if not valid:
            raise SettingsError("Set DISH_ADDRESS to the dish host and gRPC port, for example 192.168.100.1:9200.")

    admin_username = environ.get("DASHBOARD_USERNAME", "").strip() or "admin"
    admin_password = _secret(environ, "DASHBOARD_PASSWORD")
    viewer_username = environ.get("VIEWER_USERNAME", "").strip() or "viewer"
    viewer_password = _secret(environ, "VIEWER_PASSWORD")
    _check_account("dashboard", admin_username, admin_password)
    _check_account("viewer", viewer_username, viewer_password)
    if admin_password and viewer_password:
        if admin_username == viewer_username:
            raise SettingsError("DASHBOARD_USERNAME and VIEWER_USERNAME must be different.")
        if admin_password == viewer_password:
            raise SettingsError("DASHBOARD_PASSWORD and VIEWER_PASSWORD must be different.")

    web_bind = environ.get("WEB_BIND", "").strip() or "127.0.0.1"
    if web_bind not in LOOPBACK and not (admin_password or viewer_password):
        raise SettingsError("Set DASHBOARD_PASSWORD when publishing the dashboard on the network.")

    webhook_url = environ.get("WEBHOOK_URL", "").strip()
    if webhook_url:
        try:
            parsed = urlsplit(webhook_url)
            valid = parsed.scheme in ("http", "https") and bool(parsed.hostname)
        except ValueError:
            valid = False
        if not valid:
            raise SettingsError("Set WEBHOOK_URL to an http:// or https:// address.")
    webhook_format = environ.get("WEBHOOK_FORMAT", "").strip().lower() or "json"
    if webhook_format not in ("json", "text"):
        raise SettingsError("Set WEBHOOK_FORMAT to json or text.")

    try:
        outage_alert_seconds = int(environ.get("OUTAGE_ALERT_SECONDS", "").strip() or 60)
    except ValueError:
        outage_alert_seconds = -1
    if not 0 <= outage_alert_seconds <= 86400:
        raise SettingsError("Set OUTAGE_ALERT_SECONDS to a number of seconds between 0 and 86400.")

    return Settings(
        demo=demo,
        dish_address=address,
        dish_url=url,
        web_bind=web_bind,
        admin_username=admin_username,
        admin_password=admin_password,
        viewer_username=viewer_username,
        viewer_password=viewer_password,
        controls=_flag(environ, "DISH_CONTROLS", True),
        webhook_url=webhook_url,
        webhook_format=webhook_format,
        outage_alert_seconds=outage_alert_seconds,
        trusted_proxies=_proxies(environ.get("TRUSTED_PROXIES", "")),
    )
