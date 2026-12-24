#!/usr/bin/python3 -EB
"""Interactive installer and VPS maintenance menu for RelayBox Mini."""
from __future__ import annotations

import hashlib
import ctypes
import http.client
import ipaddress
import json
import os
import platform
import re
import shlex
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import shutil
from contextlib import closing, contextmanager
from pathlib import Path

import relaybox

SOURCE = Path(__file__).resolve().parent
BOOTSTRAP = "https://raw.githubusercontent.com/huohuoQWQ/relaybox-mini/main/install.sh"
REALM_VERSION = "v2.9.6"
DIGESTS = {
    "x86_64": "b9efc8ccbab5c9f0602ab5ba0a2e00311e7b773944533a8373c00811fb6a1a6b",
    "aarch64": "4b6c059df67a3161369df3133e5ea9e4bd266185c634ccc8990cd5bb8d271786",
}
PANEL = "relaybox-panel.service"
REALM = "relaybox-realm.service"
LAUNCHER = b'#!/bin/sh\nexec /usr/bin/python3 -EB /opt/relaybox-mini/manage.py "$@"\n'
ERRORS = (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError, tarfile.TarError)


def download(url, dest):
    subprocess.run(["curl", "-q", "-fsSL", "--proto", "=https", "--retry", "3", "--connect-timeout", "15",
                    "--max-time", "180", url, "-o", str(dest)], check=True)


def realm_binary():
    machine = platform.machine().lower()
    arch = {"amd64": "x86_64", "arm64": "aarch64"}.get(machine, machine)
    if arch not in DIGESTS:
        raise RuntimeError(f"不支持 {machine}，请选择 x86_64 或 aarch64 Linux。")
    name = f"realm-{arch}-unknown-linux-gnu.tar.gz"
    print(f"正在下载并校验 Realm {REALM_VERSION} ({arch})…", flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / name
        download(f"https://github.com/zhboner/realm/releases/download/{REALM_VERSION}/{name}", archive)
        with archive.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != DIGESTS[arch]:
                raise RuntimeError("Realm 下载包的 SHA-256 校验失败。")
        with tarfile.open(archive, "r:gz") as package:
            for item in package:
                if item.isfile() and Path(item.name).name == "realm":
                    with package.extractfile(item) as binary:
                        return binary.read()
    raise RuntimeError("下载包中缺少 Realm 程序。")


def atomic_write(path, data, mode):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".relaybox-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def systemctl(*args):
    subprocess.run(["systemctl", *args], check=True, timeout=100)


def service_state(unit):
    def query(cmd, allowed):
        result = subprocess.run(["systemctl", cmd, unit], text=True, capture_output=True, timeout=10)
        value = result.stdout.strip()
        if value not in allowed:
            raise RuntimeError(f"无法确认 {unit} {cmd} 状态，请检查 systemctl status {unit}。")
        return value
    return (query("is-active", ("active", "inactive", "failed")),
            query("is-enabled", ("enabled", "disabled")))


def verify_unit_paths(units):
    for unit in (PANEL, REALM):
        result = subprocess.run(["systemctl", "show", "-p", "FragmentPath", "-p", "LoadState", unit],
                                capture_output=True, text=True, timeout=10)
        info = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        if info.get("LoadState") == "not-found" and not (units / unit).exists():
            continue
        if result.returncode or info.get("FragmentPath") != str(units / unit):
            raise RuntimeError(f"无法核对 {unit} 的服务文件位置，请先检查 systemctl status {unit}。")


def wait_healthy(port):
    for _ in range(12):
        try:
            with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=2)) as client:
                client.request("GET", "/health")
                response = client.getresponse()
                if response.status == 200 and json.loads(response.read(1024)) == {"ok": True}:
                    if service_state(PANEL)[0] == "active":
                        return
        except (OSError, ValueError, http.client.HTTPException, RuntimeError):
            pass
        time.sleep(1)
    raise RuntimeError(f"面板端口 {port} 健康检查失败。请查看 journalctl -u relaybox-panel -n 100 --no-pager。")


