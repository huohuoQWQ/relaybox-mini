# RelayBox Mini

一个给单台海外入口 VPS 使用的极简端口转发面板。它由小型 Python 网页管理程序和官方 Realm 转发程序组成。面板仅用来保存 TCP/UDP 转发规则并应用 Realm 配置，不管理 XBoard 用户、订阅、套餐或计费。

## 适用架构

```text
用户客户端 → 美国入口机（RelayBox Mini + Realm）→ 海外落地机（Xboard-Node）
XBoard 继续处理节点、用户、订阅和流量计费
```

- VLESS + REALITY 常规 TCP 入站使用 TCP 转发。
- Hysteria2 使用 UDP 转发。
- 面板将 TCP 与 UDP 分开绑定，允许同一数字端口同时存在一条 TCP 规则和一条 UDP 规则。
- 一条规则可以供所有使用对应 XBoard 节点的用户连接，不需要按用户逐个添加。

这个小工具没有复用 FLVX 的代码或前端。转发使用 Realm，面板只保留规则管理、登录和 systemd 应用功能。Realm 配置格式遵循项目文档中的 `[[endpoints]]` 与 endpoint 级网络设置。

## 功能范围

- 新增、编辑、删除 TCP / UDP 端口转发。
- 启用或停用规则。
- 通过 Realm 应用按钮生成并应用配置，检查服务状态及 Linux 上的入口监听。
- 应用失败时恢复原配置、运行状态和开机自启，并报告恢复异常。
- 显示数据库规则和磁盘应用状态，可刷新状态或强制重新应用。
- SQLite 保存规则，面板登录使用 PBKDF2 密码摘要、签名会话和 CSRF 检查。
- 管理面板默认监听 `0.0.0.0:8765`，可从浏览器直接访问 VPS 公网地址。
- 安装时用 SHA-256 校验固定版本的 Realm 官方 Linux 发布包，支持 x86_64 与 aarch64。

暂不包含用户或流量管理、订阅生成、节点 Agent、负载均衡、端口范围、Hysteria2 端口跳跃和面板内流量图。Realm 服务状态显示运行状态，不代表线路压测通过。

## 安装

[查看中文使用说明书](使用说明书.md) · [查看检查报告](代码检查报告.md)

支持使用 systemd 的 Linux，架构为 x86_64/amd64 或 aarch64/arm64。安装器要求 `/usr/bin/python3` 为 Python 3.11 或更高版本，并检查所需标准库，以及 curl、tar 和 sha256sum。无须 Docker。

在 VPS 的交互式 root 终端运行下方命令即可从 GitHub 安装，无需上传或解压 ZIP。

```bash
curl -fsSL https://raw.githubusercontent.com/huohuoQWQ/relaybox-mini/main/install.sh | bash
```

如果当前是普通账户，可使用 `curl -fsSL https://raw.githubusercontent.com/huohuoQWQ/relaybox-mini/main/install.sh | sudo bash`。安装脚本会从 GitHub 下载项目源码和经过 SHA-256 校验的 Realm 程序，启用面板服务。首次安装会在终端中要求输入并确认至少 12 个字符的面板密码，输入不会显示，也不会保存为明文文件。升级时会保留现有密码、规则和 Realm 配置。若检测到无法确认归属的同名程序或服务，脚本会停止且不覆盖现有文件。

## 直接打开管理面板

安装前在云安全组和主机防火墙中把面板 TCP 8765 的来源限制为管理员公网 IP。安装后将下方地址中的主机替换为 VPS 公网 IPv4，在浏览器打开。

```text
http://你的VPS公网IP:8765
```

**公网登录前请配置 HTTPS。** 面板以 root 身份运行。内置 HTTP 会明文传输密码和会话，限制来源 IP 也无法加密流量。HTTP 地址仅适合在可信网络内直接访问。使用 HTTPS 反向代理时，请限制对原始 8765 端口的访问。

修改面板密码：

```bash
/usr/bin/python3 /opt/relaybox-mini/relaybox.py --set-password
```

服务日志：

```bash
journalctl -u relaybox-panel -n 100 --no-pager
journalctl -u relaybox-realm -n 100 --no-pager
```

## 添加转发

示例为美国中转机将 TCP `20001` 转给落地机 `198.51.100.20:443`：

| 面板字段 | 示例 |
|---|---|
| 名称 | 日本 REALITY |
| 协议 | TCP |
| 中转入口端口 | 20001 |
| 落地机地址 | 198.51.100.20 |
| 落地服务端口 | 443 |

Hysteria2 则选 UDP，并填写落地机实际 UDP 监听端口，例如 8443。IP 地址和域名都可以作为落地目标。

保存规则后，点 **应用到 Realm**。入口默认绑定 `0.0.0.0`，所以还需要在 VPS 本机防火墙和云厂商防火墙中，只开放所用协议和端口。示例中的 IP 地址用于文档演示。

例如 UFW：

```bash
ufw allow 20001/tcp
ufw allow 20002/udp
```

如果使用的是 firewalld 或云防火墙，请相应添加 TCP/UDP 规则。不要为了图方便开放整个端口范围。

## XBoard 用户如何连接

用户仍然通过原来的 XBoard 订阅获取节点，不需要 FLVX 或本面板账号。要让某个节点走中转，需要在 XBoard 的该协议节点配置中把**客户端订阅使用的入口地址和连接端口**指向中转机 IP/域名与此处的入口端口。落地 Xboard-Node 的监听地址、REALITY 公钥 / Short ID / ServerName、Hysteria2 证书与 SNI 等后端参数须与落地配置匹配。

XBoard 的字段名称和客户端出口配置会随 XBoard 版本及节点协议而异，因此首次请只改一个测试节点，更新订阅并确认客户端实际连到了中转端口，再批量调整。不要把 FLVX 面板地址填进节点，也不要把中转入口端口误当作落地服务监听端口。

本工具执行普通四层转发，不插入 Proxy Protocol，因此落地机看到的 TCP/UDP 对端地址是中转机。用户身份和流量计费是否正常取决于 XBoard 节点协议和后端配置，建议用测试账号验证。不要依赖落地机的真实客户端源 IP 做限制。

Hysteria2 端口跳跃需要一段端口范围，本面板当前只管理单端口。初次联调使用固定 UDP 端口；需要跳跃时应先另外设计并验证整段端口映射。

## 升级

备份后在 VPS 上重新运行[安装命令](#安装)，即可从 GitHub 更新，原有数据库、面板密码和 Realm 配置会保留。安装器会识别已知的 RelayBox Mini 服务布局，升级后重启面板并显示 Realm 当前状态。它不会自动重启 Realm。若已替换 Realm 二进制，请在维护窗口核对规则，再点击面板的“强制重新应用”以切换到新程序，并验证监听和业务收发。升级 Realm 版本时需要同时更新安装脚本中的固定版本号和可信校验值，并先在测试机验证。

## 验证

本地运行项目测试与补充复核：

```bash
python -m unittest discover -s tests -v
python -B 检查附录/复核用例.py -v
```

项目测试 29 项、补充复核 11 项全部通过。测试覆盖 TCP/UDP 规则、TOML 配置、输入校验、登录与 CSRF、并发应用、服务状态检查、监听检查和回滚。真实 VPS 上的安装、Realm 启动及网络质量仍需单独验证。

## 许可与依赖

RelayBox Mini 是独立编写的轻量管理代码。Realm 是单独下载的第三方转发程序，请在使用前查看 [Realm 项目及许可](https://github.com/zhboner/realm)。
