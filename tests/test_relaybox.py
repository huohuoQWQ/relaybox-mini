import getpass
import json
import warnings
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from urllib.parse import urlencode
from http.cookiejar import CookieJar
from pathlib import Path
from unittest.mock import patch
from http.server import ThreadingHTTPServer

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import relaybox


class RelayBoxTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.settings = relaybox.Settings(root / "rules.db", root / "password.json", root / "realm.toml")
        relaybox.write_password(self.settings.auth, "a-test-password-that-is-long-enough")
        self.app = relaybox.RelayBox(self.settings)

    def tearDown(self):
        self.temp.cleanup()

    def rule(self, **overrides):
        return relaybox.validate_rule({
            "name": "Japan Reality", "protocol": "tcp", "local_port": 20001,
            "remote_host": "198.51.100.20", "remote_port": 443, "enabled": True,
            **overrides,
        })

    def test_initial_password_setup_is_interactive_and_not_stored_in_plaintext(self):
        password_path = Path(self.temp.name) / "initial-auth.json"
        with patch("sys.argv", ["relaybox.py", "--init-password"]), \
             patch.dict(os.environ, {"RELAYBOX_AUTH_FILE": str(password_path)}), \
             patch("getpass.getpass", side_effect=["a-strong-test-password", "a-strong-test-password"]):
            self.assertEqual(relaybox.main(), 0)
        stored = password_path.read_text(encoding="utf-8")
        self.assertNotIn("a-strong-test-password", stored)
        self.assertTrue(relaybox.check_password(password_path, "a-strong-test-password"))

    def test_initial_password_mismatch_does_not_create_auth_file(self):
        password_path = Path(self.temp.name) / "mismatch-auth.json"
        with patch("sys.argv", ["relaybox.py", "--init-password"]), \
             patch.dict(os.environ, {"RELAYBOX_AUTH_FILE": str(password_path)}), \
             patch("getpass.getpass", side_effect=["a-strong-test-password", "a-different-password"]):
            self.assertEqual(relaybox.main(), 1)
        self.assertFalse(password_path.exists())

    def test_initial_password_shorter_than_twelve_characters_is_rejected(self):
        password_path = Path(self.temp.name) / "short-auth.json"
        with patch("sys.argv", ["relaybox.py", "--init-password"]), \
             patch.dict(os.environ, {"RELAYBOX_AUTH_FILE": str(password_path)}), \
             patch("getpass.getpass", side_effect=["too-short", "too-short"]):
            self.assertEqual(relaybox.main(), 1)
        self.assertFalse(password_path.exists())

    def test_password_init_does_not_overwrite_existing_login(self):
        before = self.settings.auth.read_bytes()
        with (patch("sys.argv", ["relaybox.py", "--init-password"]),
              patch.dict(os.environ, {"RELAYBOX_AUTH_FILE": str(self.settings.auth)}),
              patch("getpass.getpass") as prompt):
            self.assertEqual(relaybox.main(), 1)
            prompt.assert_not_called()
        self.assertEqual(self.settings.auth.read_bytes(), before)

    def test_cancel_password_change_preserves_original(self):
        before = self.settings.auth.read_bytes()
        for failure in (EOFError, KeyboardInterrupt):
            with (self.subTest(failure=failure),
                  patch("sys.argv", ["relaybox.py", "--set-password"]),
                  patch.dict(os.environ, {"RELAYBOX_AUTH_FILE": str(self.settings.auth)}),
                  patch("getpass.getpass", side_effect=["a-new-test-password", failure])):
                self.assertEqual(relaybox.main(), 1)
                self.assertEqual(self.settings.auth.read_bytes(), before)

    def test_no_echo_unavailable_aborts_before_password_input(self):
        path = Path(self.temp.name) / "unset.json"

        def fallback(prompt):
            warnings.warn("echo would be enabled", getpass.GetPassWarning)
            self.fail("must not read echoed input")

        with (patch("sys.argv", ["relaybox.py", "--init-password"]),
              patch.dict(os.environ, {"RELAYBOX_AUTH_FILE": str(path)}),
              patch("getpass.getpass", side_effect=fallback)):
            self.assertEqual(relaybox.main(), 1)
        self.assertFalse(path.exists())

    def test_host_validation_supports_ipv4_ipv6_and_domains(self):
        self.assertEqual(relaybox.validate_host("198.51.100.20"), "198.51.100.20")
        self.assertEqual(relaybox.validate_host("[2001:db8::20]"), "2001:db8::20")
        self.assertEqual(relaybox.validate_host("落地.example"), "xn--ces516h.example")
        with self.assertRaises(ValueError):
            relaybox.validate_host("example.com;touch /tmp/x")

    def test_realm_config_separates_tcp_and_udp(self):
        rules = [
            self.rule(),
            self.rule(name="Japan Hysteria2", protocol="udp", local_port=20002,
                      remote_host="node.example", remote_port=8443),
            self.rule(name="Disabled", local_port=20003, enabled=False),
        ]
        parsed = __import__("tomllib").loads(relaybox.realm_config(rules))
        self.assertEqual(len(parsed["endpoints"]), 2)
        tcp_network = parsed["endpoints"][0]["network"]
        udp_network = parsed["endpoints"][1]["network"]
        self.assertFalse(tcp_network["no_tcp"])
        self.assertFalse(tcp_network["use_udp"])
        self.assertTrue(udp_network["no_tcp"])
        self.assertTrue(udp_network["use_udp"])
        self.assertEqual(parsed["endpoints"][1]["remote"], "node.example:8443")

    def test_duplicate_protocol_and_local_port_is_rejected(self):
        self.app.save_rule(self.rule())
        with self.assertRaisesRegex(ValueError, "入口端口已被占用"):
            self.app.save_rule(self.rule(name="Duplicate"))
        self.app.save_rule(self.rule(name="UDP shares port", protocol="udp"))
        self.assertEqual(len(self.app.list_rules()), 2)

    def test_login_failures_are_rate_limited_and_success_clears_lock(self):
        for _ in range(8):
            self.app.record_login("127.0.0.1", False)
        self.assertGreater(self.app.login_retry_after("127.0.0.1"), 0)
        self.app.record_login("127.0.0.1", True)
        self.assertEqual(self.app.login_retry_after("127.0.0.1"), 0)

    def test_apply_failure_restores_previous_config(self):
        old = "# previous working config\n"
        self.settings.config.write_text(old, encoding="utf-8")
        self.app.save_rule(self.rule())
        restart_calls = 0

        def fake_run(command, **kwargs):
            nonlocal restart_calls
            if command[1] == "is-active":
                return relaybox.subprocess.CompletedProcess(command, 0, "active\n", "")
            if command[1] == "is-enabled":
                return relaybox.subprocess.CompletedProcess(command, 0, "enabled\n", "")
            if command[1] == "restart":
                restart_calls += 1
                if restart_calls == 1:
                    return relaybox.subprocess.CompletedProcess(command, 1, "", "realm failed to start")
                return relaybox.subprocess.CompletedProcess(command, 0, "", "")
            raise AssertionError(command)

        with patch("relaybox.subprocess.run", side_effect=fake_run):
            with self.assertRaisesRegex(RuntimeError, "已尝试恢复旧配置"):
                self.app.apply()
        self.assertEqual(self.settings.config.read_text(encoding="utf-8"), old)
        self.assertEqual(restart_calls, 2)

    def test_inactive_realm_after_restart_is_treated_as_failure(self):
        old = "# previous working config\n"
        self.settings.config.write_text(old, encoding="utf-8")
        self.app.save_rule(self.rule())
        active_checks = 0

        def fake_run(command, **kwargs):
            nonlocal active_checks
            if command[1] == "is-active":
                active_checks += 1
                state = "inactive\n" if active_checks == 1 else "failed\n"
                return relaybox.subprocess.CompletedProcess(command, 3, state, "")
            if command[1] == "is-enabled":
                return relaybox.subprocess.CompletedProcess(command, 1, "disabled\n", "")
            return relaybox.subprocess.CompletedProcess(command, 0, "", "")

        with patch("relaybox.subprocess.run", side_effect=fake_run):
            with self.assertRaisesRegex(RuntimeError, "Realm 服务状态为 failed"):
                self.app.apply()
        self.assertEqual(self.settings.config.read_text(encoding="utf-8"), old)

    def test_login_api_and_csrf_protection(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), relaybox.Handler)
        server.app = self.app
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        jar = CookieJar()
        client = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        try:
            with client.open(base + "/", timeout=5) as response:
                self.assertIn(b"RelayBox Mini", response.read())
            try:
                client.open(base + "/api/status", timeout=5)
                self.fail("API should require login")
            except urllib.error.HTTPError as error:
                self.assertEqual(error.code, 401)
                error.close()
            form = urlencode({"password": "a-test-password-that-is-long-enough"}).encode()
            with client.open(urllib.request.Request(base + "/login", data=form, method="POST"), timeout=10) as response:
                page = response.read().decode()
            match = __import__("re").search(r"const csrf=(\"[^\"]+\")", page)
            self.assertIsNotNone(match)
            csrf = json.loads(match.group(1))
            payload = json.dumps({
                "name": "Test", "protocol": "udp", "local_port": 21000,
                "remote_host": "node.example", "remote_port": 8443, "enabled": True,
            }).encode()
            request = urllib.request.Request(base + "/api/rules", data=payload, method="POST",
                                             headers={"Content-Type": "application/json"})
            try:
                client.open(request, timeout=5)
                self.fail("API should require a CSRF header")
            except urllib.error.HTTPError as error:
                self.assertEqual(error.code, 403)
                error.close()
            request.add_header("X-CSRF-Token", csrf)
            with client.open(request, timeout=5) as response:
                self.assertEqual(response.status, 201)
            request = urllib.request.Request(base + "/api/status", headers={"X-CSRF-Token": csrf})
            with patch.object(self.app, "service_state", return_value="inactive"):
                with client.open(request, timeout=5) as response:
                    payload = json.loads(response.read())
            self.assertEqual(payload["rules"][0]["protocol"], "udp")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
