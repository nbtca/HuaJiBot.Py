# 配置参考

## 运行日志

插件通过 AstrBot 写入运行日志。当前部署在 AstrBot 的 `data/cmd_config.json` 中启用了 `log_file_enable`，日志级别 `log_level` 为 `INFO`，文件路径 `log_file_path` 为 `logs/astrbot.log`。`log_file_max_mb` 设为 `20`，单文件达到 20 MB 时轮转，AstrBot 保留最近 3 个历史文件。

Docker Compose 通过 `./data:/AstrBot/data` 挂载数据目录。有权限的运维人员可在 Compose 项目目录运行 `docker compose exec astrbot tail -f /AstrBot/data/logs/astrbot.log` 查看实时日志。重启容器或使用同一宿主机数据目录重建容器后，已有日志仍可读取。

插件仅为开启日报的群保存聊天记录。AstrBot 的 INFO 日志和事件追踪独立记录消息摘要和发送者信息，可能覆盖其他群。日志按大小轮转，保留时间可能超过日报天数。检查 `trace_enable`、`trace_retention_days` 和 `trace_db_max_mb`，并限制宿主机上配置、数据库、日志及备份目录的访问权限。排查问题时只分享经过脱敏的统计。

## AI 命令与自动回复

`ai_enabled` 默认开启，控制 `/问` 和 `/ai` 命令。在授权群里可以直接发 `/问 今天社团有哪些日程`，无需 @ 机器人。插件会忽略 QQ 标记为机器人的账号和 `ignored_bot_ids` 列出的账号发来的命令。

常见只读问题直接查询现有服务。例如 `/问 现在有哪些维修工单`、`/问 MC 服务器现在有谁在线`、`/问 今天的早报`。查询沿用原有群权限，结果不交给模型改写。日期按北京时间计算。其他表达可能交给模型回答，查实时记录时也可以直接发送“日程”“工单”“查询”或“早报”。

