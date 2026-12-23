"""Short-lived, counter-only Linux worker. Input comes from the panel's applied rules."""
import ctypes
import ipaddress
import json
import re
import secrets
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

DURATION = 30
LEGS = ('client_in', 'target_out', 'target_in', 'client_out')


def addresses(host):
    try:
        result = {ipaddress.ip_address(r[4][0]) for r in socket.getaddrinfo(host, None, type=socket.SOCK_DGRAM)}
    except socket.gaierror as exc:
        raise RuntimeError('目标域名解析失败，请检查中转机 DNS。') from exc
    if not result or len(result) > 32:
        raise RuntimeError('没有可用地址或域名返回的地址过多。')
    return result


def table_source(name, group, rule, ips):
    proto = rule['protocol']
    local, remote = rule['local_port'], rule['remote_port']
    if (proto not in ('tcp', 'udp') or not re.fullmatch(r'rb_[a-f0-9]{16}', name)
            or not re.fullmatch(r'[A-Za-z0-9_.@-]+(?:/[A-Za-z0-9_.@-]+)*', group)
            or any(type(p) is not int or not 1 <= p <= 65535 for p in (local, remote))):
        raise RuntimeError('无法匹配已应用的入口或 Realm 服务组。')
    table = 'inet ' + name
    owner = f'socket cgroupv2 level {group.count("/") + 1} "{group}"'
    lines = [f'create table {table} {{ flags owner; }}']
    for hook in ('input', 'output'):
        lines.append(f'add chain {table} {hook} {{ type filter hook {hook} priority 10; }}')

    def add(hook, match, label):
        lines.append(f'add rule {table} {hook} {match} {owner} counter comment "{label}"')

    add('input', f'meta nfproto ipv4 {proto} dport {local}', 'client_in')
    add('output', f'meta nfproto ipv4 {proto} sport {local}', 'client_out')
    for ip in sorted(ips, key=str):
        family = 'ip' if ip.version == 4 else 'ip6'
        add('output', f'{family} daddr {ip} {proto} dport {remote} {proto} sport != {local}', 'target_out')
        add('input', f'{family} saddr {ip} {proto} sport {remote} {proto} dport != {local}', 'target_in')
    return '\n'.join(lines) + '\n'


@contextmanager
def owned_table(source):
    # The kernel removes an owner table when this netlink socket closes, even on SIGKILL.
    lib = ctypes.CDLL('libnftables.so.1')
    lib.nft_ctx_new.argtypes = [ctypes.c_uint]
    lib.nft_ctx_new.restype = ctypes.c_void_p
    lib.nft_ctx_free.argtypes = [ctypes.c_void_p]
    lib.nft_ctx_free.restype = None
    lib.nft_run_cmd_from_buffer.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    lib.nft_run_cmd_from_buffer.restype = ctypes.c_int
    ctx = lib.nft_ctx_new(0)
    if not ctx:
        raise RuntimeError('无法初始化 nftables。')
    try:
        if lib.nft_run_cmd_from_buffer(ctx, source.encode('ascii')) != 0:
            raise RuntimeError('无法创建临时计数器，请检查 nftables、内核、cgroup v2 和服务权限。')
        yield
    finally:
        lib.nft_ctx_free(ctx)


def totals(records):
    values = {}
    for record in records:
        rule = record.get('rule', {})
        label = rule.get('comment')
        if label in LEGS:
            for expr in rule['expr']:
                if 'counter' in expr:
                    row = values.setdefault(label, {'packets': 0, 'bytes': 0})
                    for field in row:
                        row[field] += expr['counter'][field]
    if set(values) != set(LEGS):
        raise RuntimeError('临时计数器不完整，检测已中止。')
    return values


def read_counts(name):
    proc = subprocess.run(['nft', '-j', 'list', 'table', 'inet', name], capture_output=True, timeout=2, check=True)
    return totals(json.loads(proc.stdout)['nftables'])


def sample(job, emit):
    pid = int(job['pid'])
    process = Path('/proc') / str(pid)
    groups = (process / 'cgroup').read_text().splitlines()
    group = next((line[4:] for line in groups if line.startswith('0::/')), '')
    rule = job['rule']
    ips = addresses(rule['remote_host'])
    notes = []
    if rule['remote_host'] not in {str(ip) for ip in ips}:
        notes.append('按当前 DNS 地址统计，可能与已有连接不同。')
    for host in set(job['peers']):
        try:
            if not ips.intersection(addresses(host)):
                continue
        except RuntimeError:
            pass
        notes.append('其他规则可能共用目标，目标侧数字可能合并。')
        break
    name = 'rb_' + secrets.token_hex(8)
    source = table_source(name, group, rule, ips)
    with owned_table(source):
        start = last = time.monotonic()
        previous = {key: 0 for key in LEGS}
        for tick in range(DURATION + 1):
            time.sleep(max(0, start + tick - time.monotonic()))
            if not process.exists():
                raise RuntimeError('Realm 已停止或重启，请刷新后重新检测。')
            values = read_counts(name)
            now = time.monotonic()
            for key, count in values.items():
                count['bytes_per_second'] = round((count['bytes'] - previous[key]) / max(0.001, now-last)) if tick else 0
                previous[key] = count['bytes']
            emit({'status': 'running', 'elapsed': tick, 'duration': DURATION,
                  'counts': values, 'note': ''.join(notes)})
            last = now


def output(message):
    print(json.dumps(message), flush=True)


if __name__ == '__main__':
    signal.alarm(DURATION + 12)
    try:
        sample(json.load(sys.stdin), output)
    except RuntimeError as exc:
        output({'status': 'error', 'error': str(exc)})
    except (OSError, ValueError, KeyError, AttributeError, subprocess.SubprocessError):
        output({'status': 'error', 'error': '无法读取流量，请检查 nft、libnftables、cgroup v2 和 Realm 进程。'})
