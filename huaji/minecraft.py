"""Minecraft routing, presence tracking and QQ join-message receipts."""

import asyncio
import hashlib
import json
import uuid
from collections import defaultdict

from .services import player_list
from .state import QueueFull
from .transports import EVENT_TYPES, MinecraftPacket, minecraft_message, packet

_DEFERRED = "mc-deferred-recall:"


def event_key(rule):
    key = "mc-events:" + rule["session"]
    if revision := rule.get("events_revision"):
        key += ":" + revision
    return key


def _presence_key(cfg, value):
    source = value.get("source") or {}
    identity = [
        cfg.get("address", ""),
        source.get("name", ""),
        source.get("display_name", ""),
        value["data"]["player_name"],
    ]
    return (
        "mc-presence:"
        + hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
    )


class MinecraftEvents:
    def __init__(self, store, outbox):
        self.store = store
        self.outbox = outbox
        self._deferred = store.namespace(_DEFERRED)

    def disabled_events(self, rule):
        defaults = rule.get("disabled_events", [])
        saved = self.store.get(event_key(rule), defaults)
        if isinstance(saved, list):
            return saved
        # Older rules can share one session key despite having different server
        # defaults. In this case only override switches explicitly set in chat.
        disabled = set(defaults)
        for event, enabled in saved.items():
            if enabled:
                disabled.discard(event)
            else:
                disabled.add(event)
        return sorted(disabled)

    def set_event(self, rules, event, enabled):
        groups = defaultdict(list)
        for rule in rules:
            groups[event_key(rule)].append(rule)
        changes = {}
        for key, grouped in groups.items():
            saved = self.store.get(key)
            # An unversioned session key can gain another server after a reload.
            shared = len(grouped) > 1 or not grouped[0].get("events_revision")
            if isinstance(saved, dict) or (saved is None and shared):
                changes[key] = {**(saved or {}), event: enabled}
                continue
            disabled = set(
                grouped[0].get("disabled_events", []) if saved is None else saved
            )
            if enabled:
                disabled.discard(event)
            else:
                disabled.add(event)
            changes[key] = sorted(disabled)
        self.store.set_many(changes)

    def receive(self, cfg, value):
        text = minecraft_message(value, cfg.get("name"))
        if text is None:
            return
        # Direct callers can also supply ordinary, untagged protocol dictionaries.
        delivery = (
            value.delivery_id
            if isinstance(value, MinecraftPacket)
            else uuid.uuid4().hex
        )
        kind = value["type"]
        if kind == "player_quit":
            self._quit(_presence_key(cfg, value))
        if kind == "player_join":
            presence_key = _presence_key(cfg, value)
            presence = self.store.get(presence_key, {})
        for rule in cfg.get("groups", []):
            origin = rule["session"]
            if (
                not rule.get("enabled", True)
                or not rule.get("from_client", True)
                or not self.outbox.allowed(origin)
                or EVENT_TYPES[kind] in self.disabled_events(rule)
            ):
                continue
            key = f"minecraft:{delivery}:{origin}"
            if kind != "player_join":
                self.outbox.enqueue(key, origin, text, retain_key=False)
                continue
            old = presence.get(origin)
            if old and self.store.get("mc-notice:" + old, {}).get("active"):
                continue
            token = uuid.uuid4().hex
            presence[origin] = token
            # A full queue must not leave a phantom join blocking the next event.
            self.outbox.enqueue(
                key,
                origin,
                text,
                payload={"minecraft_join": token},
                retain_key=False,
                updates={
                    presence_key: presence,
                    "mc-notice:" + token: {"active": True, "message_ids": []},
                },
            )

    def _quit(self, presence_key):
        for origin, token in self.store.get(presence_key, {}).items():
            notice_key = "mc-notice:" + token
            notice = self.store.get(notice_key, {})
            notice["active"] = False
            try:
                self._enqueue_recall(origin, token, updates={notice_key: notice})
            except QueueFull:
                # Do not leave a stale pending join active. The token also covers
                # a receipt that may still arrive from an in-flight QQ send.
                self.store.set_many({notice_key: notice, _DEFERRED + token: origin})
                self._deferred[token] = origin
        self.store.delete(presence_key)

    def _enqueue_recall(self, origin, token, updates=None):
        if not self.outbox.enqueue(
            "minecraft-recall:" + token,
            origin,
            "撤回入服提示",
            payload={"minecraft_recall": token},
            updates=updates,
        ):
            self.store.delete("mc-notice:" + token)

    async def retry_recalls(self, now):
        for token, origin in list(self._deferred.items()):
            try:
                self._enqueue_recall(origin, token)
            except QueueFull:
                break
            self.store.delete(_DEFERRED + token)
            del self._deferred[token]

    async def join(self, token, origin, text, send_receipt):
        notice_key = "mc-notice:" + token
        notice = self.store.get(notice_key, {})
        if not notice.get("active"):
            return "cancelled"
        if notice.get("message_ids"):
            # A previous attempt saved its QQ receipt before queue completion failed.
            return "sent"
        if send_receipt is None:
            return None  # Use regular text delivery on platforms without receipts.
        ids = await send_receipt(origin, text)
        if (
            not isinstance(ids, list)
            or not ids
            or any(not isinstance(x, str) or not x for x in ids)
        ):
            raise ValueError("Missing join-message receipt")
        # A quit can arrive while QQ is sending the join notice.
        notice = self.store.get(notice_key, notice)
        notice["message_ids"] = ids
        self.store.set(notice_key, notice)
        return "sent"

    async def recall(self, token, origin, recall):
        notice_key = "mc-notice:" + token
        notice = self.store.get(notice_key, {})
        ids = notice.get("message_ids", [])
        for index, message_id in enumerate(ids):
            if recall is None:
                raise RuntimeError("QQ recall adapter unavailable")
            if await recall(origin, message_id) is False:
                raise ConnectionError("QQ recall rejected")
            # Persist progress so a retry never repeats successful recalls.
            notice["message_ids"] = ids[index + 1 :]
            self.store.set(notice_key, notice)
        self.store.delete(notice_key)


