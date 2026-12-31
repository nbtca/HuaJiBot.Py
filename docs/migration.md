# 迁移清单与边界

本项目对照原插件的命令、DTO 和传输协议，迁移到 AstrBot 官方 QQ 适配器。生产参数通过本地配置导入。[源项目](https://github.com/nbtca/HuaJiBot.NET)

| 原模块／源码 | Python 实现 | 验证与差异 |
|---|---|---|
| Calendar/PluginMain、RemoteSync、CalendarExtensions | services.py、main.py | 日程、日程详情和最近日程的输出与 .NET 一致：带序号、星期、今天／明天／后天、上周／下周、结束时间和链接，详情会把 `<br>` 和 `<a>` 转成纯文本。同一发送者 10 秒冷却，冷却中回复剩余秒数。有意保留的差异是查询时隐藏 `[skip notification]`、标题含“（待定）”和已取消的日程，.NET 只在提醒里跳过前者。长输出限制 15000 字，不静默丢弃后半部分 |
| Calendar/ReminderTask、ClubAffairsReminder | business.py、runtime.py | 开始前 60 分钟、结束前 5 分钟提醒，社团周预告和次日提醒默认开启，文案、编号 emoji 和负责人提取与 .NET 的纯文本版本一致。提醒改为持久队列，首次启动只补最近 2 分钟的分钟级提醒 |
| RepairTeam/SaturdayClient、TicketDigest、TicketReminder | business.py、runtime.py | 活动状态分页、详情、最后活动时间、1/3/2 天阈值、每天提醒；`工单` 命令列出全部活动工单，提醒只统计 repair.since 之后创建的工单。详情失败会报错而非返回不完整总数，.NET 版会跳过失败的单张工单。命令回复和超期提醒另外渲染成图片卡片，.NET 版只发文本 |
| RepairTeam/NsqConnector | transports.py | NSQ V2 IDENTIFY/TLS/AUTH/SUB/RDY/NOP/FIN/REQ、重连；本地协议服务验证心跳与连续收取。TLS 与生产认证仍待真实服务联调 |
| MessageBridge/Types、Commands、PluginMain | transports.py、runtime.py、main.py | 保持 snake_case 包结构、Bearer 头、群消息转发、玩家列表关联、聊天／进退／死亡／进度事件，新增持久化入服消息回执与离服撤回。`查询` 在在线名单明确且稳定时收齐回复即返回，最长等待 10 秒，回复“X 玩家列表：”“X 没有玩家在线！”或“查询超时！”，`事件` 的状态和开关回复与 .NET 一致。差异有两处：QQ 官方群消息不带发送者的群身份，所以修改开关改为检查 `admin_ids`，查看状态不限身份；转发给游戏的群消息不带真实群名，使用消息桥的 `name` |
| GitHubBridge/EventDispatch、ServerlessMQ、ShortLinkApi | github_bridge.py、runtime.py、transports.py | 恢复默认分支、机器人账号和 issue 动作筛选，支持点目录源码推送及元数据过滤、PR 合并摘要、中文图片卡片、头像与统计、短链及 Cloudflare Access 鉴权。兼容原 MQ 包和签名 Webhook，按仓库路由并隔离私有仓库 |
| DailySummary | summaries.py、state.py、runtime.py、main.py | 明确授权群记录、北京时间日期范围、定时重试、超时与清理。生成失败后在下次定时任务前分散重试，重启后沿用原来的次数和时间。提示词、按消息切段、分段摘要合并、输出标题以及手动总结的回执、超时和失败提示与 .NET 一致，未开启的群不回应。.NET 的独立 `Model` 改为可选的 `summary.provider_id`，需手动填写；原 LiteDB 聊天历史尚待导入 |
| PushPanel/PushRules | push_rules.py、views/push-rules、AstrBot 插件 Web API | 迁移五组规则的可视化编辑，复用 Dashboard 鉴权。保存后更新运行配置，提供输入校验、写盘失败回滚和版本冲突检测。原 /api/rules 由插件扩展 API 承接 |
| AIChat/ExportFunctions | AstrBot 原生模型 + huaji_calendar、huaji_query 工具 | 保留单轮提问命令 `/问`，提供只读业务工具。原多模态、引用会话、人设/MCP 由 AstrBot 原生能力承担，未做与 .NET 逐条行为等价验证 |

## 更新群内命令

现有配置无需修改。请把快捷短语和脚本里的英文命令改为带斜杠的写法，例如把 `next` 改成 `/next`。提问命令、公告和游戏事件开关也要加斜杠，例如 `/问 怎么查看日程`、`/公告 活动延期`、`/事件 聊天 关`。中文查询仍可直接发送，例如 `日程详情 2 -1`、`总结 今天` 和 `事件 聊天`。

## Python 版新增功能

[橘鸦早报](news.md)支持群内查询和定时轮询。运维人员可以在容器内检查 [QQ 连接和投递状态](reliability.md)，通过提交号区分同一插件版本的不同构建。

## 尚待迁移

- FlueBridge / huaji-agent 的签名入站、Cloudflare Queue 回执、远程命令、D1 数据及工作流。
- 原 AIChat 的图片处理、引用追问和历史会话重建。
- 日期计算、ASCII 艺术字与自动收集各插件 ExportFunctions 的 AI 工具机制。
- 原 LiteDB 聊天记录、AI 会话与日报状态的数据导入。

## 已知差异与验收范围

- GitHub 卡片采用 Pillow、官方 Octicons 和彩色 emoji，支持基础 Markdown 文本排版，完整富文本样式仍有差异。
- 入服回执和离服撤回已经实现，实际送达效果需要按目标群进行进退服验收。
- 维修原始 NSQ 事件通过 repair.raw_session 配置，可在推送规则视图中编辑。
- 默认后台配置由部署者填写。NSQ 生产认证、各目标群的收发权限及定时任务需要结合部署环境验收。
- 本地协议测试、CI 和 AstrBot 运行库检查覆盖可重复验证的行为，生产验收按下述步骤进行。

## 建议验收顺序

1. 导入完整 UMO 白名单和管理员 UID。在群里发送 `帮助`，等命令冷却结束后用 QQ 的 @ 功能提及机器人并发送 `帮助`，确认两次都能收到回复。
2. 测试日程正负周数、最近日程；在 repair.reminder_sessions 中的群发送 `工单`，核对完整工单数量。
3. 只接入一个游戏桥，核对 `查询` 返回的玩家名称和世界，双向各发一条测试消息。用 `事件 聊天` 查看当前设置，再由管理员测试 `/事件 聊天 关`，测完恢复原设置。
4. 在测试目标启用 GitHub 或 NSQ，确认路由和重复事件行为，验证断线恢复与发送失败队列。
5. 在测试群开启记录和日报；确认不会包含其他群或启用前的记录，再开启定时推送。
6. 按需启用日历提醒与工单超期提醒，核对北京时间和过滤规则。

协议参照：[AstrBot 插件开发](https://docs.astrbot.app/dev/star/plugin-new.html)、[NSQ TCP V2](https://nsq.io/clients/tcp_protocol_spec.html)。AstrBot SDK 以本机 4.29.4 源码为验证基准。

QQ 群消息撤回接口参考 [QQ机器人API](https://tencentbot.apifox.cn/387846691e0)。