def address(port):
    # An optional HTTPS drop-in can change both the public URL and the bind address.
    try:
        env = subprocess.check_output(["systemctl", "show", PANEL, "-p", "Environment", "--value"],
                                      text=True, timeout=5)
        settings = dict(item.split("=", 1) for item in shlex.split(env) if "=" in item)
        if settings.get("RELAYBOX_HOST") == "127.0.0.1":
            print(f"面板仅在本机监听 127.0.0.1:{port}，无需对外开放该端口。")
            if settings.get("RELAYBOX_HTTPS_HOST"):
                domain = relaybox.validate_host(settings["RELAYBOX_HTTPS_HOST"])
                print(f"面板地址 https://{domain}/")
            return
    except (OSError, ValueError, subprocess.SubprocessError):
        print("无法确认面板访问地址，请检查服务及反向代理设置。")
        return
    hosts = []
    try:
        for item in subprocess.check_output(["hostname", "-I"], text=True, timeout=5).split():
            ip = ipaddress.ip_address(item)
            if ip.version == 4 and not ip.is_loopback:
                hosts.append(str(ip))
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    for host in hosts or ["中转机IPv4"]:
        print(f"面板地址（本机网卡） http://{host}:{port}/")
    print(f"如有 NAT，请换用实际公网地址。云安全组和主机防火墙需允许管理员来源访问 TCP {port}。")
    print("HTTP 仅适用于可信网络。公网登录请配置 HTTPS，并限制原端口访问。")


def panel_domain(value):
    domain = relaybox.validate_host(value)
    if not re.fullmatch(r'[a-z0-9.-]+\.[a-z][a-z0-9-]*', domain) or len(domain.split('.')[-1]) < 2:
        raise ValueError('请输入完整的面板域名，不含协议、路径或端口。')
    return domain


def caddy_site(names):
    return (', '.join(names) + ' {\n\treverse_proxy 127.0.0.1:{$RELAYBOX_PORT}\n}\n').encode('ascii')


def caddy_panel_drop(domain):
    return ("[Unit]\nAfter=caddy.service\n\n[Service]\n"
            "Environment=RELAYBOX_HOST=127.0.0.1\n"
            "Environment=RELAYBOX_COOKIE_SECURE=1\n"
            "Environment=RELAYBOX_TRUST_PROXY=1\n"
            f"Environment=RELAYBOX_HTTPS_HOST={domain}\n"
            "ExecStartPost=-/usr/bin/systemctl --no-block reload caddy.service\n").encode('ascii')


def caddy_env_drop():
    return b'[Service]\nEnvironmentFile=/etc/relaybox/panel.env\n'


def install_caddy():
    """Install the distro Caddy package when a fresh VPS has no Caddy."""
    if shutil.which('caddy'):
        return False
    apt = shutil.which('apt-get')
    if not apt:
        raise RuntimeError('未找到 Caddy，也没有 apt-get。请先安装 Caddy 后重新选择 13。')
    print('未找到 Caddy，正在通过系统软件源安装…', flush=True)
    env = {**os.environ, 'DEBIAN_FRONTEND': 'noninteractive'}
    subprocess.run([apt, 'update'], check=True, timeout=300, env=env)
    subprocess.run([apt, 'install', '-y', '--no-install-recommends', 'caddy'], check=True,
                   timeout=300, env=env)
    if not shutil.which('caddy'):
        raise RuntimeError('Caddy 安装命令已完成，但找不到 caddy 程序。')
    return True


def ensure_traffic_dependencies():
    """Install the userspace pieces required by the live traffic monitor."""
    if platform.system() != "Linux":
        return
    def warn_cgroup():
        if not Path("/sys/fs/cgroup/cgroup.controllers").is_file():
            print("警告：当前 VPS 未检测到 cgroup v2，实时流量检测可能不可用。端口转发仍可正常运行。",
                  flush=True)
    try:
        if shutil.which("nft"):
            ctypes.CDLL("libnftables.so.1")
            warn_cgroup()
            return
    except OSError:
        pass
    apt = shutil.which("apt-get")
    if not apt:
        raise RuntimeError("实时流量检测需要 nftables 和 libnftables，未找到 apt-get，请先手动安装。")
    print("未找到 nftables，正在通过系统软件源安装实时流量检测依赖…", flush=True)
    env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
    subprocess.run([apt, "update"], check=True, timeout=300, env=env)
    subprocess.run([apt, "install", "-y", "--no-install-recommends", "nftables", "libnftables1"],
                   check=True, timeout=300, env=env)
    try:
        if not shutil.which("nft"):
            raise OSError("nft")
        ctypes.CDLL("libnftables.so.1")
    except OSError as exc:
        raise RuntimeError("nftables 安装后仍不可用，请检查系统软件源和内核。") from exc
    warn_cgroup()


