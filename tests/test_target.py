"""Check one saved destination at a time. No external network access is needed."""
import errno
import http.client
import json
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import relaybox as rb


def record(ip):
    family = socket.AF_INET6 if ':' in ip else socket.AF_INET
    return (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', (ip, 443))


class TargetChecks(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.app = rb.RelayBox(rb.Settings(tmp / 'rules.db', tmp / 'auth', tmp / 'config'))
        self.rule = dict(name='Saved', protocol='tcp', local_port=20001, remote_host='node.example',
                         remote_port=443, enabled=False)
        self.key = self.app.save_rule(self.rule)

    def test_saved_target_only_and_no_writes(self):
        before = self.app.list_rules()
        with patch('relaybox.tcp_check', return_value='connected') as check, patch.object(self.app, '_systemctl') as ctl:
            result = self.app.check_target(self.key)
            self.assertEqual(check.call_args.args[:2], ('node.example', 443))
            self.assertEqual(result['status'], 'connected')
            self.assertGreaterEqual(result['elapsed_ms'], 0)
            self.assertEqual(self.app.check_target(self.key)['status'], 'busy')
            check.assert_called_once()
            ctl.assert_not_called()
        self.assertEqual(before, self.app.list_rules())
        self.assertFalse(self.app.settings.config.exists())

    def test_missing_rule_and_udp_do_not_open_sockets(self):
        self.app.save_rule(self.rule | {'protocol': 'udp'}, self.key)
        with patch('relaybox.tcp_check') as check:
            self.assertEqual(self.app.check_target(self.key)['status'], 'udp')
            self.app.delete_rule(self.key)
            with self.assertRaises(KeyError):
                self.app.check_target(self.key)
            check.assert_not_called()

    def test_nonpublic_and_multicast_are_skipped_after_dns(self):
        for ip in ['127.0.0.1', '::1', '192.168.10.1', '10.1.2.3', '169.254.169.254', 'ff02::1',
                   '224.0.0.1', 'fe80::1', '::ffff:127.0.0.1', 'fc00::1', '0.0.0.0', '100.64.1.2']:
            with self.subTest(ip=ip), patch('socket.getaddrinfo', return_value=[record(ip)]), patch('socket.socket') as sock:
                self.assertEqual(rb.tcp_check('node.example', 443, time.monotonic()+5), 'unsupported')
                sock.assert_not_called()

    def test_numeric_address_pinned_and_dual_stack_fallback(self):
        records = [record('127.0.0.1'), record('2606:4700:4700::1111'), record('1.1.1.1'), record('1.0.0.1')]
        with patch('socket.getaddrinfo', return_value=records) as dns, patch('socket.socket') as factory:
            sock = factory.return_value.__enter__.return_value
            sock.connect.side_effect = [TimeoutError(), None]
            self.assertEqual(rb.tcp_check('node.example', 443, time.monotonic()+5), 'connected')
            dns.assert_called_once()
            self.assertEqual([call.args[0] for call in sock.connect.call_args_list], [r[-1] for r in records[1:3]])
            self.assertLessEqual(sock.settimeout.call_args_list[0].args[0], 2.5)
            sock.sendall.assert_not_called()

    def test_dns_and_connect_failures(self):
        with patch('socket.getaddrinfo', side_effect=socket.gaierror()):
            self.assertEqual(rb.tcp_check('node.example', 443, time.monotonic()+5), 'dns_error')
        for error, status in [(ConnectionRefusedError(), 'refused'), (TimeoutError(), 'timeout'),
                              (OSError(errno.ENETUNREACH, 'network'), 'unreachable'), (OSError(), 'failed')]:
            with self.subTest(status=status), patch('socket.getaddrinfo', return_value=[record('1.1.1.1')]), \
                    patch('socket.socket') as factory:
                factory.return_value.__enter__.return_value.connect.side_effect = error
                self.assertEqual(rb.tcp_check('node.example', 443, time.monotonic()+5), status)

    def test_slow_resolver_limited_even_after_timeout(self):
        release = threading.Event()
        finished = threading.Event()

        def slow(*args, **kwargs):
            release.wait(3)
            finished.set()
            return [record('1.1.1.1')]

        with patch('socket.getaddrinfo', side_effect=slow) as dns, patch.object(rb, 'CHECK_TIMEOUT', 0.05), \
                patch('socket.socket') as sock:
            try:
                for _ in range(2):
                    self.app.next_check = 0
                    self.assertEqual(self.app.check_target(self.key)['status'], 'timeout')
                self.app.next_check = 0
                self.assertEqual(self.app.check_target(self.key)['status'], 'busy')
                self.assertEqual(dns.call_count, 2)
            finally:
                release.set()
                self.assertTrue(finished.wait(1))
                for _ in range(2):
                    self.assertTrue(self.app.check_slots.acquire(timeout=1))
            sock.assert_not_called()

    def test_api_requires_login_csrf_and_only_a_saved_id(self):
        password = 'local-test-password'
        rb.write_password(self.app.settings.auth, password)
        server = self.enterContext(ThreadingHTTPServer(('127.0.0.1', 0), rb.Handler))
        server.app = self.app
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        url = f'/api/rules/{self.key}/check'
        headers = {'Content-Type': 'application/json'}

        def post(path=url, body=b'{}'):
            with closing(http.client.HTTPConnection(*server.server_address, timeout=3)) as client:
                client.request('POST', path, body, headers)
                response = client.getresponse()
                return response.status, json.loads(response.read())

        with patch('relaybox.tcp_check', return_value='timeout') as check:
            self.assertEqual(post()[0], 403)
            self.assertEqual(post(f'/api/rules/{self.key}/traffic')[0], 403)
            with closing(http.client.HTTPConnection(*server.server_address, timeout=5)) as client:
                client.request('POST', '/login', urlencode({'password': password}),
                               {'Content-Type': 'application/x-www-form-urlencoded'})
                login = client.getresponse()
                self.assertEqual(login.status, 303)
                headers['Cookie'] = login.getheader('Set-Cookie').split(';')[0]
                login.read()
                client.request('GET', '/', headers=headers)
                page = client.getresponse().read().decode()
            self.assertIn('测试连通性', page)
            self.assertEqual(post()[0], 403)
            headers['X-CSRF-Token'] = json.loads(re.search(r'const csrf=("[^"]+")', page)[1])
            monitor_url = f'/api/rules/{self.key}/traffic'
            with patch.object(self.app, 'start_traffic', return_value={'status': 'starting'}) as start:
                self.assertEqual(post(monitor_url, b'{"local_port":999}')[0], 400)
                self.assertEqual(post(monitor_url)[0], 202)
                start.assert_called_once_with(self.key)
            self.assertEqual(post('/api/rules/999/check')[0], 404)
            self.assertEqual(post('/api/rules/9999999999999999999/check')[0], 400)
            self.assertEqual(post(url+'?port=80')[0], 400)
            self.assertEqual(post(body=b'{"remote_host":"other.example","remote_port":80}')[0], 400)
            check.assert_not_called()
            code, result = post()
            self.assertEqual((code, result['status']), (200, 'timeout'))
            self.assertEqual(post()[0], 429)
            check.assert_called_once()

    def test_proxy_login_limit_uses_single_ip_only_in_loopback_mode(self):
        handler = Mock(app=self.app, client_address=('127.0.0.1', 12345), headers={'X-Forwarded-For':'192.0.2.1'})
        self.assertEqual(rb.Handler._login_address(handler), '127.0.0.1')
        self.app.settings.trust_proxy = True
        self.assertEqual(rb.Handler._login_address(handler), '192.0.2.1')
        self.app.settings.panel_host = '0.0.0.0'
        self.assertEqual(rb.Handler._login_address(handler), '127.0.0.1')
        self.app.settings.panel_host = '127.0.0.1'
        handler.headers['X-Forwarded-For'] = '192.0.2.1, 192.0.2.2'
        self.assertEqual(rb.Handler._login_address(handler), '127.0.0.1')
