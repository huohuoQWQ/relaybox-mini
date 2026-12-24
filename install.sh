#!/usr/bin/env bash
set -Eeuo pipefail

# Keep the whole bootstrap in one function so a piped download needs its last line.
bootstrap() {
  local action=${1:-install} source_dir= path=${BASH_SOURCE[0]:-} tool
  if (( EUID != 0 )); then
    echo '请用 root 运行，普通账户可将安装命令末尾改为 | sudo bash。' >&2
    return 1
  fi
  case "$action" in
    install|upgrade|menu) ;;
    *) echo '用法：bash install.sh [install|upgrade|menu]' >&2; return 1 ;;
  esac
  if [[ ! -d /run/systemd/system ]] || ! command -v systemctl >/dev/null; then
    echo '需要运行 systemd 的 Linux VPS。' >&2
    return 1
  fi
  local -a missing_packages=()
  command -v curl >/dev/null || missing_packages+=(curl)
  command -v tar >/dev/null || missing_packages+=(tar)
  command -v mktemp >/dev/null || missing_packages+=(coreutils)
  [[ -s /etc/ssl/certs/ca-certificates.crt ]] || missing_packages+=(ca-certificates)
  [[ -x /usr/bin/python3 ]] || missing_packages+=(python3)
  if ((${#missing_packages[@]})); then
    if ! command -v apt-get >/dev/null; then
      echo "缺少依赖 ${missing_packages[*]}，且未找到 apt-get，请先手动安装。" >&2
      return 1
    fi
    echo "正在通过系统软件源安装缺少的安装依赖：${missing_packages[*]} …"
    local apt_env=(env DEBIAN_FRONTEND=noninteractive)
    "${apt_env[@]}" apt-get update
    "${apt_env[@]}" apt-get install -y --no-install-recommends "${missing_packages[@]}"
  fi
  if [[ ! -x /usr/bin/python3 ]] || ! /usr/bin/python3 -I -c 'import sys; sys.exit(sys.version_info < (3,11))'; then
    echo '需要 /usr/bin/python3 版本 3.11 或更高。' >&2
    return 1
  fi
  /usr/bin/python3 -I -c 'import sqlite3, tomllib, hashlib, tarfile, fcntl; from hashlib import pbkdf2_hmac'
  for tool in curl tar mktemp; do
    command -v "$tool" >/dev/null || { echo "请先安装 $tool。" >&2; return 1; }
  done
  if [[ -n "$path" && -f "$path" ]]; then
    source_dir=$(cd -- "$(dirname -- "$path")" && pwd -P)
  fi
  if [[ -z "$source_dir" || ! -f "$source_dir/manage.py" ]]; then
    tmp_dir=$(mktemp -d)
    trap 'rm -rf -- "$tmp_dir"' EXIT
    echo '正在从 GitHub 下载 RelayBox Mini…'
    curl -q -fsSL --proto '=https' --retry 3 --connect-timeout 15 --max-time 180 \
      https://codeload.github.com/huohuoQWQ/relaybox-mini/tar.gz/refs/heads/main -o "$tmp_dir/source.tar.gz"
    tar -xzf "$tmp_dir/source.tar.gz" -C "$tmp_dir" --no-same-owner
    source_dir="$tmp_dir/relaybox-mini-main"
  fi
  for file in manage.py relaybox.py traffic.py relaybox-panel.service relaybox-realm.service; do
    [[ -f "$source_dir/$file" ]] || { echo "安装包缺少 $file。" >&2; return 1; }
  done
  # The shell can be reading its program from stdin. Keep all prompts on the VPS terminal.
  if ( : </dev/tty ) 2>/dev/null; then
    /usr/bin/python3 -EB "$source_dir/manage.py" "$action" </dev/tty
  else
    /usr/bin/python3 -EB "$source_dir/manage.py" "$action" </dev/null
  fi
}
bootstrap "$@"
