"""Exercise the VPS workflow in a temporary tree. Never modify system services."""
import io
import socket
import sqlite3
import sys
import tarfile
import unittest
from contextlib import closing, nullcontext, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import manage as m
import relaybox


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.manager = mgr = m.Manager(self.root)
        mgr.units.mkdir(parents=True)
        mgr.backups.mkdir()
        self.state = {unit: ["inactive", "disabled"] for unit in (m.PANEL, m.REALM)}
        self.calls = []
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(m, "exclusive", nullcontext))
        self.enterContext(patch.object(m, "verify_unit_paths"))
        self.enterContext(patch.object(m.sys.stdin, "isatty", return_value=True))
        self.enterContext(patch.object(m, "systemctl", side_effect=self.systemctl))
        self.enterContext(patch.object(m, "service_state", side_effect=lambda unit: tuple(self.state[unit])))
        self.health = self.enterContext(patch.object(m, "wait_healthy"))
        self.enterContext(patch.object(m, "address"))
        self.binary = self.enterContext(patch.object(m, "realm_binary", return_value=b"owned-realm"))
        self.password = self.enterContext(patch.object(relaybox, "prompt_password", return_value="test-password-123"))
        self.port = self.free_port()

    @staticmethod
    def free_port():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def test_linux_installs_live_traffic_dependencies_when_missing(self):
        installed = {"nft": False}
        def which(name):
            if name == "apt-get":
                return "/usr/bin/apt-get"
            if name == "nft" and installed["nft"]:
                return "/usr/sbin/nft"
            return None
        def run(*args, **kwargs):
            installed["nft"] = True
        with patch.object(m.platform, "system", return_value="Linux"), \
                patch.object(m.shutil, "which", side_effect=which), \
                patch.object(m.ctypes, "CDLL"), patch.object(m.subprocess, "run", side_effect=run) as calls:
            m.ensure_traffic_dependencies()
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(calls.call_args_list[1].args[0][-2:], ["nftables", "libnftables1"])

    def test_linux_keeps_existing_live_traffic_dependencies(self):
        with patch.object(m.platform, "system", return_value="Linux"), \
                patch.object(m.shutil, "which", side_effect=lambda name: "/usr/sbin/nft" if name == "nft" else None), \
                patch.object(m.ctypes, "CDLL"), patch.object(m.subprocess, "run") as run:
            m.ensure_traffic_dependencies()
        run.assert_not_called()

    def systemctl(self, action, unit=None):
        self.calls.append((action, unit))
        if action in ("start", "restart", "stop"):
            self.state[unit][0] = "inactive" if action == "stop" else "active"
        elif action in ("enable", "disable"):
            self.state[unit][1] = action + "d"
        else:
            self.assertEqual(action, "daemon-reload")

    def install(self):
        with patch("builtins.input", side_effect=[str(self.port)]):
            self.manager.install()
        mgr = self.manager
        self.app = relaybox.RelayBox(relaybox.Settings(mgr.db, mgr.auth, mgr.config, panel_port=self.port))
        return mgr

    def test_setup_creates_menu_and_validates_selected_port(self):
        mgr = self.install()
        self.assertEqual(mgr.layout(), "installed")
        self.assertEqual(mgr.port(), self.port)
        self.assertIn("EnvironmentFile=/etc/relaybox/panel.env", mgr.unit_lines(m.PANEL))
        self.assertEqual(mgr.command.read_bytes(), m.LAUNCHER)
        self.health.assert_called_once_with(self.port)
        self.assertTrue(relaybox.check_password(mgr.auth, "test-password-123"))
        self.assertNotIn(b"test-password-123", mgr.env.read_bytes() + mgr.auth.read_bytes())

    def test_no_terminal_or_cancel_writes_nothing(self):
        mgr = self.manager
        with patch.object(m.sys.stdin, "isatty", return_value=False), self.assertRaisesRegex(RuntimeError, "终端"):
            mgr.install()
        with patch("builtins.input", return_value="q"), self.assertRaises(EOFError):
            mgr.install()
        self.password.side_effect = KeyboardInterrupt
        with patch("builtins.input", return_value=str(self.port)), self.assertRaises(KeyboardInterrupt):
            mgr.install()
        self.assertFalse(any(p.exists() for p in mgr.programs + mgr.settings))
        self.assertFalse(self.calls)
        self.binary.assert_not_called()

    def test_invalid_and_busy_port_retry(self):
        with socket.socket() as busy:
            busy.bind(("0.0.0.0", 0))
            busy.listen()
            answers = ["-1", "65536", "0", "1.0", "abc", str(busy.getsockname()[1]), str(self.port)]
            with patch("builtins.input", side_effect=answers):
                self.assertEqual(self.manager.ask_port(None), self.port)
        self.assertIn("已占用", self.output.getvalue())

    def test_default_port_and_old_unit_migration(self):
        mgr = self.install()
        for path in (mgr.manifest, mgr.env, mgr.command, mgr.app / "manage.py", mgr.app / "traffic.py"):
            path.unlink()
        self.assertEqual(mgr.port(), 8765)
        panel = mgr.units / m.PANEL
        panel.write_text(panel.read_text().replace("EnvironmentFile=/etc/relaybox/panel.env",
                                                 f"Environment=RELAYBOX_PORT={self.port}"))
        self.assertEqual(mgr.layout(), "legacy")
        with patch("builtins.input", side_effect=AssertionError):
            mgr.install(upgrade=True)
        self.assertEqual(mgr.port(), self.port)
        self.assertEqual(mgr.layout(), "installed")
        self.password.assert_called_once()

    def test_upgrade_preserves_data_and_does_not_restart_realm(self):
        mgr = self.install()
        mgr.config.write_bytes(b"# active\n")
        before = [p.read_bytes() for p in mgr.settings]
        self.binary.return_value = b"updated-realm"
        with patch("builtins.input", side_effect=AssertionError):
            mgr.install(upgrade=True)
        self.assertEqual(before, [p.read_bytes() for p in mgr.settings])
        self.assertEqual(mgr.realm.read_bytes(), b"updated-realm")
        self.assertFalse(any(unit == m.REALM for _, unit in self.calls))

    def test_reconfigure_changes_password_and_port(self):
        mgr = self.install()
        new = self.free_port()
        self.password.return_value = "test-password-after-change"
        with patch("builtins.input", side_effect=[str(new), "y"]):
            mgr.install()
        self.assertEqual(mgr.port(), new)
        self.assertTrue(relaybox.check_password(mgr.auth, self.password.return_value))
        self.assertFalse(relaybox.check_password(mgr.auth, "test-password-123"))

    def test_rule_conflict_in_db_and_applied_config(self):
        mgr = self.install()
        port = self.free_port()
        rule = dict(name="TCP", protocol="tcp", local_port=port, remote_port=443,
                    remote_host="target.example", enabled=False)
        row = self.app.save_rule(rule)
        with self.assertRaisesRegex(ValueError, "已有转发"):
            mgr.check_port(port)
        self.app.delete_rule(row)
        mgr.config.write_text(relaybox.realm_config([rule | {"enabled": True}]))
        with self.assertRaisesRegex(ValueError, "已应用"):
            mgr.check_port(port)
        rule.update(protocol="udp", enabled=True)
        self.app.save_rule(rule)
        mgr.config.write_text(relaybox.realm_config([rule]))
        mgr.check_port(port)

    def test_port_failure_restores_port_and_service(self):
        mgr = self.install()
        new = self.free_port()
        self.health.side_effect = [RuntimeError("unhealthy"), None]
        with patch("builtins.input", return_value=str(new)), self.assertRaisesRegex(RuntimeError, "已恢复"):
            mgr.change_port()
        self.assertEqual(mgr.port(), self.port)
        self.assertEqual(self.state[m.PANEL], ["active", "enabled"])
        self.health.assert_called_with(self.port)

    def test_stopped_panel_stays_stopped_when_port_changes(self):
        mgr = self.install()
        self.state[m.PANEL][0] = "inactive"
        new = self.free_port()
        with patch("builtins.input", return_value=str(new)):
            mgr.change_port()
        self.assertEqual(mgr.port(), new)
        self.assertEqual(self.state[m.PANEL], ["inactive", "enabled"])

    def test_failed_install_leaves_no_credentials_or_units(self):
        self.health.side_effect = RuntimeError("unhealthy")
        with self.assertRaisesRegex(RuntimeError, "unhealthy"):
            self.install()
        self.assertFalse(any(p.exists() for p in self.manager.programs + self.manager.settings))
        self.assertEqual(self.state[m.PANEL], ["inactive", "disabled"])

    def test_failed_reconfiguration_restores_old_credentials_and_programs(self):
        mgr = self.install()
        before = {p: p.read_bytes() for p in mgr.programs + [mgr.env, mgr.auth, mgr.manifest]}
        self.binary.return_value = b"new binary"
        self.password.return_value = "a-different-password"
        self.health.side_effect = [RuntimeError("unhealthy"), None]
        with patch("builtins.input", side_effect=[str(self.free_port()), "y"]), self.assertRaises(RuntimeError):
            mgr.install()
        self.assertEqual(before, {p: p.read_bytes() for p in before})

    def test_backup_contains_valid_sqlite_and_restarts_only_panel(self):
        mgr = self.install()
        mgr.config.write_bytes(b"# forwarded\n")
        (mgr.etc / "unrelated").write_text("keep")
        self.calls.clear()
        archive = mgr.backup()
        with tarfile.open(archive) as tar:
            self.assertCountEqual(tar.getnames(), ["etc/relaybox/" + p.name for p in mgr.settings[:3]] +
                                  ["var/lib/relaybox/rules.db"])
            restored = self.root / "restored.db"
            restored.write_bytes(tar.extractfile("var/lib/relaybox/rules.db").read())
            with closing(sqlite3.connect(restored)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM rules").fetchone(), (0,))
        self.assertEqual(self.calls, [("stop", m.PANEL), ("start", m.PANEL)])

    def test_uninstall_reinstall_and_purge_only_own_files(self):
        mgr = self.install()
        mgr.config.write_bytes(b"# applied\n")
        other = [p / "unrelated" for p in (mgr.etc, mgr.app, mgr.bin, mgr.units, mgr.data)]
        for path in other:
            path.write_text("untouched")
        before = [p.read_bytes() for p in mgr.settings]
        with patch("builtins.input", return_value="UNINSTALL"):
            self.assertTrue(mgr.operate("11"))
        self.assertFalse(any(p.exists() for p in mgr.programs))
        self.assertEqual(before, [p.read_bytes() for p in mgr.settings])
        with patch("builtins.input", side_effect=["", ""]):
            mgr.install()
        self.assertEqual(before, [p.read_bytes() for p in mgr.settings])
        with patch("builtins.input", return_value="DELETE"):
            self.assertTrue(mgr.operate("12"))
        self.assertFalse(any(p.exists() for p in mgr.programs + mgr.settings + [mgr.manifest]))
        self.assertTrue(all(p.read_text() == "untouched" for p in other))

    def test_uninstall_cancellation_and_foreign_binary(self):
        mgr = self.install()
        self.calls.clear()
        with patch("builtins.input", return_value="UNINSTALL"):
            self.assertFalse(mgr.uninstall(True))
        mgr.realm.write_bytes(b"someone else's realm")
        with patch("builtins.input", return_value="DELETE"), self.assertRaises(RuntimeError):
            mgr.uninstall(True)
        self.assertFalse(self.calls)
        self.assertTrue(mgr.auth.exists())

    def test_existing_standalone_realm_refuses_install(self):
        mgr = self.manager
        mgr.bin.mkdir(parents=True)
        mgr.realm.write_bytes(b"other")
        with self.assertRaisesRegex(RuntimeError, "同名"):
            mgr.install()
        self.assertEqual(mgr.realm.read_bytes(), b"other")

    def test_stop_failure_keeps_files(self):
        mgr = self.install()
        with patch("builtins.input", return_value="DELETE"), patch.object(m, "systemctl", side_effect=OSError), \
                self.assertRaises(OSError):
            mgr.uninstall(True)
        self.assertTrue(mgr.db.exists())
        self.assertEqual(mgr.layout(), "installed")

    def test_menu_retries_invalid_number_and_handles_controls(self):
        mgr = self.install()
        self.calls.clear()
        with patch("builtins.input", side_effect=["invalid", "3", "5", "7", "6", "8", "9", "0"]), \
                patch.object(m.subprocess, "run") as logs:
            mgr.menu()
        self.assertIn("请输入 0 至 13", self.output.getvalue())
        self.assertEqual(self.calls, [(op, m.PANEL) for op in ("stop", "start", "restart")])
        self.assertIn("journalctl", logs.call_args.args[0])
        self.assertEqual(self.password.call_count, 2)

    def test_unrecognized_data_is_not_adopted(self):
        mgr = self.manager
        mgr.etc.mkdir(parents=True)
        mgr.config.write_bytes(b"# not ours")
        with self.assertRaisesRegex(RuntimeError, "归属不明"):
            mgr.install()
        self.assertEqual(mgr.config.read_bytes(), b"# not ours")
        self.assertFalse(self.calls)

    def test_failed_first_start_can_retry_with_empty_db(self):
        mgr = self.manager
        relaybox.RelayBox(relaybox.Settings(mgr.db, mgr.auth, mgr.config))
        self.assertEqual(mgr.layout(), "new")
        self.install()
        self.assertEqual(mgr.layout(), "installed")

    def test_invalid_applied_config_stops_the_change(self):
        mgr = self.install()
        self.calls.clear()
        for content in (b"endpoints=2", b"[[endpoints]]\n", b"[[endpoints]]\nlisten=1"):
            mgr.config.write_bytes(content)
            with patch("builtins.input", side_effect=[str(self.free_port())]), self.assertRaises(RuntimeError):
                mgr.change_port()
        self.assertEqual(mgr.port(), self.port)
        self.assertFalse(self.calls)

    def test_upgrade_from_manifest_without_traffic_worker(self):
        mgr = self.install()
        previous = m.json.loads(mgr.manifest.read_bytes())
        previous.pop('traffic.py')
        mgr.manifest.write_text(m.json.dumps(previous))
        with self.assertRaises(RuntimeError):
            mgr.layout()
        (mgr.app/'traffic.py').unlink()
        mgr.install(upgrade=True)
        self.assertEqual(mgr.layout(), 'installed')
        self.assertIn('traffic.py', m.json.loads(mgr.manifest.read_bytes()))

    def proxy_fixture(self):
        mgr = self.install()
        site = mgr.etc.parent/'caddy/Caddyfile'
        drop = mgr.units/(m.PANEL+'.d')/'https.conf'
        env = mgr.units/'caddy.service.d/relaybox.conf'
        for path in (site,drop,env):
            path.parent.mkdir()
        site.write_bytes(m.caddy_site(['old.example.org']))
        drop.write_bytes(b'[Service]\nEnvironment=RELAYBOX_HTTPS_HOST=old.example.org\n')
        env.write_bytes(b'[Service]\nEnvironmentFile=/etc/relaybox/panel.env\n')
        self.state['caddy.service'] = ['active','enabled']
        self.enterContext(patch.object(m.socket, 'getaddrinfo', return_value=[True]))
        self.stage = self.enterContext(patch.object(m.subprocess, 'run'))
        self.https = self.enterContext(patch.object(m, 'wait_https'))
        self.reload = self.enterContext(patch.object(m, 'systemctl'))
        return site,drop

    def test_stage_both_domains_then_confirm(self):
        site, drop = self.proxy_fixture()
        with patch('builtins.input', side_effect=['next.example.org','y']):
            self.manager.operate('13')
        self.assertIn(b'old.example.org, next.example.org', self.stage.call_args.kwargs['input'])
        self.assertEqual(site.read_bytes(), m.caddy_site(['next.example.org']))
        self.assertIn(b'HOST=next.example.org', drop.read_bytes())
        self.assertEqual(self.https.call_count, 2)
        self.reload.assert_called_with('reload', 'caddy.service')

    def test_domain_cancel_and_final_health_failure_restore_original(self):
        site, drop = self.proxy_fixture()
        initial = (site.read_bytes(),drop.read_bytes())
        with patch('builtins.input', side_effect=['new.example.org','n']):
            self.manager.change_domain()
        self.assertEqual(initial, (site.read_bytes(),drop.read_bytes()))
        self.https.side_effect = [None,RuntimeError('invalid certificate')]
        with patch('builtins.input', side_effect=['new.example.org','y']), self.assertRaisesRegex(RuntimeError, 'invalid'):
            self.manager.change_domain()
        self.assertEqual(initial, (site.read_bytes(),drop.read_bytes()))
        self.reload.assert_called_with('reload','caddy.service')

    def test_no_custom_site_overwrite_or_unsafe_domain(self):
        site, drop = self.proxy_fixture()
        for value in ('127.0.0.1', 'localhost', 'https://site.example.org', 'host:443', '*.example.org', 'a.b;cmd'):
            with self.assertRaises(ValueError):
                m.panel_domain(value)
        site.write_bytes(site.read_bytes()+b'other.example.com {\n file_server\n}\n')
        with self.assertRaisesRegex(RuntimeError, '多站点'):
            self.manager.change_domain()
        self.stage.assert_not_called()

    def test_fresh_https_setup_creates_caddy_files(self):
        mgr = self.install()
        self.state['caddy.service'] = ['inactive', 'disabled']
        site = mgr.etc.parent / 'caddy/Caddyfile'
        drop = mgr.units / (m.PANEL + '.d') / 'https.conf'
        env = mgr.units / 'caddy.service.d/relaybox.conf'
        with patch.object(m.shutil, 'which', return_value='/usr/bin/caddy'), \
                patch.object(m.socket, 'getaddrinfo', return_value=[True]), \
                patch.object(m, 'wait_https'), \
                patch('builtins.input', return_value='panel.example.org'):
            mgr.change_domain()
        self.assertEqual(site.read_bytes(), m.caddy_site(['panel.example.org']))
        self.assertEqual(drop.read_bytes(), m.caddy_panel_drop('panel.example.org'))
        self.assertEqual(env.read_bytes(), m.caddy_env_drop())
        self.assertIn(('start', 'caddy.service'), self.calls)
        self.assertIn(('restart', m.PANEL), self.calls)

    def test_fresh_https_setup_requires_caddy_and_rejects_partial_files(self):
        mgr = self.install()
        with patch.object(m, 'install_caddy', side_effect=RuntimeError('无法安装 Caddy')), \
                patch('builtins.input', return_value='panel.example.org'), \
                patch.object(m.socket, 'getaddrinfo', return_value=[True]), \
                self.assertRaisesRegex(RuntimeError, '无法安装 Caddy'):
            mgr.change_domain()
        site = mgr.etc.parent / 'caddy/Caddyfile'
        site.parent.mkdir(parents=True)
        site.write_bytes(b'custom')
        with self.assertRaisesRegex(RuntimeError, 'HTTPS 配置不完整'):
            mgr.change_domain()

    def test_install_caddy_uses_apt_when_missing(self):
        calls = []
        installed = [False]
        def fake_run(args, **kwargs):
            calls.append(args)
            if args[-1] == 'caddy' and args[1] == 'install':
                installed[0] = True
        def fake_which(name):
            if name == 'caddy':
                return '/usr/bin/caddy' if installed[0] else None
            return '/usr/bin/apt-get' if name == 'apt-get' else None
        with patch.object(m.shutil, 'which', side_effect=fake_which), \
                patch.object(m.subprocess, 'run', side_effect=fake_run):
            self.assertTrue(m.install_caddy())
        self.assertEqual(calls, [['/usr/bin/apt-get', 'update'],
                                 ['/usr/bin/apt-get', 'install', '-y', '--no-install-recommends', 'caddy']])

    def test_local_http_health_on_selected_port(self):
        import threading
        from http.server import ThreadingHTTPServer
        mgr = self.install()
        with ThreadingHTTPServer(("127.0.0.1", mgr.port()), relaybox.Handler) as server:
            server.app = self.app
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                real_wait_healthy(mgr.port())
            finally:
                server.shutdown()
                worker.join(timeout=3)


real_wait_healthy = m.wait_healthy


class UnitPathsTests(unittest.TestCase):
    def test_https_address_with_local_listener(self):
        env = 'RELAYBOX_HOST=127.0.0.1 RELAYBOX_HTTPS_HOST=panel.example.org'
        with patch.object(m.subprocess, 'check_output', return_value=env), redirect_stdout(io.StringIO()) as output:
            m.address(18080)
        self.assertIn('https://panel.example.org/', output.getvalue())
        self.assertIn('127.0.0.1:18080', output.getvalue())
        self.assertNotIn('http://', output.getvalue())

    def test_systemd_missing_or_external_unit(self):
        with TemporaryDirectory() as tmp, patch.object(m.subprocess, "run") as show:
            show.return_value.stdout = "LoadState=not-found\nFragmentPath=\n"
            show.return_value.returncode = 4
            m.verify_unit_paths(Path(tmp))
            show.return_value.stdout = "LoadState=loaded\nFragmentPath=/usr/lib/systemd/system/other.service\n"
            show.return_value.returncode = 0
            with self.assertRaisesRegex(RuntimeError, "服务文件位置"):
                m.verify_unit_paths(Path(tmp))

    def test_digest_mismatch_fails_before_unpack(self):
        def write_bad(url, path):
            path.write_bytes(b"wrong checksum")
        with patch.object(m, "download", side_effect=write_bad), patch.object(m.platform, "machine", return_value="amd64"):
            with self.assertRaisesRegex(RuntimeError, "SHA-256"):
                m.realm_binary()
