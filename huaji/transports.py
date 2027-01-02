"""Original ServerlessMQ JSON protocol and NSQ v2 transport, without credentials in logs."""

import asyncio
import json
import re
import ssl
import struct
import time
import uuid
from contextlib import suppress
from copy import deepcopy

import aiohttp

from . import VERSION
from .shared_io import SharedTasks
from .state import QueueFull

SOURCE = {
    "display_name": "QQGroup",
    "name": "HuaJiBot.Py.MessageBridge",
    "version": VERSION,
}
EVENT_TYPES = {
    "player_chat": "Chat",
    "player_join": "JoinLeft",
    "player_quit": "JoinLeft",
    "player_death": "PlayerDeath",
    "player_achievement": "PlayerAchievement",
}
_NSQ_NAME = re.compile(r"[.a-zA-Z0-9_-]{1,64}(?:#ephemeral)?")
MQ_SEND_TIMEOUT = 5


def failure_kind(exc):
    kind = type(exc).__name__
    certificate = getattr(exc, "certificate_error", exc)
    code = getattr(certificate, "verify_code", None)
    if isinstance(code, int):
        return f"{kind} (verify_code={code})"
    return kind


def packet(kind, data):
    return {"type": kind, "source": SOURCE, "data": data}


class MinecraftPacket(dict):
    """Give one incoming frame a local ID that survives queue retries."""

    def __init__(self, value):
        super().__init__(value)
        self.delivery_id = uuid.uuid4().hex


def minecraft_message(value, bridge_name=None):
    kind, data = value.get("type"), value.get("data", {})
    if kind not in EVENT_TYPES:
        return None
    if not isinstance(data, dict) or not isinstance(value.get("source") or {}, dict):
        raise ValueError("Invalid Minecraft packet")
    if kind in {"player_join", "player_quit"} and not isinstance(
        data.get("player_name"), str
    ):
        raise ValueError("Missing Minecraft player name")
    source = (value.get("source") or {}).get("display_name", "Unknown")
    if bridge_name and source == "Server":
        source = bridge_name
    name = data.get("player_name", "?")
    if kind == "player_chat":
        return f"[{source}] <{name}> {data.get('message', '')}"
    if kind in {"player_join", "player_quit"}:
        return (
            f"[{source}] {name} {'加入了' if kind == 'player_join' else '离开了'}服务器"
        )
    if kind == "player_death":
        return f"[{source}] {data.get('death_message', '')}"
    if kind == "player_achievement":
        return f"[{source}] {name} 完成了进度 {data.get('name', '')} ({','.join(data.get('criteria', []))})\n{data.get('description', '')}"
    return None


def _minecraft_count(data):
    if not isinstance(data, dict) or not isinstance(data.get("clients"), list):
        return 0
    count = 0
    for client in data["clients"]:
        headers = client.get("headers") if isinstance(client, dict) else None
        kind = headers.get("client-type") if isinstance(headers, dict) else None
        if kind == ["minecraft"]:
            count += 1
        elif kind != ["IM"]:
            return 0
    return count


class FeedStatus:
    """Short connections do not restart the grace period during an outage."""

    def __init__(self):
        self.offline_since = self.unstable_since = time.time()
        self.last_connected = None

    def connected(self, now):
        self.last_connected = now
        self.offline_since = None

    def disconnected(self, now):
        if self.offline_since is None:
            if now - self.last_connected >= 30:
                self.unstable_since = now
            self.offline_since = now

    def report(self, now):
        stable = self.offline_since is None and now - self.last_connected >= 30
        return {
            "offline_since": self.offline_since,
            "last_connected": self.last_connected,
            "unstable_since": None if stable else self.unstable_since,
        }


