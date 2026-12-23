#!/usr/bin/env bash
set -Eeuo pipefail

REPOSITORY=huohuoQWQ/relaybox-mini
BRANCH=main
APP_DIR=/opt/relaybox-mini
ETC_DIR=/etc/relaybox
DATA_DIR=/var/lib/relaybox
PYTHON=/usr/bin/python3
REALM_BIN=/usr/local/bin/realm
REALM_UNIT=/etc/systemd/system/relaybox-realm.service
PANEL_UNIT=/etc/systemd/system/relaybox-panel.service
REALM_VERSION=v2.9.6
REALM_BASE="https://github.com/zhboner/realm/releases/download/${REALM_VERSION}"
TMP_DIR=
cleanup() { [[ -z "$TMP_DIR" ]] || rm -rf -- "$TMP_DIR"; }
trap cleanup EXIT

if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
  echo "请使用 root 运行，例如 curl ... | sudo bash" >&2
  exit 1
fi
if ! command -v systemctl >/dev/null 2>&1 || [[ ! -d /run/systemd/system ]]; then
  echo "此版本需要正在运行的 systemd，建议使用 Debian 12/13 或 Ubuntu 24.04。" >&2
  exit 1
fi
if [[ ! -x "$PYTHON" ]]; then
  echo "面板需要可执行的 $PYTHON，版本 3.11 或更高。" >&2
  exit 1
fi
"$PYTHON" - <<'PY'
import sys
if sys.version_info < (3, 11):
    raise SystemExit("面板服务要求 /usr/bin/python3 版本为 3.11 或更高。")
import sqlite3, tomllib, hashlib, os
if not hasattr(os, "fchmod") or not hasattr(hashlib, "pbkdf2_hmac"):
    raise SystemExit("系统 Python 缺少面板需要的标准库功能。")
PY

for tool in curl sha256sum tar find install mktemp grep; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "缺少 $tool，请先通过系统包管理器安装。" >&2
    exit 1
  fi
done

# A piped Bash script owns stdin. Read secrets only from the controlling terminal.
AUTH_FILE="$ETC_DIR/password.json"
if [[ ! -e "$AUTH_FILE" ]] && ! ( : </dev/tty ) 2>/dev/null; then
  echo "首次安装需要交互式终端来设置面板密码。请登录 VPS 后重新运行命令。" >&2
  exit 1
fi

# A pipe install has no adjacent project files. Download the source archive
# from the same public repository so the user does not need to upload a ZIP.
SOURCE_DIR=
script_path=${BASH_SOURCE[0]:-}
if [[ -n "$script_path" && -f "$script_path" ]]; then
  candidate_dir=$(cd -- "$(dirname -- "$script_path")" && pwd -P)
  if [[ -r "$candidate_dir/relaybox.py" && -r "$candidate_dir/relaybox-panel.service" && -r "$candidate_dir/relaybox-realm.service" ]]; then
    SOURCE_DIR=$candidate_dir
  fi
fi
if [[ -z "$SOURCE_DIR" ]]; then
  TMP_DIR=$(mktemp -d)
  SOURCE_ARCHIVE="$TMP_DIR/source.tar.gz"
  echo "从 GitHub 下载 ${REPOSITORY} (${BRANCH})…"
  curl --fail --location --retry 3 --connect-timeout 15 --max-time 180 \
    "https://codeload.github.com/${REPOSITORY}/tar.gz/refs/heads/${BRANCH}" \
    -o "$SOURCE_ARCHIVE"
  tar -xzf "$SOURCE_ARCHIVE" -C "$TMP_DIR"
  SOURCE_DIR="$TMP_DIR/relaybox-mini-${BRANCH}"
  if [[ ! -r "$SOURCE_DIR/relaybox.py" || ! -r "$SOURCE_DIR/relaybox-panel.service" || ! -r "$SOURCE_DIR/relaybox-realm.service" ]]; then
    echo "GitHub 源码包结构不完整，停止安装。" >&2
    exit 1
  fi
fi

mode=首次安装
if [[ -f "$APP_DIR/relaybox.py" && -f "$PANEL_UNIT" && -f "$REALM_UNIT" ]] &&
   grep -Fqx 'ExecStart=/usr/bin/python3 /opt/relaybox-mini/relaybox.py' "$PANEL_UNIT" &&
   grep -Fqx 'ExecStart=/usr/local/bin/realm -c /etc/relaybox/realm.toml' "$REALM_UNIT"; then
  mode=升级
