# GitHub 通知

`github.enabled` 开启后，可通过 `github.address` 和 `github.token` 连接原 ServerlessMQ，也可使用下文的签名 Webhook 入口。`routes` 把仓库全名映射到推送分组，`groups` 填写目标群的完整 UMO。仅当仓库明确公开且可见性字段一致时才使用 `default` 分组。私有、内部及可见性未知的仓库都需要明确路由。面板按分组行跟踪路由，删除分组后即使新建同名分组也要重新选择目标。

队列满时，HTTP 入口返回 503 和 `Retry-After: 30`，调用方应保持原事件 ID 重试。MQ 入口将未入队目标的通知暂存到本地数据库，每分钟尝试入队，恢复时复核原目标的路由与白名单。暂存达到 1000 条后暂停读取下一帧。MQ 协议无法保证断线期间的事件重放。

恢复的默认筛选规则与 .NET 版一致。push 只广播默认分支，忽略机器人账号、空推送，以及仅修改根目录隐藏文件或 `.github/` 自动化配置的推送。`.vitepress/`、`.storybook/` 等点目录中的应用源码会正常推送。issues 广播 opened、closed、reopened，issue_comment 广播 created。PR 合并卡片显示合并编号与标题、最多 5 条提交及剩余数量。

卡片事件标志采用 GitHub 官方 Octicons。合并 PR 使用紫色 git-merge，单个提交使用灰色 git-commit，多提交推送使用蓝色 repo-push。Issue 打开／重开为绿色，完成为紫色，不计划处理为灰色 skip，评论使用灰色 comment。图标随插件打包，可离线绘制。

`github.cards_enabled` 默认开启。卡片沿用 HuaJiBot.NET 的版式：黑底圆角，左上角是事件图标，右上角是新增、删除、修改的文件数，副标题列出语言、Star、Fork、开放 Issue 和许可证，正文是 PR 标题与提交列表或 Issue 正文，底部是操作者头像。字体随插件打包，中文和正文使用猫啃糖圆体，副标题使用 Comic Neue，不依赖系统字体。`github.font_path` 可再指定一个兜底字体，用来绘制这两款字体都缺少的字符。Markdown 正文支持基础文本排版，图片显示占位文字。头像以 96 像素下载并缓存 7 天，刷新失败可继续使用已有缓存。彩色 emoji 使用 Twemoji 17 资源，支持 Unicode 表情、肤色、国旗、组合序列及常见短代码。资源保存在插件数据目录的 github-assets 中。正常通知展示卡片图片和短链接。图片发送失败时保留链接，渲染不可用时提供文本通知。

短链在 `github.short_link` 中配置。开启 `enabled`，填写 `api`、`token`，按服务要求填写配对的 `access_client_id`、`access_client_secret`，对应原 Cloudflare Access service token。短链请求失败时使用原链接。转换脚本会保留原 ShortLinkApi/ShortLinkToken/ShortLinkAccessClientId/ShortLinkAccessClientSecret 配置。

卡片路径与正文在同一事务中入队，旧版文本队列可直接升级。重启后继续投递未完成的图片通知。无队列引用且超过 7 天的卡片会在定时清理时删除。
