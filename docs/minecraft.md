# Minecraft 消息桥

在启用消息桥的群内发送 `/绑定 HuaJi`，之后本群消息转发到各游戏服时，`sender_name` 使用该游戏 ID，未绑定时使用 QQ 显示名。`sender_id` 保持不变。游戏端需使用 `sender_name` 展示发言人。绑定仅为自报显示名，不验证账号归属，不能作为权限依据。

每群内每人限绑一个 ID，允许 3～16 位英文字母、数字或下划线，忽略大小写判重。用 `/我的绑定` 查看，更换前先 `/解绑`。用 `/查绑定 @用户` 查询他人，`admin_ids` 中的管理员可用 `/强制解绑 @用户` 处理冒名占用。也可将 @用户 换为平台 UID。绑定存入 `huaji.db`，将 `extensions_json` 中的 `bridge_bindings` 设为 `false` 可停用并保留记录，默认开启。

`minecraft_enabled` 开启 Java 状态查询。多实例在 `extensions_json.minecraft_servers` 中配置查询列表，每项包含 `name` 和 `address`，例如 `{"name":"主服","address":"mc.example.com:25565"}`。`查询` 会分别显示各实例的在线人数，单个实例连接失败时仍显示其他实例的状态。原单实例 `minecraft_address` 配置继续可用。

消息互通使用 `minecraft_clients` 的连接和群规则。状态查询列表可以包含多个实例，按游戏侧接入的消息桥转发群聊和事件。消息桥客户端可填写 `name`，用于标识玩家详情所属实例。发往 QQ 群的事件以游戏端 `source.display_name` 为前缀。游戏端使用默认名 `Server` 时，优先显示该消息桥的 `name`。多个游戏服共用同一主题时，请为各服设置不同的显示名。

查询按实例各显示一次在线人数。有玩家时优先显示消息桥或快照的名单，仅有 Java 状态响应时显示可用的玩家样本。消息桥和服务端快照显示玩家游戏名、个人延迟及维度。

Forge 1.20.1（47.x）可安装仓库内的只读玩家查询模组。在装有 JDK 17 或更新版本的 Linux 上运行 `bash integrations/forge-player-status/build.sh /path/to/forge/libraries`，将生成的 JAR 放入服务端 `mods` 并重启。模组每 100 个服务器 tick 原子更新工作目录下的 `huaji-player-status/players.json`。将整个快照目录只读挂载给 AstrBot，并在对应的 `minecraft_servers` 项设置 `"player_snapshot":"/run/huaji-gto/players.json"`。超过 30 秒的快照会标为不可用，并回退到状态响应中的玩家样本。

连接参数可从原 MessageBridge 配置转换，目标使用官方群 UMO，`legacy_group_id` 保留游戏桥期待的旧群号。`to_client` 控制群聊转入游戏，`from_client` 控制游戏事件转入群聊。`查询` 通过原 `get_player_list_request` 协议收集服务器玩家列表。

群里发 `事件` 可以查看全部转发开关，发 `事件 聊天` 可以单独查看聊天转发状态。管理员可以在“推送规则”面板上调整开关，也可以发 `/事件 聊天 关` 或 `/事件 聊天 开`。修改开关时必须加斜杠。把 `聊天` 换成 `加入`、`死亡` 或 `进度` 即可调整其他事件，其中 `加入` 同时控制进服和离服通知。

消息桥根据 ServerlessMQ 的 `active_clients_change` 广播统计在线 Minecraft 连接数。收到所有服务器的玩家列表后，查询立即返回，空列表也算一次回复。同一主题下的服务器应使用不同的 `source.display_name`，同名回复只计一次。没有收到广播、无法识别客户端类型、查询期间连接名单变化或回复不全时，消息桥会等满 10 秒再返回已收到的结果。

入服提示使用 QQ 官方 API 的发送回执记录消息 ID。离服时通过群消息撤回接口删除对应入服提示。记录持久化到插件数据库，重载后仍可处理。服务器和玩家分别定位，快速进退、发送过程中的离服、跨服务器同名玩家均独立处理。撤回失败沿用通知队列的退避重试，失败条目可在面板状态中查看。

旧 .NET 入口和官方机器人切换时，应先停止旧入口的同群转发，再启用新入口。原协议没有完整事件 ID，QQ 发送成功到回执落库之间的进程崩溃仍可能导致重复通知。
