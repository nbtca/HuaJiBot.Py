"""Short-lived QQ challenges scoped to one group member and game bridge."""

import asyncio
import hmac
import re
import secrets
import time
from dataclasses import dataclass, field

from .minecraft import matching_group


@dataclass
class Challenge:
    client: object
    name: str
    expires: float
    code: str = field(repr=False)
    attempts: int = 5


class Bindings:
    def __init__(self, runtime):
        self.runtime = runtime
        self.pending = {}
        self.cooldowns = {}
        self.busy = set()
        self.cancelled = set()

    def cancel(self, origin, sender):
        key = (origin, sender)
        if key in self.busy:
            self.cancelled.add(key)
        return self.pending.pop(key, None) is not None or key in self.busy

    def _expire(self, key, deadline):
        item = self.pending.get(key)
        if item and item.expires == deadline:
            self.pending.pop(key)

    async def request(self, origin, sender, argument):
        parts = argument.split(maxsplit=1)
        if not parts or not re.fullmatch(r"[A-Za-z0-9_]{3,16}", parts[0]):
            return (
                "用法：/绑定 游戏ID [服务器名]（ID 为 3～16 位英文字母、数字或下划线）"
            )
        name = parts[0]
        cfg, store = self.runtime.config, self.runtime.store
        verify = cfg.get("bridge_binding_verify", True)
        current = store.game_id(origin, sender)
        if current and (
            not verify
            or current.lower() != name.lower()
            or store.game_id(origin, sender, verified=True)
        ):
            return f"你已绑定 {current}，更换前请先 /解绑。"
        if store.game_id_taken(origin, name, sender):
            return "该游戏 ID 已被本群其他成员绑定。"
        if not verify:
            if len(parts) != 1:
                return "用法：/绑定 游戏ID"
            if store.bind_game_id(origin, sender, name):
                return f"已绑定 {name}，仅用于本群转发显示，未验证账号归属。"
            return "绑定已变化，请重新查询。"

        clients = [
            c
            for c in self.runtime.bridges
            if matching_group(c, origin)
            and (
                len(parts) == 1
                or c.config.get("name", "").casefold() == parts[1].casefold()
            )
        ]
        if not clients:
            return "本群没有匹配的服务器，请检查服务器名。"
        key = (origin, sender)
        player = ("player", origin, name.lower())
        now = time.monotonic()
        self.cooldowns = {k: t for k, t in self.cooldowns.items() if t > now}
        if any(k in self.busy or k in self.cooldowns for k in (key, player)):
            return "验证码请求过于频繁，请稍后再试。"
        self.busy.update((key, player))
        try:
            results = await asyncio.gather(*(c.binding_request(name) for c in clients))
            matches = [
                c for c, s in zip(clients, results, strict=True) if s == "online"
            ]
            if len(matches) > 1:
                names = "、".join(c.config.get("name", "") for c in matches)
                return f"多个服务器有同名玩家（{names}），请指定服务器：/绑定 {name} 服务器名"
            if not matches:
                if "login" in results:
                    return "请先在游戏内完成登录认证，再申请绑定。"
                if all(s == "offline" for s in results):
                    return f"玩家 {name} 不在线，请登录服务器后再绑定。"
                return "未找到在线玩家，部分服务器未响应或不支持验证，请稍后重试。"
            client = matches[0]
            if client.server_count > 1:
                return "该消息桥连接了多个游戏服，请管理员配置独立验证通道。"
            ttl = cfg.get("bridge_binding_code_expire", 300)
            token = client.config.get("token")
            if not token:
                return "该服务器未配置验证密钥。"
            request_id = secrets.token_hex(16)
            message = f"huaji-binding-v1:{request_id}:{name}".encode()
            digest = hmac.digest(token.encode(), message, "sha256")
            code = f"{int.from_bytes(digest[:4], 'big') % 1000000:06d}"
            deadline = time.monotonic() + cfg.get("bridge_binding_cooldown", 60)
            self.cooldowns[key] = self.cooldowns[player] = deadline
            if key in self.cancelled:
                return "绑定申请已取消。"
            self.pending.pop(key, None)
            status = await client.binding_request(name, request_id, ttl)
            if key in self.cancelled:
                return "绑定申请已取消。"
            if status not in ("sent", "queued"):
                return "验证码发送失败，请确认已登录游戏并稍后重试。"
            expires = time.monotonic() + ttl
            self.pending[key] = Challenge(client, name, expires, code)
            asyncio.get_running_loop().call_later(ttl, self._expire, key, expires)
            label = client.config.get("name") or "游戏服务器"
            return f"请查看 {label} 中 {name} 的游戏私聊，在 {ttl} 秒内发送 /验证 六位验证码。仅限本人操作。"
        finally:
            self.busy.difference_update((key, player))
            self.cancelled.discard(key)

    async def verify(self, origin, sender, code):
        key = (origin, sender)
        if key in self.busy:
            return "正在处理绑定申请，请稍后再试。"
        item = self.pending.get(key)
        if not item or time.monotonic() >= item.expires:
            self.cancel(origin, sender)
            return "没有有效验证码，请先 /绑定 游戏ID。"
        if not re.fullmatch("[0-9]{6}", code) or not secrets.compare_digest(
            item.code, code
        ):
            item.attempts -= 1
            if not item.attempts:
                self.cancel(origin, sender)
                return "错误次数过多，验证码已失效。"
            return f"验证码错误，还可尝试 {item.attempts} 次。"
        # Consume before yielding. The code has now appeared in the QQ group.
        self.cancel(origin, sender)
        self.busy.add(key)
        try:
            return await self._confirm(item, origin, sender)
        finally:
            self.busy.discard(key)
            self.cancelled.discard(key)

    async def _confirm(self, item, origin, sender):
        if (
            item.client not in self.runtime.bridges
            or not matching_group(item.client, origin)
            or await item.client.binding_request(item.name) != "online"
        ):
            return "无法确认玩家仍在线并已登录，请重新申请绑定。"
        if (
            time.monotonic() >= item.expires
            or (origin, sender) in self.cancelled
            or not self.runtime.allowed(origin)
            or not self.runtime.config.get("bridge_bindings", True)
        ):
            return "验证已失效，请重新申请。"
        if self.runtime.store.bind_game_id(origin, sender, item.name, verified=True):
            return f"验证成功，已绑定 {item.name}。"
        return "绑定关系已变化，请重新查询。"