class MQClient:
    def __init__(self, http, config, receive, log):
        self.http, self.config, self.receive, self.log = http, config, receive, log
        self.socket = None
        self.status = FeedStatus()
        self.pending = {}
        self.binding_requests = {}
        self.server_count = 0
        self.roster_revision = 0
        self._queries = SharedTasks()

    async def run(self):
        delay = 1
        while True:
            try:
                headers = {
                    "Authorization": f"Bearer {self.config.get('token', '')}",
                    "client-type": "IM",
                    "client-subtype": "QQ",
                    "client-name": SOURCE["name"],
                    "client-version": SOURCE["version"],
                    "address": self.config["address"],
                }
                async with self.http.ws_connect(
                    self.config["address"],
                    headers=headers,
                    heartbeat=30,
                    max_msg_size=2_000_000,
                ) as ws:
                    self.socket, delay = ws, 1
                    self.status.connected(time.time())
                    try:
                        await self._listen(ws)
                    finally:
                        self.socket = None
                        for future in self.binding_requests.values():
                            if not future.done():
                                future.set_result("unavailable")
                        self.status.disconnected(time.time())
                        self.server_count = 0
                        await self._queries.cancel_all()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log(f"MQ reconnect: {failure_kind(exc)}")
            await asyncio.sleep(delay)
            delay = min(60, delay * 2)

    async def _listen(self, ws):
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.ERROR:
                raise ConnectionError("MQ websocket error")
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            try:
                value = json.loads(msg.data)
                if not isinstance(value, dict) or not isinstance(
                    value.get("type"), str
                ):
                    raise ValueError("Invalid MQ packet")
                if value["type"] == "active_clients_change":
                    self.roster_revision += 1
                    self.server_count = _minecraft_count(value.get("data"))
                elif value["type"] == "binding_response":
                    data = value.get("data")
                    if isinstance(data, dict) and isinstance(
                        data.get("request_id"), str
                    ):
                        future = self.binding_requests.get(data["request_id"])
                        if future and not future.done():
                            future.set_result(data.get("status"))
                elif value["type"] == "get_player_list_response":
                    data = value.get("data")
                    if not isinstance(data, dict) or not isinstance(
                        data.get("request_id"), str
                    ):
                        raise ValueError("Invalid MQ request ID")
                    if collect := self.pending.get(data["request_id"]):
                        collect(value)
                elif value["type"] in EVENT_TYPES:
                    await self._receive_minecraft(MinecraftPacket(value))
                else:
                    await self.receive(value)
            except (
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                RecursionError,
            ) as exc:
                self.log(f"MQ packet rejected: {type(exc).__name__}")

    async def _receive_minecraft(self, value):
        # MQ cannot replay a lost frame. Pause intake and retry the same ID so
        # groups already admitted before the queue filled are not duplicated.
        while True:
            try:
                await self.receive(value)
                return
            except QueueFull:
                await asyncio.sleep(0.5)

    async def send(self, value):
        if self.socket is None or self.socket.closed:
            raise ConnectionError("MQ disconnected")
        async with asyncio.timeout(MQ_SEND_TIMEOUT):
            await self.socket.send_json(value)

    async def binding_request(self, name, request_id=None, ttl=None):
        key = request_id or uuid.uuid4().hex
        data = {"request_id": key, "player_name": name}
        if ttl is not None:
            data["ttl"] = ttl
        future = asyncio.get_running_loop().create_future()
        self.binding_requests[key] = future
        try:
            async with asyncio.timeout(5):
                await self.send(
                    packet("binding_code" if ttl is not None else "binding_probe", data)
                )
                return await future
        except (OSError, TimeoutError, aiohttp.ClientError):
            return "unavailable"
        finally:
            self.binding_requests.pop(key, None)

    async def query(self, timeout=10):
        try:
            return await self._queries.run(
                (timeout, self.roster_revision),
                self._collect_players,
                timeout,
                clone=deepcopy,
            )
        except asyncio.CancelledError:
            # The socket reader can stop the shared request independently of us.
            if asyncio.current_task().cancelling():
                raise
            raise ConnectionError("MQ disconnected") from None

    async def _collect_players(self, timeout):
        key = uuid.uuid4().hex
        revision = self.roster_revision
        replies = []
        sources = set()
        complete = asyncio.Event()

        def collect(value):
            if len(replies) >= 100:
                return
            source = value.get("source", {})
            if not isinstance(source, dict) or not isinstance(
                source.get("display_name", ""), str
            ):
                raise ValueError("Invalid Minecraft response source")
            replies.append(value)
            if not self.server_count or revision != self.roster_revision:
                return
            name = source.get("display_name")
            players = value["data"].get("players")
            if (
                name
                and isinstance(players, list)
                and all(isinstance(p, dict) for p in players)
            ):
                sources.add(name)
            if len(sources) == self.server_count:
                complete.set()

        self.pending[key] = collect
        try:
            await self.send(packet("get_player_list_request", {"request_id": key}))
            with suppress(TimeoutError):
                async with asyncio.timeout(timeout):
                    await complete.wait()
        except (asyncio.CancelledError, ConnectionError):
            # Disconnect ends collection, but replies already received are valid.
            if not replies:
                raise
        finally:
            self.pending.pop(key, None)
        return replies


