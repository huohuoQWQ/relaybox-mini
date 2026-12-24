# RelayBox Mini

轻量的 TCP / UDP 端口转发面板。

```text
客户端 → 中转 VPS（Realm）→ 目标 VPS
                 ↑
             浏览器面板
```

中转机和目标机可以位于不同国家或地区。面板只负责管理转发规则，不提供订阅、用户、鉴权或计费功能。

## 一键安装

在中转 VPS 的 root 终端执行。无需上传安装包，也无需建立 SSH 隧道。

```bash
curl -fsSL https://raw.githubusercontent.com/huohuoQWQ/relaybox-mini/main/install.sh | bash
```

安装时可以设置面板端口和密码。安装器会检查运行环境，并在 Debian / Ubuntu 等带有 `apt-get` 的系统中自动补齐缺少的基础工具、`nftables` 和 `libnftables`。安装器不会修改云安全组或主机防火墙。

支持运行 systemd 的 Linux，CPU 架构为 x86_64 / amd64 或 aarch64 / arm64，Python 版本至少为 3.11。

## 浏览器访问

安装完成后，终端会显示面板地址。面板可以直接通过 HTTP 打开，例如 `http://服务器IP:面板端口/`。

公网使用建议配置 HTTPS。安装后运行 `relaybox`，选择 `13`，输入已经解析到本机的域名。空白 VPS 会自动安装 Caddy 并申请证书。已有网站或自定义 Caddy 配置会先停止操作，避免覆盖其他站点。

## 添加转发

1. 在浏览器打开面板并登录。
2. 填写规则名称、TCP 或 UDP、入口端口、目标地址和目标端口。
3. 保存规则后点击「测试连通性」检查 TCP 目标。
4. 点击「应用到 Realm」使启用的规则开始监听。
5. 在客户端连接中转机的入口地址和端口，并确认云安全组、主机防火墙和目标服务都允许对应协议。

UDP 实时检测需要真实客户端在 30 秒内收发数据。检测会显示客户端入口、目标出口、目标回包和客户端回包四个方向的包数与字节数。该功能依赖 Linux cgroup v2、nftables 和 libnftables。缺少 nftables 时，安装器会自动安装。转发本身不依赖实时检测。

## VPS 菜单

```bash
relaybox
```

| 编号 | 功能 |
|---:|---|
| 1 | 安装或重新配置 |
| 2 | 从 GitHub 在线升级 |
| 3 | 查看服务状态和面板地址 |
| 4 | 修改面板端口 |
| 5 | 重设面板密码 |
| 6 / 7 / 8 | 启动、停止、重启面板 |
| 9 | 查看面板和 Realm 日志 |
| 10 | 备份设置、规则和配置 |
| 11 | 卸载程序并保留数据 |
| 12 | 卸载程序并清除数据 |
| 13 | 配置或更换 HTTPS 域名 |
| 0 | 退出 |

也可以先打开菜单再安装：

```bash
curl -fsSL https://raw.githubusercontent.com/huohuoQWQ/relaybox-mini/main/install.sh | bash -s -- menu
```

## 升级和卸载

再次执行一键安装命令或选择菜单 `2` 会从 GitHub 更新程序，保留端口、密码、规则和已应用配置。升级不会主动重启 Realm。

菜单 `11` 会停止服务并删除程序，保留配置和规则。菜单 `12` 会额外清除登录凭据、数据库和 Realm 配置。两种卸载都会中断转发。

## 本地验证

```bash
python -B -m unittest discover -s tests -v
python -B 检查附录/复核用例.py -v
```

详细的 HTTPS、端口放行、UDP 测试、备份恢复和故障排查步骤见 [使用说明书](使用说明书.md)。

Realm 是独立下载的第三方程序，项目地址见 [Realm](https://github.com/zhboner/realm)。
