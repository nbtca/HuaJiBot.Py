<div align="center">

# HuaJiBot.Py

[浙大宁波理工学院计算机协会](https://nbtca.space)的 QQ 机器人，以 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 插件形式运行在 QQ 官方机器人上。

[![CI](https://github.com/nbtca/HuaJiBot.Py/actions/workflows/ci.yml/badge.svg)](https://github.com/nbtca/HuaJiBot.Py/actions/workflows/ci.yml)
[![Version](https://img.shields.io/badge/version-0.6.1-blue)](metadata.yaml)
[![Python](https://img.shields.io/badge/python-3.12-3776ab?logo=python&logoColor=white)](pyproject.toml)
[![AstrBot](https://img.shields.io/badge/AstrBot-4.x-7c3aed)](https://github.com/AstrBotDevs/AstrBot)
[![License: AGPL v3](https://img.shields.io/badge/license-AGPL--3.0-green)](LICENSE)

<img src="docs/images/card-push.webp" width="480" alt="合并 PR 后推送到群里的 GitHub 卡片">
<img src="docs/images/card-issue.webp" width="480" alt="新建 Issue 后推送到群里的 GitHub 卡片">

</div>

HuaJiBot.Py 把 [HuaJiBot.NET](https://github.com/nbtca/HuaJiBot.NET) 的业务插件移植到 Python，接入 QQ 官方机器人，不再依赖个人 QQ 号和 NapCat。群里可以查日程、查维修工单、看 Minecraft 服务器在线情况；后台按配置推送日程提醒、维修超期、GitHub 动态和群聊日报。移植范围和与 .NET 版的差异见[迁移清单](docs/migration.md)。

## 功能

| 命令 | 作用 |
|---|---|
| `日程 [周数]` | 按序号列出未来一周的日程，周数可为 -128 到 48，负数查看历史 |
| `日程详情 序号 [周数]` | 查看日程列表中某一项的完整说明 |
| `最近日程` | 未来 14 天内最近一项日程的完整说明 |
| `工单`、`工单 文字` | 按状态查看工单。图卡标出超期项目，文字版列出全部工单 |
| `查询` | Minecraft 服务器在线玩家、延迟和所在世界 |
| `事件` 或 `事件 类型` | 查看全部或某类游戏事件的转发状态 |
| `/事件 类型 开/关` | 管理员修改游戏事件转发设置，例如 `/事件 聊天 关` |
| `/维修 绑定`、`/维修 队列`、`/维修 42`、`/维修 解绑` | [登录 Saturday](docs/configuration.md#在群里登录-saturday) 后查看队列或单号状态。默认关闭，开启后群员可自行授权 |
| `总结 [今天/昨天/前天]` | 群聊摘要，需要先开启消息记录 |
| `/公告 内容` | 管理员在当前群发文本公告 |
| `/问 问题` 或 `/ai 问题` | 查询天气、社团日程、工单和玩家，或请当前模型回答。引用机器人的文字回复可以追问 |
| `/codex`（兼容 `/codexreset`） | 查询 [AIHOT](https://aihot.news/api/v1/codex-resets) 最近收录的 Tibo（@thsottiaux）Codex 额度重置公告，显示北京时间和来源名称，不含原帖链接。主源不可用时改查 [Codex Resets](https://codex-resets.com/api/v1/resets) 英文原文。共享缓存 60 秒，收录可能延迟，预告不代表个人额度已到账。`/reset` 由 AstrBot 处理，可能清空会话上下文。 |
| `早报`、`资讯` 或 `资讯 早报` | 查看最新一期橘鸦 AI 早报。发 `早报 文字` 阅读文字版 |
| `状态` | 插件版本、构建提交号和通知队列状态 |
| `帮助` | 查看本群常用操作。发 `/帮助 全部` 查看用法和示例 |

中文查询可以直接发，整条消息要符合表里的格式。发 `日程 2` 会查未来两周的日程，`日程 有变吗` 按普通聊天处理。

英文命令一律要加斜杠，中文的 `/问`、`/公告` 和修改开关的 `/事件` 也一样。半角 `/` 和全角 `／` 都可以用。例如 `/next` 和 `／最近日程` 都能查最近日程，`next month` 不会触发命令。

也可以先在 QQ 里 @ 机器人，再按上面的格式发命令。如果手动输入名字，只有 `@nbtca-claw` 后接斜杠命令才会生效，例如 `@nbtca-claw /日程`。

试试 `/问 怎么加入计协`、`/问 第 25 届会长是谁` 或 `/问 今天社团有哪些日程`。问答聚焦 NBTCA，保留独立天气查询。机器人在本地按姓名查任职和主讲记录，按 GitHub 用户名查公开贡献。其他社务问题会参考协会文档。追问只使用本次可核实的机器人引用，不另存问答历史。只有公开早报排序可配置备用模型。详见[问答和总结配置](docs/configuration.md)。

配置推送目标后，机器人可以发送以下通知。

- 日程开始前 60 分钟、结束前 5 分钟提醒，社团周预告和次日提醒
- 维修工单超期摘要和 NSQ 实时事件
- GitHub push、issues、issue_comment 卡片通知，见 [GitHub 通知](docs/github.md)
- Minecraft 群聊与游戏内聊天双向转发，见 [Minecraft 消息桥](docs/minecraft.md)
- 定时群聊日报，以及带鉴权的 HTTP 推送接口

维修工单默认使用 Saturday V3（`https://api.nbtca.space/v3`）。加载配置时，官方根地址和 `https://api.nbtca.space/v2` 自动切换到 V3，自定义网关保持不变。可通过本机 `/readyz` 的 `tickets_api` 确认生效版本。工单卡片和超期提醒只显示接单人的公开昵称。昵称为空时显示“未设置昵称”，未接单或接单人不可见时留空。群消息不会用学号、用户 ID 或邮箱代替昵称。

通知先写入 SQLite 持久队列再发送，失败退避重试，重启后继续投递，细节见[可靠性与状态](docs/reliability.md)。插件还在 AstrBot 侧栏提供“推送规则”页面，可视化编辑各类推送的目标群和过滤规则。

使用 `/早报` 查看橘鸦 Juya 最新一期，当日内容更新后自动播报至已配置群，每群每天一次。详见[橘鸦早报配置](docs/news.md)。

## 在 QQ 里点选命令

发 `/帮助` 查看本群常用操作。点“下次活动”查询最近日程，点“自由提问”后补上问题。蓝字只把命令填入输入框，确认后再发送。点“全部用法”或发送 `/帮助 全部` 查看带参数的例子和英文命令。打开帮助不占用下一条查询的冷却时间。

只有开启群聊记录的群才显示总结。能查工单的群会显示“查看工单”。开通个人登录后，同一行还会出现“个人查询”。Minecraft 群的常用操作以查询在线玩家和转发设置为主。

点日程序号可以查看详情。“社务”里可以直接问怎么预约维修、借教室和报销。回复下方的文档标题能点开，点“追问”会带上刚才的答复。

问到某届会长时，点“做过什么”就能填入带姓名的完整问题。问 GitHub 账号时，可以点“维护的文档”继续查署名。这两种问法都不依赖 QQ 引用。如果机器人无法确认引用来自自己，点“重新提问”，把问题写完整即可。

手动查询的日报按栏目显示。定时日报保留文字版。看不清图卡时，可以直接发 `/早报 文字` 或 `/工单 文字`，无需等待图卡查询的冷却时间。图卡最多展示 12 张工单，文字版可以查看其余工单。

这些入口使用 QQ 的[自定义 Markdown](https://bot.q.qq.com/wiki/develop/api-v2/server-inter/message/type/markdown.html) 和[输入框指令](https://bot.q.qq.com/wiki/develop/api-v2/server-inter/message/trans/text-chain.html)。群聊里由用户确认发送，无需申请[独立按钮模板](https://bot.q.qq.com/wiki/develop/api-v2/server-inter/message/trans/msg-btn.html)。若 QQ 明确拒绝原生 Markdown，机器人会改发纯文本。没看到快捷入口时，仍可手动输入命令。

## QQ 群聊快捷指令面板

插件处理消息，QQ 单独维护输入框里的指令菜单。推送到 main 后，CI 会测试、部署并校验 QQ 网关版本，菜单需要另行更新。nbtca-claw 使用指定群聊面板（group / specific），在开放平台网页编辑全局面板不会同步到这里。

1. 在插件中补齐路由、帮助、处理逻辑、打包清单和测试。部署后先验证手动输入命令能返回预期内容。
2. 从仓库根目录用 PowerShell 预览。脚本在生产 AstrBot 容器内使用已有机器人凭据，读取本机备份中的 panel-id。指令名不带斜杠。以下以已添加的 /codex 为例。

~~~powershell
$OutputEncoding = [Text.UTF8Encoding]::new($false)
$remote = 'export PATH=/opt/homebrew/bin:/usr/local/bin:$PATH; docker exec -i huajibot-py python - codex "查看 Codex 额度重置公告"'
Get-Content -Raw -Encoding utf8 tools/qq_panel.py | ssh macmini $remote
~~~

3. 核对当前版本、群数量、指令顺序和待追加内容。若显示 Already configured，无需写入。仅在确认缺失时，用预览返回的版本号执行下一步。

~~~powershell
$version = Read-Host '输入刚核对的面板版本号'
Get-Content -Raw -Encoding utf8 tools/qq_panel.py | ssh macmini "$remote --apply-version $version"
~~~

脚本检查指定群与 allowed_sessions 中的群一致，将完整旧面板保存到容器内 data/huaji-backups/qq-panel-时间戳/before.json，再次读取确认未变后，调用 [QQ 修改指令面板 API](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_panels_panel_id.put.html) 仅更新 panel 字段，保留原指令顺序并追加新项。默认 panel-id 文件为 data/huaji-backups/qq-slash-20261202-000258/panel-id，可用 --panel-file 指定其他已核实的文件。勿提交凭据、面板备份或群标识。

4. 确认回读显示 Verified，原指令和群范围不变。若中途超时，先重新预览再决定是否重试。最后重新打开目标 QQ 群，@ 机器人检查菜单并点选新指令，核对实际回复。面板更新无需重启机器人。

## 快速开始

1. 部署 AstrBot 4.29.4 或兼容的 4.x 版本，用 `qq_official` 或 `qq_official_webhook` 适配器连接 QQ。
2. 从 [CI 构建产物](https://github.com/nbtca/HuaJiBot.Py/actions/workflows/ci.yml)下载 `astrbot_plugin_huaji-v0.6.1.zip`，在 AstrBot WebUI 上传安装。手动安装时插件目录必须叫 `astrbot_plugin_huaji`。
3. 在插件设置里填写 `allowed_sessions` 和 `admin_ids`。`allowed_sessions` 是群的完整 UMO，可在群里发送 `/sid` 获取；名单为空时不响应任何群。
4. 在群里发送 `日程` 测试。

后台功能写在插件设置的“高级业务配置 JSON”里，以 [`config/extensions.example.json`](config/extensions.example.json) 为起点编辑。各字段的说明见[配置参考](docs/configuration.md)。

## 文档

- [配置参考](docs/configuration.md)：后台配置示例、推送规则面板、HTTP 推送、运行日志
- [GitHub 通知](docs/github.md)：事件筛选、卡片样式、短链
- [Minecraft 消息桥](docs/minecraft.md)：多实例查询、Forge 玩家快照模组、事件转发
- [可靠性与状态](docs/reliability.md)介绍 QQ 健康检查、通知重试、备份和恢复。
- [开发指南](docs/development.md)：本地环境、测试、代码结构、部署、从 .NET 导出配置
- [迁移清单](docs/migration.md)：已迁移功能、尚待迁移的部分和已知差异

## 许可证

本项目采用 [AGPL-3.0](LICENSE)，原项目来源与署名见 [NOTICE](NOTICE)。通过网络提供修改版本时，需要按 AGPL 的要求提供相应源代码。

随插件分发的第三方资源保留各自的许可证：

- 卡片字体[猫啃网糖圆体](https://github.com/nbtca/HuaJiBot.NET)和 [Comic Neue](https://github.com/crozynski/comicneue) 采用 SIL OFL 1.1，许可文本和来源校验值位于 `assets/fonts/`
- 状态图标来自 [GitHub Octicons](https://github.com/primer/octicons)，采用 MIT 许可，位于 `assets/octicons/`
- 彩色 emoji 来自 [Twemoji](https://github.com/jdecked/twemoji)，采用 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)，运行时下载到插件数据目录
