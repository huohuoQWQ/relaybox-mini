"""RelayBox Mini 功能复核。使用临时目录和模拟 systemctl，不连接 VPS。

在项目目录运行 python -B 检查附录/复核用例.py
每项断言都描述预期行为，原版不满足的项目会显示 FAIL。
"""
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import relaybox as rb


def rule(**changes):
    return rb.validate_rule(dict(name="Example", protocol="tcp", enabled=True,
                                 local_port=20001, remote_host="target.example",
                                 remote_port=8443) | changes)


class Service:
    """只模拟本次复核涉及的命令以及进程和自启两个独立状态。"""

    def __init__(self):
        self.active = True
        self.enabled = True
        self.calls = []
        self.events = {}

    def run(self, cmd, **kwargs):
        assert cmd[0] == "systemctl"
        op = cmd[1]
        self.calls.append(op)
        queue = self.events.get(op)
        event = queue.pop(0) if queue else None

        def result(ok=True, output="", error=""):
            return subprocess.CompletedProcess(cmd, 0 if ok else 1, output, error)

        if event == "timeout":
            raise subprocess.TimeoutExpired(cmd, 5)
        if event == "unavailable":
            return result(False, "", "query failed")
        if event == "exit":
            self.active = False
        if event == "fail":
            self.active = False
            return result(False, "", "restart failed")

        if op == "is-active":
            return result(self.active, "active" if self.active else "inactive")
        if op == "is-enabled":
            return result(self.enabled, "enabled" if self.enabled else "disabled")
        if op == "enable":
            self.enabled = True
        elif op == "disable":
            self.enabled = False
            if "--now" in cmd:
                self.active = False
        elif op == "restart":
            self.active = True
        elif op == "stop":
            self.active = False
        else:
            raise AssertionError(cmd)
        return result()


class Review(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.path = root / "realm.toml"
        self.app = rb.RelayBox(rb.Settings(root / "rules.db", root / "auth.json", self.path))
        self.id = self.app.save_rule(rule())
        self.previous = rb.realm_config([rule(remote_port=443)]).encode()
        self.path.write_bytes(self.previous)
        self.service = Service()
        stub = patch.object(rb.subprocess, "run", side_effect=self.service.run)
        stub.start()
        self.addCleanup(stub.stop)

    def endpoints(self):
        return tomllib.loads(self.path.read_text(encoding="utf-8")).get("endpoints", [])

    def test_empty_rules(self):
        """对照组，清空并应用后无端点，进程与自启都关闭。"""
        self.app.delete_rule(self.id)
        self.app.apply()
        self.assertEqual(self.endpoints(), [])
        self.assertFalse(self.service.active)
        self.assertFalse(self.service.enabled)

    def test_shared_port(self):
        """对照组，TCP 和 UDP 可共用数字端口，IPv6 目标带方括号。"""
        self.app.save_rule(rule(protocol="udp", remote_host="2001:db8::20"))
        self.app.apply()
        tcp, udp = self.endpoints()
        self.assertEqual(tcp["listen"], udp["listen"])
        self.assertEqual(udp["remote"], "[2001:db8::20]:8443")
        self.assertEqual(udp["network"], {"no_tcp": True, "use_udp": True})
        self.assertEqual(tcp["network"], {"no_tcp": False, "use_udp": False})

    def test_enabled_query_timeout(self):
        """自启查询超时时旧配置必须保留。"""
        self.service.events["is-enabled"] = ["timeout"]
        with self.assertRaises((RuntimeError, subprocess.TimeoutExpired)):
            self.app.apply()
        self.assertEqual(self.path.read_bytes(), self.previous)

    def test_unknown_state(self):
        """查询失败且没有有效状态时应中止，不能把运行中服务当成已停止。"""
        self.service.events = {"is-active": ["unavailable"], "restart": ["fail"]}
        with self.assertRaises(RuntimeError):
            self.app.apply()
        self.assertTrue(self.service.active, self.service.calls)

    def test_restore_autostart(self):
        """手动启动但未设自启时，回滚后应维持该组合。"""
        self.service.enabled = False
        self.service.events["restart"] = ["fail"]
        with self.assertRaises(RuntimeError):
            self.app.apply()
        self.assertEqual(self.path.read_bytes(), self.previous)
        self.assertTrue(self.service.active)
        self.assertFalse(self.service.enabled, self.service.calls)

    def test_early_exit(self):
        """服务在启动确认阶段退出时应报告失败，恢复旧配置。"""
        self.service.events["is-active"] = [None, None, "exit"]
        with self.assertRaises(RuntimeError):
            self.app.apply()
        self.assertEqual(self.path.read_bytes(), self.previous)

    def test_same_snapshot(self):
        """两次读取之间规则被停用，落盘配置与启停决策必须一致。"""
        original = self.app.list_rules
        captured = False

        def read_rules():
            nonlocal captured
            snapshot = original()
            if not captured:
                captured = True
                # 模拟另一个编辑请求在第一份查询结果返回时已提交。
                with self.app.connect() as con:
                    con.execute("UPDATE rules SET enabled=0 WHERE id=?", (self.id,))
                con.close()
            return snapshot

        with patch.object(self.app, "list_rules", side_effect=read_rules):
            self.app.apply()
        self.assertEqual(bool(self.endpoints()), self.service.active, self.service.calls)

    def test_late_rollback(self):
        """请求 A 的迟到回滚不应覆盖请求 B 成功应用的目标。"""
        paused = threading.Event()
        release = threading.Event()
        started_b = threading.Event()

        def pause_first(cmd, **kwargs):
            if cmd[1] == "restart" and not paused.is_set():
                paused.set()
                self.assertTrue(release.wait(8))
                return subprocess.CompletedProcess(cmd, 1, "", "A failed")
            return self.service.run(cmd, **kwargs)

        def apply_b():
            started_b.set()
            self.app.save_rule(rule(remote_port=9443), self.id)
            return self.app.apply()

        with patch.object(rb.subprocess, "run", side_effect=pause_first), \
                ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(self.app.apply)
            try:
                self.assertTrue(paused.wait(4))
                second = workers.submit(apply_b)
                self.assertTrue(started_b.wait(4))
                try:
                    second.result(timeout=1)
                except TimeoutError:
                    # 有串行锁的实现会等 A 完成。
                    pass
            finally:
                release.set()
            with self.assertRaises(RuntimeError):
                first.result(timeout=4)
            second.result(timeout=4)
        self.assertEqual(self.endpoints()[0]["remote"], "target.example:9443")

    def test_fractional_port(self):
        """小数端口应拒绝，不能截断。"""
        with self.assertRaises(ValueError):
            rule(local_port=20001.8)

    def test_boolean_port(self):
        """布尔值不能当作端口 1。"""
        with self.assertRaises(ValueError):
            rule(remote_port=True)

    def test_null_host(self):
        """空目标不能被转换为域名。"""
        with self.assertRaises(ValueError):
            rule(remote_host=None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
