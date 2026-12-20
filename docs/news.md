# 橘鸦 AI 早报

发送 `/早报` 或 `/资讯 早报` 获取最新一期。若今日版尚未发布，手动查询会注明日期并展示最近一期。手动查询不影响自动播报。

插件读取[橘鸦 RSS](https://daily.juya.uk/rss.xml) 的概览栏目和标题，附当期原文链接。内容来自橘鸦，未经独立核实。请确认群内使用符合来源的授权范围。

## 自动播报

将以下 news 节点合入插件的 extensions_json，替换为 allowed_sessions 内的实际群 UMO 后重载。仅允许查询的群无需加入 sessions。

```json
{"news":{"enabled":true,"sessions":["qq_official:GroupMessage:123"]}}
```

按北京时间判断日期。每天从零点起等待今日版，正常约五分钟检查一次，发现后立即入队。每群每天一次，当天重启可补发，昨日内容和同日修订不重复播报。失败使用缓存和退避，投递沿用持久化队列的重试机制。

旧版配置中的 at 已忽略。此前通过群命令保存的订阅和退订记录继续生效，优先于 sessions。新安装默认无自动播报目标。enabled 设为 false 可同时停用推送和查询。

所有群共享缓存与条件请求。无需模型、Token、额外依赖或数据库迁移。使用 `.venv/Scripts/python -m pytest tests/test_news.py -q` 运行离线测试。
