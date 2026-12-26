<div align="center">

# HuaJiBot.Py

[浙大宁波理工学院计算机协会](https://nbtca.space)的 QQ 机器人，以 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 插件形式运行在 QQ 官方机器人上。

[![CI](https://github.com/nbtca/HuaJiBot.Py/actions/workflows/ci.yml/badge.svg)](https://github.com/nbtca/HuaJiBot.Py/actions/workflows/ci.yml)
[![Version](https://img.shields.io/badge/version-0.6.0-blue)](metadata.yaml)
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
| `工单` | 以图片卡片按状态列出全部活动维修工单，超期的标红 |
| `查询` | Minecraft 服务器在线玩家、延迟和所在世界 |
| `事件 [类型] [开/关]` | 查看或修改游戏事件转发开关，修改需要管理员 |
| `总结 [今天/昨天/前天]` | 群聊摘要，需要先开启消息记录 |
| `公告 内容` | 管理员在当前群发文本公告 |
| `问 问题` | 用 AstrBot 当前模型回答单轮问题 |
| `/reset` | 查询 [AIHOT](https://aihot.news/api/v1/codex-resets) 最近收录的 Tibo（@thsottiaux）Codex 额度重置公告，附北京时间和 X 原帖。主源不可用时改查 [Codex Resets](https://codex-resets.com/api/v1/resets) 英文原文。共享缓存 60 秒，收录可能延迟，预告不代表个人额度已到账。 |
| `早报` 或 `资讯 早报` | 查看最新一期橘鸦 AI 早报 |
| `状态` | 插件版本、构建提交号和通知队列状态 |
| `帮助` | 命令列表 |

命令可以加 `/` 前缀，也可以先 @ 机器人。插件按命令词匹配，`日程 2` 会触发，`明天日程是什么` 不会。`问` 和 `总结` 使用模型。早报在开启自动播报和模型排序后，可能调用模型给公开资讯排序。

配置推送目标后，机器人可以发送以下通知。

- 日程开始前 60 分钟、结束前 5 分钟提醒，社团周预告和次日提醒
- 维修工单超期摘要和 NSQ 实时事件
- GitHub push、issues、issue_comment 卡片通知，见 [GitHub 通知](docs/github.md)
- Minecraft 群聊与游戏内聊天双向转发，见 [Minecraft 消息桥](docs/minecraft.md)
- 定时群聊日报，以及带鉴权的 HTTP 推送接口

通知先写入 SQLite 持久队列再发送，失败退避重试，重启后继续投递，细节见[可靠性与状态](docs/reliability.md)。插件还在 AstrBot 侧栏提供“推送规则”页面，可视化编辑各类推送的目标群和过滤规则。

使用 `/早报` 查看橘鸦 Juya 最新一期，当日内容更新后自动播报至已配置群，每群每天一次。详见[橘鸦早报配置](docs/news.md)。

## 快速开始

1. 部署 AstrBot 4.29.4 或兼容的 4.x 版本，用 `qq_official` 或 `qq_official_webhook` 适配器连接 QQ。
2. 从 [CI 构建产物](https://github.com/nbtca/HuaJiBot.Py/actions/workflows/ci.yml)下载 `astrbot_plugin_huaji-v0.6.0.zip`，在 AstrBot WebUI 上传安装。手动安装时插件目录必须叫 `astrbot_plugin_huaji`。
3. 在插件设置里填写 `allowed_sessions` 和 `admin_ids`。`allowed_sessions` 是群的完整 UMO，可在群里发送 `/sid` 获取；名单为空时不响应任何群。
4. 在群里发送 `@机器人 日程` 测试。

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
