import tempfile
import unittest
from pathlib import Path

from starlink_monitor.settings import SettingsError, load


class SettingsTest(unittest.TestCase):
    def test_defaults_are_local_and_read_only(self):
        settings = load({})
        self.assertEqual(settings.dish_url, "http://192.168.100.1:9200")
        self.assertEqual(settings.web_bind, "127.0.0.1")
        self.assertFalse(settings.protected)
        self.assertTrue(settings.controls)

    def test_network_binding_needs_a_password(self):
        with self.assertRaisesRegex(SettingsError, "DASHBOARD_PASSWORD"):
            load({"WEB_BIND": "0.0.0.0"})
        self.assertTrue(load({"WEB_BIND": "0.0.0.0", "DASHBOARD_PASSWORD": "correct horse"}).protected)
        self.assertTrue(load({"WEB_BIND": "192.168.1.10", "VIEWER_PASSWORD": "look but no touch"}).protected)

    def test_weak_passwords_are_refused(self):
        for password in ("short", "password", "Starlink", "admin123"):
            with self.subTest(password=password), self.assertRaises(SettingsError):
                load({"DASHBOARD_PASSWORD": password})
        with self.assertRaises(SettingsError):
            load({"DASHBOARD_USERNAME": "operator1", "DASHBOARD_PASSWORD": "Operator1"})

    def test_accounts_must_differ(self):
        with self.assertRaisesRegex(SettingsError, "different"):
            load({"DASHBOARD_PASSWORD": "one good password", "VIEWER_PASSWORD": "one good password"})
        with self.assertRaisesRegex(SettingsError, "different"):
            load({"DASHBOARD_PASSWORD": "one good password", "VIEWER_PASSWORD": "another good one",
                  "VIEWER_USERNAME": "admin"})
        with self.assertRaisesRegex(SettingsError, "colon"):
            load({"DASHBOARD_USERNAME": "a:b"})

    def test_password_can_come_from_a_file(self):
        with tempfile.TemporaryDirectory() as folder:
            secret = Path(folder, "password")
            secret.write_text("from a secret file\n", encoding="utf-8")
            settings = load({"DASHBOARD_PASSWORD_FILE": str(secret)})
            self.assertEqual(settings.admin_password, "from a secret file")
            with self.assertRaisesRegex(SettingsError, "not both"):
                load({"DASHBOARD_PASSWORD_FILE": str(secret), "DASHBOARD_PASSWORD": "also set here"})
            with self.assertRaisesRegex(SettingsError, "Could not read"):
                load({"DASHBOARD_PASSWORD_FILE": str(Path(folder, "missing"))})

    def test_dish_address_is_validated_unless_demo(self):
        for address in ("192.168.100.1", "https://192.168.100.1:9200", "user@host:9200", "host:9200/path", "host:port"):
            with self.subTest(address=address), self.assertRaises(SettingsError):
                load({"DISH_ADDRESS": address})
        self.assertTrue(load({"DISH_ADDRESS": "anything", "DEMO_MODE": "true"}).demo)
        self.assertEqual(load({"DISH_ADDRESS": "dish.lan:9200"}).dish_url, "http://dish.lan:9200")

    def test_flags_and_numbers_are_strict(self):
        self.assertFalse(load({"DISH_CONTROLS": "false"}).controls)
        self.assertTrue(load({"DISH_CONTROLS": ""}).controls)
        for bad in ({"DISH_CONTROLS": "maybe"}, {"DEMO_MODE": "2"}, {"OUTAGE_ALERT_SECONDS": "soon"},
                    {"OUTAGE_ALERT_SECONDS": "-5"}, {"WEBHOOK_URL": "ftp://example.test/x"},
                    {"WEBHOOK_URL": "https://example.test/x", "WEBHOOK_FORMAT": "xml"}):
            with self.subTest(bad=bad), self.assertRaises(SettingsError):
                load(bad)

    def test_trusted_proxies_accept_addresses_networks_and_names(self):
        proxies = load({"TRUSTED_PROXIES": "10.0.0.2, 172.20.0.0/16 caddy"}).trusted_proxies
        self.assertEqual([str(proxy) for proxy in proxies], ["10.0.0.2/32", "172.20.0.0/16", "caddy"])


if __name__ == "__main__":
    unittest.main()
