"""Local tests only. Network counters, services and clocks are simulated."""
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch, Mock
import hashlib
import ipaddress
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import relaybox as rb
import traffic as tr


RULE = dict(name='demo', protocol='udp', remote_host='192.0.2.5', remote_port=443, local_port=22000, enabled=True)


class TrafficTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.app = app = rb.RelayBox(rb.Settings(root/'db', root/'auth', root/'config'))
        self.key = app.save_rule(RULE)
        self.enterContext(patch.object(app, 'service_state', return_value='active'))
        self.enterContext(patch.object(app, '_main_pid', return_value='1234'))
        self.listeners = self.enterContext(patch.object(app, '_check_listeners'))
        self.start = self.enterContext(patch.object(app.traffic, 'start'))

    def apply_snapshot(self):
        data = rb.realm_config(self.app.list_rules()).encode()
        self.app.settings.config.write_bytes(data)
        self.app._record_confirmation(hashlib.sha256(data).hexdigest())

    def test_only_confirmed_unchanged_entry(self):
        with self.assertRaises(KeyError):
            self.app.start_traffic(999)
        with self.assertRaisesRegex(ValueError, '确认'):
            self.app.start_traffic(self.key)
        self.apply_snapshot()
        self.app.save_rule(RULE | {'remote_port': 8443}, self.key)
        with self.assertRaisesRegex(ValueError, '尚未应用'):
            self.app.start_traffic(self.key)
        self.app.save_rule(RULE | {'enabled': False}, self.key)
        with self.assertRaisesRegex(ValueError, '启用'):
            self.app.start_traffic(self.key)
        self.start.assert_not_called()

    def test_shared_target_and_unchanged_db(self):
        self.app.save_rule(RULE | {'local_port': 22001})
        self.app.save_rule(RULE | {'protocol': 'tcp'})
        self.apply_snapshot()
        before = self.app.list_rules()
        self.app.start_traffic(self.key)
        self.listeners.assert_called_once_with({('udp', 22000)}, '1234')
        self.assertEqual(self.start.call_args.args[1:], ('1234', ['192.0.2.5']))
        self.assertEqual(self.app.list_rules(), before)

    def test_unavailable_realm_or_listener(self):
        self.apply_snapshot()
        self.app.service_state.return_value = 'inactive'
        with self.assertRaisesRegex(ValueError, '未运行'):
            self.app.start_traffic(self.key)
        self.app.service_state.return_value = 'active'
        self.listeners.side_effect = RuntimeError('missing listener')
        with self.assertRaises(RuntimeError):
            self.app.start_traffic(self.key)
        self.start.assert_not_called()

    def test_kernel_source_scoped_and_count_only(self):
        name = 'rb_0123456789abcdef'
        ips = {ipaddress.ip_address(ip) for ip in ['192.0.2.5', '2001:db8::1']}
        for proto in ['udp', 'tcp']:
            code = tr.table_source(name, 'system.slice/demo.service', RULE | {'protocol': proto}, ips)
            self.assertIn('flags owner', code)
            self.assertEqual(code.count(' counter comment '), 6)
            self.assertEqual(code.count('socket cgroupv2 level 2'), 6)
            self.assertIn('ip6 saddr 2001:db8::1 '+proto+' sport 443', code)
            self.assertNotRegex(code, r'\b(drop|accept|flush|delete|reject|log|queue|redirect)\b')
        for change in [{'protocol':'udp;drop'}, {'local_port':'22'}, {'remote_port':0}]:
            with self.assertRaises(RuntimeError):
                tr.table_source(name, 'system.slice/demo.service', RULE | change, ips)
        with self.assertRaises(RuntimeError):
            tr.table_source(name, 'unsafe";anything', RULE, ips)

    def test_sum_ipv4_and_ipv6_and_detect_missing_counter(self):
        def record(k):
            return {'rule': {'comment': k, 'expr': [{'counter': {'packets': 3, 'bytes': 250}}]}}
        rows = [record(k) for k in tr.LEGS]
        self.assertEqual(tr.totals(rows+[record('target_in')])['target_in'], {'packets':6,'bytes':500})
        with self.assertRaisesRegex(RuntimeError, '不完整'):
            tr.totals(rows[:-1])

    def test_sample_cadence_rates_and_shared_note(self):
        def counts(i):
            return {k:{'bytes': i*100, 'packets': i} for k in tr.LEGS}
        out = []
        with patch.object(tr, 'DURATION', 2), patch.object(tr, 'owned_table', return_value=nullcontext()), \
                patch.object(tr.Path, 'read_text', return_value='0::/system.slice/test.service'), \
                patch.object(tr.Path, 'exists', return_value=True), patch.object(tr.time, 'sleep'), \
                patch.object(tr.time, 'monotonic', side_effect=[0,0,0,1,1,2,2]), \
                patch.object(tr, 'read_counts', side_effect=[counts(0),counts(2),counts(5)]):
            tr.sample({'rule': RULE, 'pid': 1234, 'peers': ['192.0.2.5']}, out.append)
        self.assertEqual([s['elapsed'] for s in out], [0,1,2])
        self.assertEqual(out[2]['counts']['target_in']['bytes_per_second'], 300)
        self.assertIn('共用', out[2]['note'])

    def test_only_one_active_run_and_stop_is_scoped(self):
        monitor = rb.TrafficMonitor()
        monitor.data = {'status':'running','run':'one'}
        monitor.process = proc = Mock()
        with self.assertRaisesRegex(ValueError, '已有检测'):
            monitor.start(RULE, 456, [])
        self.assertEqual(monitor.stop('previous')['status'], 'running')
        proc.terminate.assert_not_called()
        self.assertEqual(monitor.stop('one')['status'], 'stopped')
        proc.terminate.assert_called_once()