elif [[ -e "$REALM_BIN" || -e "$PANEL_UNIT" || -e "$REALM_UNIT" || -e "$APP_DIR/relaybox.py" ]]; then
  echo "检测到现有 Realm 程序或同名服务，无法确认归属。请先核实已有安装，未覆盖任何文件。" >&2
  exit 1
fi
echo "RelayBox Mini $mode"

case "$(uname -m)" in
  x86_64|amd64)
    ARCHIVE=realm-x86_64-unknown-linux-gnu.tar.gz
    EXPECTED_SHA256=b9efc8ccbab5c9f0602ab5ba0a2e00311e7b773944533a8373c00811fb6a1a6b
    ;;
  aarch64|arm64)
    ARCHIVE=realm-aarch64-unknown-linux-gnu.tar.gz
    EXPECTED_SHA256=4b6c059df67a3161369df3133e5ea9e4bd266185c634ccc8990cd5bb8d271786
    ;;
  *)
    echo "暂支持 x86_64 和 aarch64 Linux，检测到 $(uname -m)。" >&2
    exit 1
    ;;
esac

if [[ -z "$TMP_DIR" ]]; then TMP_DIR=$(mktemp -d); fi
echo "下载 Realm ${REALM_VERSION} (${ARCHIVE})…"
curl --fail --location --retry 3 --connect-timeout 15 --max-time 180 \
  "${REALM_BASE}/${ARCHIVE}" -o "${TMP_DIR}/${ARCHIVE}"
printf '%s  %s\n' "$EXPECTED_SHA256" "${TMP_DIR}/${ARCHIVE}" | sha256sum --check --status || {
  echo "Realm 文件校验失败，停止安装。" >&2
  exit 1
}
mkdir -p "${TMP_DIR}/realm"
tar -xzf "${TMP_DIR}/${ARCHIVE}" -C "${TMP_DIR}/realm"
realm_bin=$(find "${TMP_DIR}/realm" -type f -name realm -print -quit)
if [[ -z "$realm_bin" ]]; then
  echo "压缩包内未找到 Realm 可执行文件。" >&2
  exit 1
fi

install -d -m 0700 "$ETC_DIR"
if [[ ! -e "$AUTH_FILE" ]]; then
  echo "请为面板设置至少 12 个字符的密码。输入内容不会显示，也不会写入明文密码文件。"
  RELAYBOX_AUTH_FILE="$AUTH_FILE" "$PYTHON" -B "$SOURCE_DIR/relaybox.py" --init-password </dev/tty
else
  echo "保留现有面板密码。"
fi

install -d -m 0755 "$APP_DIR"
install -d -m 0750 "$DATA_DIR"
install -m 0755 "$realm_bin" "$REALM_BIN"
install -m 0644 "$SOURCE_DIR/relaybox.py" "${APP_DIR}/relaybox.py"
install -m 0644 "$SOURCE_DIR/relaybox-realm.service" "$REALM_UNIT"
install -m 0644 "$SOURCE_DIR/relaybox-panel.service" "$PANEL_UNIT"

systemctl daemon-reload
systemctl enable relaybox-panel.service
systemctl restart relaybox-panel.service
healthy=0
for attempt in {1..12}; do
  if systemctl is-active --quiet relaybox-panel.service &&
     curl --noproxy '*' --max-time 2 -fsS http://127.0.0.1:8765/health 2>/dev/null |
       "$PYTHON" -c 'import json, sys; sys.exit(json.load(sys.stdin).get("ok") is not True)' 2>/dev/null; then
    healthy=1
    break
  fi
  sleep 1
done
if [[ "$healthy" != 1 ]]; then
  echo "面板健康检查失败。请检查 8765 端口和 journalctl -u relaybox-panel -n 100 --no-pager。" >&2
  exit 1
fi

echo
echo "${mode}完成。面板已通过服务器本机 127.0.0.1:8765 健康检查。"
echo "默认浏览器地址 http://你的VPS公网IP:8765 ，请核对实际监听设置。"
echo "请在云安全组和服务器防火墙中放行 TCP 8765，并设置来源 IP 限制。"
echo "HTTP 会明文传输密码和会话，仅限可信网络使用。公网登录前请配置 HTTPS。"
state=$(systemctl is-active relaybox-realm.service 2>/dev/null || true)
boot=$(systemctl is-enabled relaybox-realm.service 2>/dev/null || true)
echo "Realm 当前状态 ${state:-未知}，开机自启 ${boot:-未知}。"
if [[ "$mode" == 升级 ]]; then
  echo "升级保留已有规则与密码，未主动重启 Realm。请在维护窗口核对规则，再点「强制重新应用」切换到新程序。"
else
  echo "请添加规则并点击「应用到 Realm」，然后验证业务收发。"
fi