def matching_group(client, origin, *, forwarding=False):
    return next(
        (
            rule
            for rule in client.config.get("groups", [])
            if rule.get("session") == origin
            and rule.get("enabled", True)
            and (not forwarding or rule.get("to_client", True))
        ),
        None,
    )


async def forward(clients, origin, sender, name, text, log):
    for client in clients:
        rule = matching_group(client, origin, forwarding=True)
        if rule is None:
            continue
        value = packet(
            "group_message",
            {
                "group_id": rule.get("legacy_group_id") or origin,
                "group_name": rule.get("name", "QQ群"),
                "sender_id": sender,
                "sender_name": name,
                "message": text,
            },
        )
        try:
            await client.send(value)
        except Exception as exc:
            log(f"Game bridge send failed: {type(exc).__name__}")


async def query_players(clients, targets, services):
    results = await asyncio.gather(
        *(c.query() for c in clients), return_exceptions=True
    )
    lines = []
    bridge_players = {}
    names = {target["name"] for target in targets or []}
    for client, batch in zip(clients, results, strict=True):
        bridge_name = client.config.get("name") or "消息桥"
        if isinstance(batch, asyncio.CancelledError):
            raise batch
        if isinstance(batch, Exception):
            lines.append(f"{bridge_name}：消息桥连接不可用。")
            continue
        if not batch:
            lines.append(f"{bridge_name}：查询超时！")
            continue
        sources = []
        for value in batch:
            source = value.get("source")
            label = source.get("display_name") if isinstance(source, dict) else None
            sources.append(label if isinstance(label, str) and label else "服务器")
        alias = client.config.get("name") if len(set(sources)) == 1 else None
        for value, source_name in zip(batch, sources, strict=True):
            name = alias or source_name
            data = value.get("data")
            players = data.get("players") if isinstance(data, dict) else None
            if not isinstance(players, list) or not all(
                isinstance(p, dict) for p in players
            ):
                lines.append(f"{name}：消息桥返回了无效的玩家列表。")
            elif name in names:
                bridge_players.setdefault(name, []).extend(players)
            else:
                lines.append(player_list(name, players))
    if targets and services:
        lines.insert(0, await services.minecraft(bridge_players))
    return "\n".join(lines) or None
