# Linux 服务器部署

本文记录把 SnowLuma 版 Koukou 从 Windows 迁到无桌面 Linux 服务器的结构与操作。示例中的路径、IP、令牌均为占位符，部署时按实际环境替换。

## 结构

```
Xvfb :99  ──▶  QQ (Electron)  ──hook──▶  SnowLuma ──OneBot WS──▶  Koukou (Python)  ──HTTP──▶  控制台
   │                │                        │                        │
   └── x11vnc ──▶ noVNC                     └─ WebUI :5099           └─ :18793
```

SnowLuma 是注入 QQ 客户端的互操作运行时，QQ 必须有可用的 X 显示，因此无桌面服务器需要 Xvfb。

## 目录

| 路径 | 内容 |
| --- | --- |
| `/opt/QQ` | linuxqq 安装目录（`/opt/QQ/qq`） |
| `/opt/snowluma` | SnowLuma 发行包（自带 node），配置在 `config/` |
| `/opt/koukou/app` | 业务代码（`python/`、`src/`、`package.json`） |
| `/opt/koukou/instance` | `profile.env` + `data/`（运行数据） |
| `/opt/koukou/venv` | Python 虚拟环境（aiohttp、Pillow） |

## 端口

| 端口 | 绑定 | 用途 |
| --- | --- | --- |
| 22 | 0.0.0.0 | SSH（唯一对公网开放） |
| 3012 | 127.0.0.1 | SnowLuma OneBot WS |
| 5099 | 127.0.0.1 | SnowLuma WebUI |
| 18793 | 127.0.0.1 | Koukou 控制台 |
| 5900 | 127.0.0.1 | x11vnc |
| 6080 | 127.0.0.1 | noVNC |

安全组只放行 TCP 22，其余端口通过 SSH 隧道访问。

## 依赖

```bash
apt-get install -y --no-install-recommends \
  fonts-noto-cjk xvfb x11-utils x11vnc scrot novnc websockify \
  libgtk-3-0 libnss3 libgbm1 libasound2 libxkbcommon0 libatk1.0-0 \
  libatk-bridge2.0-0 libatspi2.0-0 libxcomposite1 libxdamage1 libxrandr2 \
  libxfixes3 libxcursor1 libcups2 libdrm2 libxcb1 libpango-1.0-0 libcairo2 \
  libx11-xcb1 libxss1 libxtst6 libnotify4 libsecret-1-0 xdg-utils \
  python3-venv python3-pip
```

## systemd 单元

`xvfb`、`qq`、`snowluma`、`koukou`、`vnc`、`novnc` 六个单元，按依赖顺序启动。关键点：

- `qq.service` 必须设置 `DISPLAY=:99`、`XDG_RUNTIME_DIR=/run/user/0`、`HOME=/root`、`LANG=C.UTF-8`、`PATH`。缺少 `HOME`/`LANG` 时 Electron 会以 SIGILL 退出；`XDG_RUNTIME_DIR` 缺失会让 hook 的 `mojo.<pid>.control.sock` 落到别处。
- `snowluma.service` 的 `XDG_RUNTIME_DIR` 必须与 QQ 一致，否则 hook 握手 60 秒超时。
- `koukou.service` 使用 `PYTHONUTF8=1`、`TZ=Asia/Shanghai`，命令为 `python -m koukou ... run --enable-native`。

## SnowLuma 配置

`/opt/snowluma/config/onebot.json`（全局）与 `onebot_<uin>.json`（账号级覆盖）：

```json
{
  "networks": {
    "wsServers": [{
      "name": "koukou-local", "enabled": true,
      "host": "127.0.0.1", "port": 3012, "path": "/", "role": "Universal",
      "accessToken": "<随机令牌>", "messageFormat": "array", "reportSelfMessage": false
    }]
  }
}
```

`config/runtime.json` 设置 `"webuiHost": "127.0.0.1"`、`"webuiPort": 5099`、`"hookAutoLoad": true`。修改后重启 `snowluma.service`。

## 实例配置

`/opt/koukou/instance/profile.env` 中需要与 Windows 不同的键：

```dotenv
ONEBOT_WS_URL=ws://127.0.0.1:3012/
ONEBOT_ACCESS_TOKEN=<与 onebot.json 一致>
PERSONA_DIR=/opt/koukou/instance/data/personas
VISION_IMAGE_PROXY=
```

所有 `D:\`、`C:\` 绝对路径都必须改写或删除，否则后台任务会持续 `FileNotFoundError`。

## 访问

```bash
ssh -L 15099:127.0.0.1:5099 -L 16080:127.0.0.1:6080 -L 18794:127.0.0.1:18793 <用户>@<服务器IP>
```

- `http://127.0.0.1:18794` Koukou 控制台
- `http://127.0.0.1:15099` SnowLuma 面板
- `http://127.0.0.1:16080/vnc.html` QQ 画面（首次扫码登录）

本地端口可与 Windows 实例的 5099/18793 并存，避免冲突。

## 运维

```bash
systemctl status xvfb qq snowluma koukou vnc novnc
systemctl restart koukou      # 只重启业务层
systemctl restart snowluma    # 会重新注入 QQ
journalctl -u koukou -n 50
tail -f /opt/koukou/instance/logs/bot.log
```

## 已知限制

- QQ 重启后由 SnowLuma 的 `hookAutoLoad` 自动重新注入，无需手动操作；若注入失败，在 WebUI 的进程页点「重载」。
- SnowLuma 上游主仓已停止分发，发行包需自行归档留存。
- 同一 QQ 账号不能同时被 Windows 与服务器两端登录，切换前必须停掉另一端。
