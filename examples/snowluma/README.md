# SnowLuma 版公开示例（可下载即用）

这是 `py-snowluma` 当前版本的公开快照，包含 Python 控制台、群聊机器人、SnowLuma OneBot 接入和示例设置。

**示例不是默认配置。** 新实例不会自动加载这里的任何设置；`examples/snowluma/` 下的群号、QQ 号、路径、Key 和 Token 都已脱敏或清空，需要按自己的环境替换后再使用。

## 依赖

- Python 3.11+（推荐 3.14；安装包会随 `python/koukou` 一起运行）
- SnowLuma v2.4.2 Windows x64 发行包。上游 `SnowLuma/SnowLuma` 已停止公开（404），可使用维护者归档的[官方原样发布包](https://github.com/TomyJan/SnowLuma/releases/tag/v2.4.2)。上游运行时不随本仓库分发，请自行核对发布页、许可、EULA 和隐私政策。
- DeepSeek API Key；可选视觉模型（DashScope）API Key。

## 快速开始

1. 安装 Python 后端：

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python -m pip install -e ".[images]"
   ```

   也可以使用发布构建的 wheel；控制台静态资源已包含在 wheel 中。

2. 解压 SnowLuma v2.4.2，放在本仓库同级的 `SnowLuma-v2.4.2` 目录（也可用 `SNOWLUMA_DIR` 指定）。先启动 SnowLuma，在 WebUI `http://127.0.0.1:5099` 完成首次设置、接受条款并登录自己的 QQ。

3. 在 SnowLuma 中启用本机 OneBot v11 WebSocket 服务，例如 `127.0.0.1:3012`，并设置私有访问令牌。Koukou 侧在示例配置中填写：

   ```dotenv
   ONEBOT_IMPLEMENTATION=snowluma
   ONEBOT_WS_URL=ws://127.0.0.1:3012/
   ONEBOT_ACCESS_TOKEN=<你的私有令牌>
   ```

4. 复制示例配置到自己的实例目录，填写 Key、群号、机器人 QQ、管理员、OneBot 令牌和数据/日志目录：

   ```powershell
   New-Item -ItemType Directory -Force profile | Out-Null
   Copy-Item examples\snowluma\profile.env.example profile\profile.env
   ```

   示例中的 `BOT_QQ` 留空，表示只警告、不阻断；生产实例务必填写实际机器人 QQ，才能在登录错号时自动停止发送。示例中的行为参数（全局主动搭话约 1%、每天 23:00 自动总结、安静时段 01:00–07:00、早晚安开启）只是参考，不是全局默认值，可以按部署需要修改或关闭。

5. 可选地导入示例人格和问候语：

   - `persona.example.txt`：示例人格，不是默认人格。在控制台“人格”中导入并确认后才会使用。
   - `greetings.example.json`：示例早晚安文案，需自行导入；不要覆盖已有语料。
   - `profile.local.example.json`：可选的装饰、聊天补充规则和识图备用句示例，放到实例数据目录后按需修改。
   - `command-center.example.json`：指令中心的示例，群号均已替换为占位符；不要直接覆盖自己的指令设置。

6. 启动机器人：

   ```powershell
   python -m koukou --root profile --env-file profile\profile.env run --enable-native `
     --data-dir profile\data --log-dir profile\logs --profile snowluma --port 8793
   ```

   打开 `http://127.0.0.1:8793/` 查看控制台。首次启动后按页面提示完成 SnowLuma 面板接入；群聊行为需要 @ 机器人或在白名单群中触发。

## 安全与隐私

- 不要把 `profile/profile.env`、`profile/data/`、`profile/logs/`、QQ 登录态、私有人格或聊天记录提交到 Git。
- 示例不包含真实 QQ 号、群号、API Key、OneBot Token、本机绝对路径或私聊内容。
- 公开示例不是默认人格或默认设置；部署者应自行确认文件来源、许可和运行风险。
- 登录后请在控制台“SnowLuma 连接”核对“期望机器人 QQ”和“当前登录 QQ”。账号不一致时发送保护会阻断消息；切回正确账号后点击“重新核验当前登录”。
- 如果图片域名被 Clash fake-IP 解析，设置 `VISION_IMAGE_PROXY` 为本机 HTTP 代理（例如 `http://127.0.0.1:7897`）；留空时直连。代理只应指向可信的本机服务。

## 分支说明

- `main`：稳定发布分支，当前不是 SnowLuma 版本。
- `dev`：协作者开发分支，不发布个人部署配置。
- `py-snowluma`：SnowLuma 接入的源代码分支。
- `snowluma-public`：本示例所在的公开快照分支，便于下载和试用，不替代 `main`。