发送 `/问 今天宁波的天气怎么样` 或 `/问 杭州明天会下雨吗` 可查部分国内城市今明两天的预报。插件只把预设的城市中心坐标、日期和气象字段发给 [Open-Meteo](https://open-meteo.com/en/docs)，缓存 5 分钟。当前气温是模型估算值。数据过期或服务不可用时会提示重试。免费接口限[非商业用途](https://open-meteo.com/en/terms)，转发时保留[数据署名和许可](https://open-meteo.com/en/licence)。

追问时，在 QQ 里引用机器人的文字回复，再发 `/问 能再解释一下吗`。只有能核实发送者且长度不超过 3000 字符的机器人原文才会随本次问题传给模型。如果平台只提供引用编号或缺少身份信息，请重新写出问题。插件不为追问额外保存聊天内容。已经开启的群聊日报记录和 AstrBot 日志仍按各自的配置运行。普通问答、引用追问和群聊总结均不使用早报的备用模型。

`ai_auto_reply_enabled` 默认关闭。开启后，授权群的成员在 QQ 里 @ 机器人并发送普通文本时，机器人也可以回复。手动输入机器人名字不会触发自动回复。自动回复跳过命令、机器人消息和含其他消息段的输入，单轮生成不携带历史和工具。规则过滤无法覆盖全部提示词注入风险。日报仍按群授权及 `summary.provider_id` 运行。

## 协会知识库

在授权群里发送 `/问 协会办讲座怎么借教室`、`/问 CA101 和 CA102 有什么区别` 或 `/问 2026 年百团大战有哪些经验`。机器人识别到协会事务后，会从 [NBTCA 文档](https://docs.nbtca.space/)检索相关段落，在答复后附上原文链接。问得比较简短时，加上“计协”或“NBTCA”有助于识别。已开启的 @ 自动回复也会查同一份资料。

机器人按标题和正文中的词语匹配资料，最多参考三篇。只有追溯历史或指定年份时才检索存档。群聊日报只在成稿时参考非存档资料，帮助理解群里提到的名词。文档不能证明当天有人回答了问题或接下任务。模型可能漏项或误解旧记录，具体场次的时间、名额和报名要求请核对当期通知。

资料来自 [nbtca/documents](https://github.com/nbtca/documents) 发布到文档站的 [Markdown 合集](https://docs.nbtca.space/docs-api/bundle.json)。文档站只收到对合集的请求。检索在机器人本地完成，问题、群聊和检索词不会发给文档站。有关的摘录随本次请求发给原模型，公开早报不使用这个知识库。

配置了授权群，且问答、自动回复或群聊总结有一项开启时，机器人启动后会自动下载合集。调度器每分钟用 ETag 检查更新。网站发布新版后，机器人会核对各篇的 Git 文件标识，再整体替换内存中的资料，已删除的页面也随之移除。仓库合并到网站发布可能有延迟。若网站不再返回 ETag，每 15 分钟重新下载一次。

更新期间仍能查询上次成功加载的内容。更新失败时，答复会标明使用旧版，机器人会在一分钟后重试。缓存只保存在内存中。重启后若尚未成功下载，社务问答会提示暂时无法核实，日报仍可按聊天记录生成。

在 `GET /healthz` 的 `upstreams.documents` 里，`files` 是已校验的文件数，`last_success`、`last_failure` 和 `last_change` 分别记录最近一次检查成功、检查失败和载入不同内容的时间。时间采用 Unix 秒。尚无记录时值为 `null`。`stale` 为 `true` 表示最近的检查失败，机器人还在使用上次加载的资料。

## 后台配置示例

以下片段填入 `extensions_json`；替换 UMO、地址与密钥。其余字段使用默认值。

```json
{
  "calendar_reminders": [
    {"session":"BOT:GroupMessage:OPENID","mode":"whitelist","keywords":["社团","维修"]}
  ],
  "club":{"daily":true,"weekly":true},
  "repair":{
    "since":"2026-01-01T00:00:00+08:00",
    "reminder_enabled":true,
    "reminder_sessions":["BOT:GroupMessage:OPENID"],
    "event_sessions":["BOT:GroupMessage:OPENID"],
    "nsq":{"enabled":false,"address":"nsqd.example:4150","topic":"repair","channel":"huaji-py","secret":"","tls":false}
  },
  "github":{
    "enabled":true,"address":"wss://mq.example","token":"REPLACE",
    "groups":{"club":["BOT:GroupMessage:OPENID"]},
    "routes":{"nbtca/example":"club"}
  },
  "minecraft_clients":[{
    "enabled":true,"address":"wss://game-mq.example","token":"REPLACE",
    "groups":[{"session":"BOT:GroupMessage:OPENID","legacy_group_id":"OLD_GROUP_ID","to_client":true,"from_client":true,"disabled_events":[]}]
  }],
  "summary":{"enabled":true,"scheduled":true,"sessions":["BOT:GroupMessage:OPENID"]}
}
```

`calendar_reminders.mode` 为 `all` / `whitelist` / `blacklist`，匹配标题、说明、地点。`[skip notification]` 不触发提醒；全天事件不发送分钟级提醒，但仍可进入周报／次日提醒。`club.daily` 和 `club.weekly` 默认开启，与 .NET 一致。`club.weekly_day` 也沿用 .NET 的编号：周日 0、周一 1。

`工单` 命令只在 `repair.reminder_sessions` 列出的群里回复，列出全部进行中的工单，不看创建时间。回复和每日超期提醒都是一张图片卡片，按状态分组，超过 `repair.threshold_days` 的天数标红；图片发不出去时改发同样内容的文字。`repair.since` 只用于每日超期提醒，提醒只统计这个时间之后创建的工单；不填时不发提醒。

`summary.enabled` 才记录群消息，仅记录列出的会话；默认保留 7 天。`summary.scheduled` 控制定时发送，默认北京时间 00:00 总结昨天。`max_retries` 包含首次调用，默认共 3 次。首次失败后在下一轮调度重试，若仍失败，最后一次会安排在距下次定时任务约一半的时间处，通常是中午。调度器会预先登记下一次已授权的任务。如果停机跨过执行时段，在下次定时时刻之前重启仍可执行该任务。重启也会继续已登记的失败重试，沿用原来的次数和期限。已入队、已取消订阅或超过下次定时时刻的日报不会补发。群历史无法从 QQ 补取，开启之前的消息不在总结范围内。

空白消息和插件命令仍按群授权归档，但不计入 `min_messages`，也不会提交给模型。手动总结与定时日报使用相同的栏目，没有内容的栏目会省略。

- 社务动态涵盖活动、义修、值班、项目和资源等事项。只提过一次的反馈和还没定下来的提议也在总结范围内。改期和取消以最后明确的更正为准。
- 参与机会列出招募、求助、意见征集和还没人回答的新人问题。群里提过报名方式和截止时间时，一并写明。
- 社区交流记录成员互助、技术讨论、小成就和群里的趣事。即使当天没有新安排，也可以单独成篇。
- 待办最多两条，逐条核对发言人和当天的承诺原话。报名意向、技能介绍和有条件的答复不能视为认领。

聊天记录按 `summary.max_prompt_chars`（默认 20000 字符）在消息之间切段，单条超长消息拆开时，后续部分标上“（续）”。只有一段时直接生成简报。多段时先让模型摘录关键原话，再按话题合并。成稿前，插件会把当天的短问句按时间放在一起，补回摘录漏掉的问题，方便模型逐条对照后续答复。只收以问号结尾、长度为 4 至 100 个字符的消息，在合并输入的剩余空间内最多收录 1200 个字符。分段摘录和问句不会另行保存。

如果整份简报只有“今天没有可整理的社务或社区交流”，插件会请原服务再核对一次。短对话复核原文，分段对话只复核最后合并时用的摘录。复核沿用原来的授权检查和总超时。`summary.system_prompt` 作为系统提示词，后面接上各阶段的说明，聊天记录作为用户消息发送。结果以 `📊 每日聊天总结 (日期)` 开头。模型可能遗漏事项或误解上下文，重要决定和分工请核对原文。

`summary.provider_id` 填 AstrBot 中某个对话模型提供商的 ID，总结就固定用它；留空则用该群当前会话的模型。.NET 版的 `Model` 写的是接口地址、模型名和密钥，与 AstrBot 的提供商 ID 对不上，转换工具不会迁移这一项，需要在 AstrBot 里配好提供商后手动填写。

在已开启总结的群里发“总结”，机器人先回复“收到，正在总结 日期 的聊天记录…”，完成后发出总结；消息不足、超时或失败时各有提示。未开启总结的群不回应这条命令。

## 推送规则面板

在 AstrBot 左侧插件分组或插件详情页打开“推送规则”。页面沿用 Dashboard 登录鉴权，提供 GitHub 分组与仓库路由、日程关键词过滤和提醒时刻、维修事件及超期提醒、Minecraft 群转发及事件开关、群聊记录与日报时间的可视化编辑。

页面显示 GitHub 连接状态和通知队列数量，目标会话从插件的 `allowed_sessions` 中选择。新增授权目标在插件设置中维护。服务器地址、鉴权令牌、模型参数继续由插件设置管理。

保存会先校验整份规则并持久化，再更新运行中的配置引用，后续新通知立即使用新规则。已入队的通知保留生成时的目标和内容。游戏桥连接与事件回调继续使用更新后的目标配置，面板会同步显示管理员用 `/事件` 命令修改的开关状态。

页面包含配置版本校验，其他页面或群内命令修改规则后，旧页面保存会收到冲突提示。重新读取后可继续编辑。输入校验和持久化失败会保留原配置。

## QQ 健康检查

使用 `qq_official` 时，可在 `extensions_json` 中设置 `"push_api": {"health_enabled": true, "enabled": false, "port": 6186}`。重载后仅开放容器内的 `GET /healthz` 和 `GET /readyz`。详情见[可靠性与状态](reliability.md)。使用 `qq_official_webhook` 时请保持健康检查关闭，因为该适配器没有相应的 WebSocket 会话。

## HTTP 推送

在高级配置中开启 `push_api` 并设置至少 24 字符的 token，默认只监听本机端口 6186。

- `POST /push`：`Authorization: Bearer <token>`；JSON 为 `{"id":"stable-event-id","session":"完整UMO","text":"通知内容"}`。相同 ID／会话重复提交不会重复入队，第一次内容冻结。
- `POST /github`：配置 `github_secret`（至少 24 字符），验证 GitHub 的 `X-Hub-Signature-256`，使用 delivery ID 去重。必须同时启用 `github.enabled` 并配置路由。

返回 202 代表接受入队，不代表已送达 QQ。远程使用须由已有 HTTPS 反向代理转发到本机接口。
