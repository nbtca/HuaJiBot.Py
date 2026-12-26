# 开发指南

## 本地环境

需要 Python 3.12。以下命令在 macOS、Linux 和 Windows 上通用：

```sh
uv venv --python 3.12
uv pip install -r requirements-dev.txt
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv run python tools/build.py
```

`tools/build.py` 按白名单打包 `dist/astrbot_plugin_huaji-v<版本>.zip`，不会带上本地配置。版本号只在 `metadata.yaml` 中维护。CI 构建把 `GITHUB_SHA` 写入 ZIP，保留源码原样。本地构建默认显示 `local`。

`tests/runtime_smoke.py` 需要真实的 AstrBot Python 环境和核心包路径，用模拟消息和模型验证命令入口、插件 Web API、消息回执及撤回请求，不会发出真实消息：

```sh
PYTHONPATH=/AstrBot python tests/runtime_smoke.py
```

协议测试使用本机临时启动的 WebSocket、NSQ 和 HTTP 服务。

## 代码结构

AstrBot 只从插件根目录加载 `main.py`、`metadata.yaml`、`_conf_schema.json` 和 `requirements.txt`，业务代码都在 `huaji/` 包内。

| 路径 | 内容 |
|---|---|
| `main.py`、`huaji/commands.py`、`huaji/ai_port.py` | AstrBot 入口、命令分发和被提及时的回复检查 |
| `huaji/runtime.py`、`huaji/scheduler.py` | 运行时、任务启停和独立调度 |
| `huaji/outbox.py`、`huaji/state.py` | 投递、重试、SQLite 队列和群聊记录 |
| `huaji/health.py`、`huaji/webhooks.py` | QQ 健康探针、本机推送和 GitHub Webhook |
| `huaji/minecraft.py`、`huaji/shared_io.py` | 游戏事件与回执、并发请求合并和响应读取限制 |
| `huaji/news.py`、`huaji/news_selection.py`、`huaji/news_card.py` | 橘鸦早报、内容选择与卡片 |
| `huaji/routing.py` | 命令词匹配与冷却 |
| `huaji/services.py`、`huaji/business.py` | 日历、工单、Minecraft 查询和提醒逻辑 |
| `huaji/github_bridge.py`、`huaji/card_assets.py`、`huaji/octicons.py` | GitHub 事件筛选、卡片绘制、头像和 emoji 资源 |
| `huaji/ticket_card.py` | 维修工单卡片，沿用 GitHub 卡片的字体和版式 |
| `huaji/transports.py`、`huaji/qq_delivery.py` | ServerlessMQ 和 NSQ 协议、QQ 发送回执与撤回 |
| `huaji/push_rules.py`、`views/push-rules/` | 推送规则 API 与 Dashboard 内嵌页面 |
| `huaji/summaries.py` | 群聊日报 |
| `huaji/configuration.py` | 配置默认值与校验 |
| `assets/` | 随插件分发的图标和字体，各目录带有许可证 |
| `config/` | 配置模板 |
| `integrations/` | Forge 玩家状态模组 |
| `tools/` | 打包与 .NET 配置转换脚本 |

## 部署

推送到 `main` 后，CI 跑完测试会打包并部署到社团的 Mac mini，然后重启 `huajibot-py` 容器。生产实例需预先启用[本机健康检查](reliability.md)，端口为 6186。部署任务在 120 秒内核对 QQ 连接和运行中的提交号。检查失败时先查容器和应用日志，部署不会自动回滚。部署步骤见 [`.github/workflows/ci.yml`](../.github/workflows/ci.yml)。

## 从 .NET 导出配置转换

将需要迁移的配置显式导出为以 `Calendar`、`RepairTeam`、`GitHubBridge`、`MessageBridge`、`每日聊天总结` 为键的 JSON 对象。另准备 `{ "旧群号": "BOT:GroupMessage:OPENID" }` 映射文件，然后执行：

```sh
uv run python tools/convert_config.py dotnet-export.local.json --session-map sessions.local.json --output migrated.local.json
```

脚本不读取运行中机器人的秘密，不打印密钥，也不覆盖已有的输出文件；缺少群映射时直接报错。输出可能包含源配置中的令牌，所以只写到 `.local.json`，这类文件已被 Git 忽略。旧 QQ 管理员号码无法映射为官方 UID，需要手工添加。

迁移范围及与 .NET 版的差异见 [migration.md](migration.md)。
