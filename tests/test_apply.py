"""Regression coverage for the application lifecycle and installation assumptions."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import sys
import subprocess

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import relaybox as rb
from 检查附录.复核用例 import Service, rule


class ApplyTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "realm.toml"
        self.settings = rb.Settings(self.root / "app.db", self.root / "auth", self.path)
        self.app = rb.RelayBox(self.settings)
        self.service = Service()
        self.service.active = self.service.enabled = False
        self.enterContext(patch.object(rb.subprocess, "run", side_effect=self.service.run))
        self.enterContext(patch.object(rb.time, "sleep", return_value=None))
        self.id = self.app.save_rule(rule())

    def test_first_start_failure_removes_new_file(self):
        self.service.events["restart"] = ["fail"]
        with self.assertRaisesRegex(RuntimeError, "restart failed"):
            self.app.apply()
        self.assertFalse(self.path.exists())
        self.assertFalse(self.service.active)
        self.assertFalse(self.service.enabled)
        self.assertEqual(self.app.status()["config_state"], "pending")

    def test_timeout_before_first_write(self):
        self.service.events["is-enabled"] = ["timeout"]
        with self.assertRaisesRegex(RuntimeError, "未更改配置"):
            self.app.apply()
        self.assertEqual(self.service.calls, ["is-active", "is-enabled"])
        self.assertFalse(self.path.exists())

    def test_all_previous_service_combinations(self):
        old = b"# previous\r\n# \xff\n"
        for active in (False, True):
            for enabled in (False, True):
                with self.subTest(active=active, enabled=enabled):
                    self.path.write_bytes(old)
                    self.service.active, self.service.enabled = active, enabled
                    self.service.events["restart"] = ["fail"]
                    with self.assertRaisesRegex(RuntimeError, "已核对旧文件"):
                        self.app.apply()
                    self.assertEqual(self.path.read_bytes(), old)
                    self.assertEqual((self.service.active, self.service.enabled), (active, enabled))

    def test_post_query_timeout_is_rolled_back(self):
        self.app.apply()
        old = self.path.read_bytes()
        self.app.save_rule(rule(remote_port=9443), self.id)
        self.service.events["is-active"] = [None, None, "timeout"]
        with self.assertRaisesRegex(RuntimeError, "核对配置和服务状态失败"):
            self.app.apply()
        self.assertEqual(self.path.read_bytes(), old)
        self.assertTrue(self.service.active)
        self.assertEqual(self.app.status()["config_state"], "pending")

    def test_second_failure_is_reported(self):
        self.app.apply()
        self.service.events["restart"] = ["fail", "timeout"]
        with self.assertRaisesRegex(RuntimeError, "restart failed.*恢复未完成.*timed out"):
            self.app.apply(force=True)
        self.assertIsNone(self.app._confirmed())

    def test_unconfirmed_previous_configuration_is_applied_once(self):
        self.path.write_bytes(rb.realm_config(self.app.list_rules()).encode())
        self.service.active = self.service.enabled = True
        self.assertEqual(self.app.status()["config_state"], "unverified")
        self.assertTrue(self.app.apply()["changed"])
        self.app.save_rule(rule(name="new title"), self.id)
        self.assertEqual(self.app.status()["config_state"], "applied")
        self.assertFalse(rb.RelayBox(self.settings).apply()["changed"])
        self.assertEqual(self.service.calls.count("restart"), 1)
        self.assertTrue(self.app.apply(force=True)["changed"])
        self.assertEqual(self.service.calls.count("restart"), 2)

    def test_changed_target_and_config_damage_are_visible(self):
        self.app.apply()
        self.app.save_rule(rule(remote_port=9443), self.id)
        self.assertEqual(self.app.status()["config_state"], "pending")
        self.assertEqual(self.app.status()["active_rules"], 1)
        for data in [b"\xff", b"[zzz", b"endpoints=3", b"", b"[[endpoints]]"]:
            with self.subTest(data=data):
                self.path.write_bytes(data)
                result = self.app.status()
                self.assertEqual(result["config_state"], "error")
                self.assertIsNone(result["active_rules"])
                self.assertTrue(result["warning"])

    def test_stop_restores_enabled_if_verification_fails(self):
        self.app.apply()
        self.app.delete_rule(self.id)
        self.service.events["is-active"] = [None, "timeout"]
        with self.assertRaisesRegex(RuntimeError, "已核对旧文件"):
            self.app.apply()
        self.assertTrue(self.service.active)
        self.assertTrue(self.service.enabled)
        self.assertEqual(self.app.applied_rule_count(), 1)

    def test_external_stop_and_enable_changes_detected(self):
        self.app.apply()
        self.service.active = False
        self.assertEqual(self.app.status()["config_state"], "mismatch")
        self.assertTrue(self.app.apply()["changed"])
        self.service.enabled = False
        self.assertEqual(self.app.status()["config_state"], "mismatch")
        self.app.apply()
        self.assertTrue(self.service.enabled)

    def test_status_does_not_hide_saved_rules_on_query_errors(self):
        self.service.events["is-active"] = ["unavailable"]
        status = self.app.status()
        self.assertEqual(status["service"], "unknown")
        self.assertEqual(len(status["rules"]), 1)
        self.assertIn("query failed", status["warning"])

    def test_no_restart_after_live_check_failure(self):
        self.app.apply()
        self.settings.verify_listeners = True
        with patch.object(self.app, "_main_pid", return_value="342"), \
             patch.object(self.app, "_owned_listeners", return_value=set()):
            with self.assertRaisesRegex(RuntimeError, "未监听 TCP 20001"):
                self.app.apply()
        self.assertEqual(self.service.calls.count("restart"), 1)

    def test_pid_changed_or_missing_port_rejects_new_config(self):
        self.settings.verify_listeners = True
        with patch.object(self.app, "_main_pid", side_effect=["51", "52"]), \
             patch.object(self.app, "_owned_listeners", return_value={("tcp", 20001)}):
            with self.assertRaisesRegex(RuntimeError, "主进程发生变化"):
                self.app.apply()
        self.assertFalse(self.path.exists())
        with patch.object(self.app, "_main_pid", return_value="99"), \
             patch.object(self.app, "_owned_listeners", return_value={("udp", 20001)}):
            with self.assertRaisesRegex(RuntimeError, "未监听 TCP 20001"):
                self.app.apply()
        self.assertFalse(self.path.exists())

    def test_proc_listener_filter(self):
        (self.root / "fd").mkdir()
        (self.root / "fd" / "1").touch()
        (self.root / "net").mkdir()
        for proto, state in [("tcp", "0A"), ("udp", "07")]:
            table = self.root / "net" / proto
            table.write_text(
                f"0: 00000000:4E21 00000000:0000 {state} 0 0 0 0 0 101 0\n"
                f"1: 00000000:4E22 00000000:0000 {state} 0 0 0 0 0 999 0\n"
                f"2: 0100007F:4E23 00000000:0000 {state} 0 0 0 0 0 101 0\n"
                "3: 00000000:4E24 00000000:0000 01 0 0 0 0 0 101 0\n", encoding="ascii")
        with patch.object(rb.os, "readlink", return_value="socket:[101]"):
            found = self.app._owned_listeners(self.root, {"tcp", "udp"})
        self.assertEqual(found, {("tcp", 20001), ("udp", 20001)})

    def test_invalid_fields(self):
        for changes in (dict(name=None), dict(remote_host="300.10.20.1"),
                        dict(remote_host="[hostname]"), dict(remote_port=False),
                        dict(local_port="12.0"), dict(local_port=1.0),
                        dict(remote_port=65536), dict(local_port=-1)):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                rule(**changes)
        self.assertEqual(rule(remote_port="65535")["remote_port"], 65535)
        with self.assertRaisesRegex(ValueError, "管理面板"):
            self.app.save_rule(rule(local_port=self.settings.panel_port))
        self.app.save_rule(rule(local_port=self.settings.panel_port, protocol="udp"))

    def test_linux_inactive_exit_code(self):
        result = subprocess.CompletedProcess(["systemctl"], 3, "inactive\n", "")
        with patch.object(rb.subprocess, "run", return_value=result):
            self.assertEqual(self.app.service_state(), "inactive")

    def test_expired_login_records_are_pruned(self):
        with patch.object(rb.time, "monotonic", side_effect=[1, 302]):
            self.app.record_login("old", False)
            self.app.record_login("new", False)
        self.assertEqual(set(self.app.login_failures), {"new"})