def traffic_dependency_state():
    """Return the local prerequisites used by the live traffic monitor."""
    nft = bool(shutil.which("nft"))
    try:
        ctypes.CDLL("libnftables.so.1")
        lib = True
    except OSError:
        lib = False
    cgroup = Path("/sys/fs/cgroup/cgroup.controllers").is_file()
    return nft, lib, cgroup


def wait_https(domain, timeout=90):
    # Verify the local origin's certificate with the new SNI, including when DNS uses a proxy.
    deadline = time.monotonic() + timeout
    while True:
        proc = subprocess.run(['curl', '-q', '--noproxy', '*', '-fsS', '--max-time', '4',
                               '--resolve', f'{domain}:443:127.0.0.1', f'https://{domain}/health'],
                              capture_output=True, timeout=6)
        if proc.returncode == 0 and proc.stdout.strip() == b'{"ok": true}':
            return
        if time.monotonic() >= deadline:
            raise RuntimeError('新域名证书或 HTTPS 健康检查未通过，请检查 DNS、80/443 端口和 Caddy 日志。')
        time.sleep(2)


def require_tty():
    if not sys.stdin.isatty():
        raise RuntimeError("需要交互式终端，请登录 VPS 后执行。")


@contextmanager
def exclusive():
    import fcntl
    with open("/run/relaybox-mini.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("另一项维护操作正在进行，请稍后再试。") from exc
        yield


class Manager:
    def __init__(self, root=Path("/")):
        self.app = root / "opt/relaybox-mini"
        self.etc = root / "etc/relaybox"
        self.data = root / "var/lib/relaybox"
        self.bin = root / "usr/local/bin"
        self.units = root / "etc/systemd/system"
        self.backups = root / "root"
        self.env = self.etc / "panel.env"
        self.auth = self.etc / "password.json"
        self.config = self.etc / "realm.toml"
        self.db = self.data / "rules.db"
        self.realm = self.bin / "realm"
        self.command = self.bin / "relaybox"
        self.manifest = self.app / "installed.json"
        self.programs = [self.app / "relaybox.py", self.app / "manage.py", self.units / PANEL,
                         self.units / REALM, self.command, self.realm, self.app / "traffic.py"]
        self.settings = [self.env, self.auth, self.config, self.db]
        self.journals = [self.data / ("rules.db" + suffix) for suffix in ("-wal", "-shm", "-journal")]

    def layout(self):
        for directory in (self.app, self.etc, self.data, self.units, self.bin):
            if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
                raise RuntimeError(f"安装目录异常，请核对 {directory}。")
        for path in self.programs + self.settings + self.journals + [self.manifest]:
            if path.is_symlink() or (path.exists() and not path.is_file()):
                raise RuntimeError(f"拒绝操作符号链接或特殊文件 {path}。")
        if self.manifest.exists():
            expected = json.loads(self.manifest.read_text(encoding="utf-8"))
            if not isinstance(expected, dict):
                raise RuntimeError(f"安装清单损坏，请先核对 {self.manifest}。")
            for path in self.programs:
                # The first releases have no traffic worker. Never adopt an unknown file.
                if path.name == "traffic.py" and path.name not in expected and not path.exists():
                    continue
                if not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != expected.get(path.name):
                    raise RuntimeError(f"程序文件缺失或已被替换，请核对 {path}，未覆盖或删除。")
            return "installed"
        if not any(path.exists() for path in self.programs):
            if any(p.exists() for p in self.settings + self.journals):
                # A failed first startup may have created just an empty rules database.
                if self.db.exists() and not any(p.exists() for p in self.settings[:3] + self.journals):
                    with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as db:
                        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                        if (tables == {"rules", "applied_config", "sqlite_sequence"}
                                and not db.execute("SELECT 1 FROM rules LIMIT 1").fetchone()):
                            return "new"
                auth = relaybox.read_auth(self.auth) if self.auth.exists() else None
                if not (self.env.is_file() and self.db.is_file() and isinstance(auth, dict)
                        and {"salt", "hash", "secret"}.issubset(auth)):
                    raise RuntimeError("发现不完整或归属不明的配置和数据，请先核对并备份。")
            return "new"
        # Old releases predate the manifest. Only migrate the known unit layout.
        if (not self.command.exists() and not (self.app / "manage.py").exists()
                and not (self.app / "traffic.py").exists()
                and (self.app / "relaybox.py").is_file() and self.realm.is_file()
                and (self.units / PANEL).is_file() and (self.units / REALM).is_file()
                and "ExecStart=/usr/bin/python3 /opt/relaybox-mini/relaybox.py" in self.unit_lines(PANEL)
                and "ExecStart=/usr/local/bin/realm -c /etc/relaybox/realm.toml" in self.unit_lines(REALM)):
            return "legacy"
        raise RuntimeError("检测到其他 Realm 或同名程序、服务，无法确认归属，未覆盖或删除。")

    def unit_lines(self, unit):
        return (self.units / unit).read_text(encoding="utf-8").splitlines()

    def port(self):
        if self.env.exists():
            match = re.fullmatch(r"RELAYBOX_PORT=([0-9]{1,5})\n?", self.env.read_text(encoding="ascii"))
            if not match:
                raise ValueError(f"无法识别 {self.env}，应仅包含 RELAYBOX_PORT=端口号。")
            return relaybox.validate_port(match[1])
        if (self.units / PANEL).exists():
            for line in self.unit_lines(PANEL):
                if line.startswith("Environment=RELAYBOX_PORT="):
                    return relaybox.validate_port(line.rsplit("=", 1)[1])
        return 8765

    def check_port(self, port, *, running=None):
        if self.db.exists():
            with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as db:
                if db.execute("SELECT 1 FROM rules WHERE protocol='tcp' AND local_port=?", (port,)).fetchone():
                    raise ValueError(f"TCP {port} 与已有转发规则冲突，包括停用的规则。")
        # The last applied rules can differ from the current database.
        if self.config.exists():
            config = tomllib.loads(self.config.read_text(encoding="utf-8"))
            endpoints = config.get("endpoints", [])
            if not isinstance(endpoints, list):
                raise RuntimeError(f"{self.config} 中的 endpoints 格式无效。")
            for endpoint in endpoints:
                if (not isinstance(endpoint, dict) or not isinstance(endpoint.get("listen"), str)
                        or not isinstance(endpoint.get("network", {}), dict)):
                    raise RuntimeError(f"无法核对 {self.config} 中的监听地址，请先检查配置。")
                if (not endpoint.get("network", {}).get("no_tcp", False)
                        and endpoint["listen"].endswith(f":{port}")):
                    raise ValueError(f"TCP {port} 与已应用的 Realm 配置冲突。")
        if port != running:
            try:
                with socket.socket() as sock:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    sock.bind(("0.0.0.0", port))
                    sock.listen(1)
            except OSError as exc:
                raise ValueError(f"TCP {port} 已占用或不可用，请换一个端口。") from exc

    def ask_port(self, running):
        default = self.port()
        while True:
            value = input(f"面板 TCP 端口 [回车使用 {default}，输入 q 取消] ").strip()
            if value.lower() == "q":
                raise EOFError
            try:
                port = relaybox.validate_port(value or default)
                self.check_port(port, running=running)
                return port
            except (tomllib.TOMLDecodeError, UnicodeError):
                raise
            except ValueError as exc:
                print(exc)

    def deploy(self, files, port, previous, *, install):
        """Stop only the panel while changing files. Roll back on failure or Ctrl+C."""
        old_port = self.port()
        active, enabled = previous or ("inactive", "disabled")
        originals = {path: (path.read_bytes(), path.stat().st_mode & 0o777) if path.exists() else None
                     for path in files}
        changed = []
        try:
            if previous:
                systemctl("stop", PANEL)
            self.check_port(port)
            for path, (content, mode) in files.items():
                if originals[path] != (content, mode):
                    changed.append(path)
                    atomic_write(path, content, mode)
            if install:
                systemctl("daemon-reload")
                systemctl("enable", PANEL)
            systemctl("start", PANEL)
            wait_healthy(port)
            if not install and active != "active":
                systemctl("stop", PANEL)
        except (Exception, KeyboardInterrupt) as cause:
            problems = []

            def recover(fn, *args):
                try:
                    fn(*args)
                except Exception as exc:
                    problems.append(str(exc))

            if previous or self.manifest.exists():
                recover(systemctl, "stop", PANEL)
                if install and enabled == "disabled" and (self.units / PANEL).exists():
                    recover(systemctl, "disable", PANEL)
            for path in reversed(changed):
                if originals[path] is None:
                    recover(path.unlink, True)
                else:
                    recover(atomic_write, path, *originals[path])
            if install:
                recover(systemctl, "daemon-reload")
            if active == "active":
                recover(systemctl, "start", PANEL)
                recover(wait_healthy, old_port)
            detail = "恢复异常，请检查服务和文件。" + " / ".join(problems) if problems else "已恢复原文件和面板启停状态。"
            raise RuntimeError(f"部署失败或已取消。{cause} {detail}") from cause

    def install(self, *, upgrade=False):
        layout = self.layout()
        verify_unit_paths(self.units)
        if upgrade and layout == "new":
            raise RuntimeError("尚未安装，请选择 1 安装。")
        previous = service_state(PANEL) if layout != "new" else None
        if not self.auth.exists() or layout == "new":
            require_tty()
        running = self.port() if previous and previous[0] == "active" else None
        interactive = not upgrade and sys.stdin.isatty()
        print("RelayBox Mini 安装与配置" if interactive else "RelayBox Mini 升级")
        port = self.ask_port(running) if interactive else self.port()
        if not interactive:
            self.check_port(port, running=running)
        reset = not self.auth.exists()
        if interactive and not reset:
            reset = input("是否重新设置面板密码？[y/N，回车保留] ").strip().lower() in ("y", "yes")
        ensure_traffic_dependencies()
        files = {}
        if reset:
            with tempfile.TemporaryDirectory() as tmp:
                auth = Path(tmp) / "password.json"
                while True:
                    try:
                        relaybox.write_password(auth, relaybox.prompt_password())
                        break
                    except ValueError as exc:
                        print(exc, "请重试或按 Ctrl+C 取消。")
                files[self.auth] = (auth.read_bytes(), 0o600)
        else:
            print("保留现有面板密码。")
        binary = realm_binary()
        if layout == "legacy" and self.realm.read_bytes() != binary:
            raise RuntimeError("旧版使用的 Realm 与已校验的版本不一致，请先核实其归属。")
        for directory, mode in ((self.etc, 0o700), (self.data, 0o750), (self.app, 0o755), (self.bin, 0o755)):
            directory.mkdir(mode=mode, parents=True, exist_ok=True)
        files[self.env] = (f"RELAYBOX_PORT={port}\n".encode(), 0o600)
        files[self.realm] = (binary, 0o755)
        files[self.command] = (LAUNCHER, 0o755)
        for path in self.programs:
            if path not in files:
                files[path] = ((SOURCE / path.name).read_bytes(), 0o644)
        hashes = {path.name: hashlib.sha256(files[path][0]).hexdigest() for path in self.programs}
        files[self.manifest] = (json.dumps(hashes, indent=2).encode(), 0o600)
        self.deploy(files, port, previous, install=True)
        print(f"面板已启用，本机 TCP {port} 健康检查通过。输入 relaybox 打开管理菜单。")
        address(port)
        print("已保留规则，未主动重启 Realm。请核对规则后在维护时段应用并验证转发。"
              if self.db.exists() and (previous or self.config.exists()) else "添加规则后请点击「应用到 Realm」。")

    def change_port(self):
        previous = service_state(PANEL)
        old = self.port()
        port = self.ask_port(old if previous[0] == "active" else None)
        if old == port:
            print("端口未更改。")
            return
        self.deploy({self.env: (f"RELAYBOX_PORT={port}\n".encode(), 0o600)}, port, previous, install=False)
        print(f"面板端口已从 {old} 改为 {port}，健康检查通过。请核对访问地址及反向代理设置。")
        if previous[0] != "active":
            print("面板已恢复停止状态，选择 6 启动。")
        address(port)

    def change_domain(self):
        site = self.etc.parent / 'caddy/Caddyfile'
        drop = self.units / (PANEL + '.d') / 'https.conf'
        port_env = self.units / 'caddy.service.d/relaybox.conf'
        present = [path.exists() for path in (site, drop, port_env)]
        if not any(present):
            return self.setup_https(site, drop, port_env)
        if not all(present):
            raise RuntimeError('HTTPS 配置不完整，未修改。请核对 /etc/caddy/Caddyfile、'
                               '/etc/systemd/system/caddy.service.d/relaybox.conf 和 '
                               '/etc/systemd/system/relaybox-panel.service.d/https.conf。')
        for path in (site, drop, port_env):
            if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
                raise RuntimeError('仅支持说明书中的独立 Caddy 面板配置，请先核对 HTTPS 设置。')
        before, settings = site.read_bytes(), drop.read_bytes()
        prefix = 'Environment=RELAYBOX_HTTPS_HOST='
        hosts = [line[len(prefix):] for line in settings.decode().splitlines() if line.startswith(prefix)]
        if len(hosts) != 1 or port_env.read_text().split() != ['[Service]', 'EnvironmentFile=/etc/relaybox/panel.env']:
            raise RuntimeError('无法识别面板域名或 Caddy 端口设置，未修改。')
        old = panel_domain(hosts[0])
        if (old != hosts[0] or before.split() != caddy_site([old]).split()
                or len(before.strip().splitlines()) != 3):
            raise RuntimeError('检测到多站点或自定义 Caddyfile，请手动更新对应站点，未覆盖。')
        print(f'当前面板 https://{old}/  请先将新域名解析到本机，保留旧域名解析。')
        value = input('新域名（仅填写域名，回车取消） ').strip()
        if not value:
            return
        new = panel_domain(value)
        if new == old:
            print('域名未变更。')
            return
        if not socket.getaddrinfo(new, 443, type=socket.SOCK_STREAM):
            raise RuntimeError('新域名尚未解析。')
        port = self.port()
        wait_healthy(port)
        if service_state('caddy.service')[0] != 'active':
            raise RuntimeError('请先确认 Caddy 正在运行。')
        print(f'正在同时启用新旧域名，等待 https://{new}/ 的证书和健康检查。')
        changed = []
        committed = False
        try:
            # Stage both names in memory. Keep the original files until the new URL is verified.
            subprocess.run(['caddy', 'reload', '--config', '/dev/stdin', '--adapter', 'caddyfile'],
                           input=caddy_site([old, new]), timeout=25, check=True,
                           env={**os.environ, 'RELAYBOX_PORT': str(port)})
            wait_https(new)
            print(f'请用浏览器打开 https://{new}/ 确认登录页。切换后旧域名将停止提供面板。')
            if input('新地址可以打开并切换？[y/N] ').strip().lower() not in ('y', 'yes'):
                print('已取消切换。')
                return
            if site.read_bytes() != before or drop.read_bytes() != settings:
                raise RuntimeError('期间配置已被其他程序修改，未覆盖。')
            for path, original, data in [(site, before, caddy_site([new])),
                                         (drop, settings, settings.replace((prefix+old).encode(), (prefix+new).encode()))]:
                mode = path.stat().st_mode & 0o777
                atomic_write(path, data, mode)
                changed.append((path, original, mode))
            systemctl('daemon-reload')
            systemctl('reload', 'caddy.service')
            wait_https(new, timeout=12)
            committed = True
        finally:
            if not committed:
                for path, original, mode in reversed(changed):
                    atomic_write(path, original, mode)
                if changed:
                    systemctl('daemon-reload')
                systemctl('reload', 'caddy.service')
                print('已重新加载原有站点，请核对原面板地址。')
        print(f'面板地址已更新为 https://{new}/  请用原密码登录。转发规则保持不变。')

    def setup_https(self, site, drop, port_env):
        """Create the documented single-site Caddy setup on a fresh VPS.

        This path is deliberately limited to a VPS with no existing Caddy
        configuration. It avoids replacing an unknown website or proxy setup.
        """
        if any(path.is_symlink() or path.parent.is_symlink() for path in (site, drop, port_env)):
            raise RuntimeError('HTTPS 配置路径包含符号链接，未修改。')
        if site.exists() or drop.exists() or port_env.exists():
            raise RuntimeError('检测到已有 Caddy 或 HTTPS 文件，未覆盖。请按说明书手动核对后再操作。')
        print('当前 VPS 尚未配置独立 Caddy HTTPS。此步骤会创建面板专用站点，不会覆盖已有网站配置。')
        print('请先把域名 A/AAAA 记录指向本机，并确保 TCP 80、443 可从公网访问。')
        value = input('面板域名（仅填写域名，回车取消） ').strip()
        if not value:
            return
        domain = panel_domain(value)
        try:
            socket.getaddrinfo(domain, 443, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise RuntimeError('域名尚未解析到可用地址，请先配置 DNS。') from exc
        install_caddy()
        port = self.port()
        wait_healthy(port)
        previous_panel = service_state(PANEL)
        previous_caddy = service_state('caddy.service')
        originals = {path: None for path in (site, drop, port_env)}
        changed = []
        try:
            site.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            drop.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            port_env.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            for path, data, mode in ((site, caddy_site([domain]), 0o644),
                                     (drop, caddy_panel_drop(domain), 0o644),
                                     (port_env, caddy_env_drop(), 0o644)):
                atomic_write(path, data, mode)
                changed.append(path)
            systemctl('daemon-reload')
            if previous_caddy[0] == 'active':
                systemctl('reload', 'caddy.service')
            else:
                systemctl('enable', 'caddy.service')
                systemctl('start', 'caddy.service')
            systemctl('restart', PANEL)
            wait_healthy(port)
            wait_https(domain)
            print(f'HTTPS 面板已配置为 https://{domain}/  请用浏览器确认登录页。')
            print('确认成功后可按需关闭云安全组中的面板原始端口。')
        except (Exception, KeyboardInterrupt) as cause:
            problems = []
            for path in reversed(changed):
                try:
                    path.unlink(missing_ok=True)
                except Exception as exc:
                    problems.append(str(exc))
            try:
                systemctl('daemon-reload')
            except Exception as exc:
                problems.append(str(exc))
            try:
                systemctl('restart', PANEL) if previous_panel[0] == 'active' else systemctl('stop', PANEL)
                wait_healthy(port) if previous_panel[0] == 'active' else None
            except Exception as exc:
                problems.append(str(exc))
            try:
                if previous_caddy[0] == 'active':
                    systemctl('reload', 'caddy.service')
                else:
                    systemctl('stop', 'caddy.service')
                    systemctl('disable', 'caddy.service')
            except Exception as exc:
                problems.append(str(exc))
            detail = '恢复异常，请检查面板和 Caddy 状态。' + ' / '.join(problems) if problems else '已清理新建的 HTTPS 配置。'
            raise RuntimeError(f'HTTPS 配置失败。{cause} {detail}') from cause

    def backup(self):
        active = service_state(PANEL)[0] == "active"
        if not self.auth.exists() or not self.db.exists() or not self.env.exists():
            raise RuntimeError("配置或数据库不完整，请先核对安装。")
        if active:
            systemctl("stop", PANEL)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                snapshot = Path(tmp) / "rules.db"
                with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as src, \
                        closing(sqlite3.connect(snapshot)) as dst:
                    src.backup(dst)
                fd, name = tempfile.mkstemp(dir=self.backups, prefix=time.strftime("relaybox-%Y%m%d-%H%M%S-"),
                                            suffix=".tar.gz")
                os.close(fd)
                try:
                    with tarfile.open(name, "w:gz") as tar:
                        for path in (self.env, self.auth, self.config):
                            if path.exists():
                                tar.add(path, arcname=f"etc/relaybox/{path.name}")
                        tar.add(snapshot, arcname="var/lib/relaybox/rules.db")
                except (Exception, KeyboardInterrupt):
                    Path(name).unlink(missing_ok=True)
                    raise
                print(f"备份已保存到 {name}，含登录凭据，请妥善保管。")
                return Path(name)
        finally:
            if active:
                systemctl("start", PANEL)
                wait_healthy(self.port())

    def uninstall(self, purge):
        print("将停止面板和 Realm，中断这台服务器上由 RelayBox 管理的转发。")
        print("将永久删除面板端口、密码、转发规则和应用配置。已有备份保留。" if purge else
              "保留面板端口、密码、转发规则和应用配置，便于重装。")
        keyword = "DELETE" if purge else "UNINSTALL"
        if input(f"输入 {keyword} 确认，其他输入取消 ").strip() != keyword:
            print("已取消。")
            return False
        if self.layout() != "installed":
            raise RuntimeError("安装信息不完整，无法安全卸载。")
        verify_unit_paths(self.units)
        for unit in (PANEL, REALM):
            systemctl("stop", unit)
            systemctl("disable", unit)
            if service_state(unit) != ("inactive", "disabled"):
                raise RuntimeError(f"{unit} 未完全停止并禁用，保留文件供检查。")
        for path in self.programs + [self.manifest]:
            path.unlink(missing_ok=path.name == "traffic.py")
        if purge:
            for path in self.settings + self.journals:
                path.unlink(missing_ok=True)
        for path in ([self.app, self.etc, self.data] if purge else [self.app]):
            if path.is_dir() and not any(path.iterdir()):
                path.rmdir()
        systemctl("daemon-reload")
        print("卸载完成。请按需关闭云安全组和主机防火墙中不再使用的端口。")
        if not purge:
            print(f"重装命令  curl -fsSL {BOOTSTRAP} | bash")
        return True

    def status(self):
        for unit in (PANEL, REALM):
            state, boot = service_state(unit)
            print(f"{unit}  运行状态 {state}  开机自启 {boot}")
        nft, lib, cgroup = traffic_dependency_state()
        print(f"实时检测依赖  nft={'正常' if nft else '缺少'}  libnftables={'正常' if lib else '缺少'}  "
              f"cgroup v2={'正常' if cgroup else '缺少'}")
        address(self.port())

    def operate(self, choice):
        if choice in ("1", "2"):
            action = "install" if choice == "1" else "upgrade"
            if SOURCE == self.app:
                # Start a fresh installer so updates also replace the installer logic.
                with tempfile.TemporaryDirectory() as tmp:
                    script = Path(tmp) / "install.sh"
                    download(BOOTSTRAP, script)
                    subprocess.run(["bash", str(script), action], check=True)
            else:
                with exclusive():
                    self.install(upgrade=action == "upgrade")
            return True
        with exclusive():
            if self.layout() != "installed":
                raise RuntimeError("请先选择 1 安装，旧版可选择 2 升级。")
            if choice == "3":
                self.status()
            elif choice == "4":
                self.change_port()
            elif choice == "5":
                relaybox.write_password(self.auth, relaybox.prompt_password())
                print("面板密码已更新，原会话已失效。请用新密码登录。")
            elif choice in ("6", "7", "8"):
                systemctl({"6": "start", "7": "stop", "8": "restart"}[choice], PANEL)
                if choice != "7":
                    wait_healthy(self.port())
                self.status()
            elif choice == "9":
                subprocess.run(["journalctl", "-u", PANEL, "-u", REALM, "-n", "100", "--no-pager"], check=True)
            elif choice == "13":
                self.change_domain()
            elif choice == "10":
                self.backup()
            elif choice in ("11", "12"):
                return self.uninstall(purge=choice == "12")
        return False

    def menu(self):
        require_tty()
        while True:
            print("""
========== RelayBox Mini · VPS 管理 ==========
 1  安装或重新配置         2  在线升级（保留设置）
 3  运行状态和面板地址     4  修改面板端口
 5  重设面板密码           6  启动面板
 7  停止面板               8  重启面板
 9  查看最近日志          10  备份配置和规则
11  卸载并保留数据        12  彻底卸载并清除数据
13  更换 HTTPS 面板域名     0  退出""")
            choice = input("输入编号并回车 ").strip()
            if choice == "0":
                return
            if choice not in {str(i) for i in range(1, 14)}:
                print("请输入 0 至 13 的编号。")
                continue
            try:
                if self.operate(choice):
                    return
            except ERRORS as exc:
                print(f"操作失败。{exc}", file=sys.stderr)
            except (EOFError, KeyboardInterrupt):
                print("操作已取消。")


def main():
    if os.geteuid() != 0:
        raise RuntimeError("请使用 root 运行，或执行 sudo relaybox。")
    manager = Manager()
    action = sys.argv[1:] or ["menu"]
    if action == ["menu"]:
        manager.menu()
    elif action in (["install"], ["upgrade"]) and SOURCE != manager.app:
        with exclusive():
            manager.install(upgrade=action == ["upgrade"])
    else:
        raise ValueError("输入 relaybox 打开管理菜单。")


if __name__ == "__main__":
    try:
        main()
    except (EOFError, KeyboardInterrupt):
        sys.exit("操作已取消。")
    except ERRORS as error:
        sys.exit(f"操作失败。{error}")