async def read_nsq_frame(reader):
    size = struct.unpack(">I", await reader.readexactly(4))[0]
    if not 4 <= size <= 2_000_000:
        raise ValueError("NSQ frame size invalid")
    raw = await reader.readexactly(size)
    return struct.unpack(">I", raw[:4])[0], raw[4:]


class NSQConsumer:
    def __init__(self, config, receive, log):
        self.config, self.receive, self.log = config, receive, log
        self.status = FeedStatus()

    async def command(self, writer, name, body=None):
        writer.write(name.encode() + b"\n")
        if body is not None:
            writer.write(struct.pack(">I", len(body)) + body)
        async with asyncio.timeout(15):
            await writer.drain()

    async def response(self, reader, writer):
        while True:
            kind, raw = await asyncio.wait_for(read_nsq_frame(reader), 65)
            if kind == 0 and raw == b"_heartbeat_":
                await self.command(writer, "NOP")
                continue
            if kind != 0:
                raise ConnectionError("NSQ handshake rejected")
            return raw

    async def consume(self):
        cfg = self.config
        host, sep, port = cfg["address"].rpartition(":")
        if not sep or not host:
            raise ValueError("NSQ address must be host:port")
        topic, channel = cfg.get("topic"), cfg.get("channel")
        for name in (topic, channel):
            if not isinstance(name, str) or not _NSQ_NAME.fullmatch(name):
                raise ValueError("NSQ topic/channel invalid")
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, int(port)), 15
        )
        try:
            writer.write(b"  V2")
            identify = {
                "client_id": "huajibot-py",
                "hostname": "huajibot-py",
                "feature_negotiation": True,
                "heartbeat_interval": 30000,
                "tls_v1": bool(cfg.get("tls", False)),
            }
            await self.command(writer, "IDENTIFY", json.dumps(identify).encode())
            raw = await self.response(reader, writer)
            features = json.loads(raw) if raw.startswith(b"{") else {}
            if cfg.get("tls", False):
                if not features.get("tls_v1"):
                    raise ConnectionError("NSQ TLS unavailable")
                await writer.start_tls(
                    ssl.create_default_context(), server_hostname=host
                )
                await self.response(reader, writer)
            if features.get("auth_required"):
                await self.command(writer, "AUTH", cfg.get("secret", "").encode())
                await self.response(reader, writer)
            await self.command(writer, f"SUB {topic} {channel}")
            await self.response(reader, writer)
            await self.command(writer, "RDY 1")
            self.status.connected(time.time())
            while True:
                kind, raw = await asyncio.wait_for(read_nsq_frame(reader), 65)
                if kind == 0 and raw == b"_heartbeat_":
                    await self.command(writer, "NOP")
                elif kind == 1:
                    raise ConnectionError("NSQ error frame")
                elif kind == 2:
                    if len(raw) < 26:
                        raise ValueError("Invalid NSQ message")
                    message_id = raw[10:26].decode("ascii")
                    if not all(c in "0123456789abcdefABCDEF" for c in message_id):
                        raise ValueError("Invalid NSQ message ID")
                    try:
                        await self.receive(message_id, json.loads(raw[26:]))
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        self.log(f"NSQ retry: {type(exc).__name__}")
                        await self.command(writer, f"REQ {message_id} 5000")
                    else:
                        # Persist notifications before acknowledging the queue message.
                        await self.command(writer, f"FIN {message_id}")
                    await self.command(writer, "RDY 1")
        finally:
            self.status.disconnected(time.time())
            writer.close()
            with suppress(Exception):
                async with asyncio.timeout(5):
                    await writer.wait_closed()

    async def run(self):
        delay = 1
        while True:
            try:
                await self.consume()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log(f"NSQ reconnect: {failure_kind(exc)}")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)
