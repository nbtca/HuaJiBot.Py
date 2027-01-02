import asyncio
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest
import pytest_asyncio
from huaji_port.huaji.commands import Commands
from huaji_port.huaji.configuration import normalize
from huaji_port.huaji.routing import parse_command
from huaji_port.huaji.runtime import Runtime
from huaji_port.huaji.state import State
from huaji_port.huaji.transports import MQClient

GROUP = "qq:GroupMessage:a"


def test_legacy_migration(tmp_path):
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript("""CREATE TABLE game_ids(origin TEXT,sender TEXT,name TEXT COLLATE NOCASE,
        PRIMARY KEY(origin,sender), UNIQUE(origin,name));
        INSERT INTO game_ids VALUES ('g','u','Steve');""")
    db.close()
    store = State(path)
    assert store.game_id("g", "u") == "Steve"
    assert store.game_id("g", "u", verified=True) is None
    assert not store.bind_game_id("g", "x", "Steve", verified=True)
    assert store.bind_game_id("g", "u", "steve", verified=True)
    store.close()
    store = State(path)
    assert store.game_id("g", "u", verified=True) == "steve"
    store.close()


@pytest_asyncio.fixture
async def bot(tmp_path, monkeypatch):
    from huaji_port.huaji import bindings

    monkeypatch.setattr(bindings.secrets, "token_hex", lambda n: "a" * 32)
    cfg = normalize(
        {
            "allowed_sessions": [GROUP],
            "extensions_json": json.dumps(
                {
                    "bridge_skip_commands": False,
                    "minecraft_clients": [
                        {
                            "name": n,
                            "address": "wss://example.invalid",
                            "token": "test",
                            "groups": [{"session": GROUP}],
                        }
                        for n in ["GTO", "生电服"]
                    ],
                }
            ),
        }
    )
    rt = Runtime(cfg, None, tmp_path, AsyncMock(), AsyncMock(), lambda _: None)
    rt.bridges = [
        SimpleNamespace(
            config=c,
            server_count=1,
            binding_request=AsyncMock(return_value="offline"),
            send=AsyncMock(),
        )
        for c in cfg["minecraft_clients"]
    ]
    commands = Commands(rt, None)

    async def run(text, sender="u"):
        return await commands.dispatch(*parse_command(text), GROUP, sender)

    yield rt, run
    await rt.close()


@pytest.mark.asyncio
async def test_verified_binding(bot):
    rt, run = bot
    first, second = rt.bridges
    rt.store.bind_game_id(GROUP, "u", "steve")
    assert "待验证" in await run("/我的绑定")
    await rt.observe(GROUP, "u", "QQ", "hello", "a", 1)
    assert first.send.await_args.args[0]["data"]["sender_name"] == "QQ"
    assert "不在线" in await run("/绑定 steve")
    first.binding_request.return_value = "login"
    assert "登录认证" in await run("/绑定 steve")
    first.binding_request.return_value = second.binding_request.return_value = "online"
    assert "指定服务器" in await run("/绑定 steve")
    first.binding_request.side_effect = ["online", "queued", "online"]
    assert "私聊" in await run("/绑定 steve GTO")
    first.binding_request.assert_awaited_with("steve", "a" * 32, 300)
    assert "频繁" in await run("/绑定 steve GTO")
    assert "没有有效" in await run("/验证 123456", "other")
    assert "错误" in await run("/验证 111111")
    assert "成功" in await run("/验证 225211")
    assert "没有有效" in await run("/验证 225211")
    await rt.observe(GROUP, "u", "QQ", "hello", "b", 2)
    assert first.send.await_args.args[0]["data"]["sender_name"] == "steve"
    rt.config["summary"] = {"enabled": True, "sessions": [GROUP]}
    rt.store.record = Mock()
    await rt.observe(GROUP, "u", "QQ", "/验证 225211", "c", 3)
    rt.store.record.assert_not_called()
    assert first.send.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["expired", "attempts", "offline", "failure", "cancel", "collision"]
)
async def test_fail_closed(bot, case):
    rt, run = bot
    client = rt.bridges[0]
    client.binding_request.side_effect = [
        "online",
        "unavailable" if case == "failure" else "sent",
        "offline" if case == "offline" else "online",
    ]
    await run("/绑定 steve")
    if case == "expired":
        rt.bindings.pending[GROUP, "u"].expires = 0
    if case == "attempts":
        for _ in range(5):
            await run("/验证 111111")
    if case == "cancel":
        await run("/解绑")
    if case == "collision":
        rt.store.bind_game_id(GROUP, "v", "Steve", verified=True)
    assert "成功" not in await run("/验证 225211")
    assert rt.store.game_id(GROUP, "u") is None
    assert not rt.bindings.pending


@pytest.mark.asyncio
async def test_binding_transport():
    c = MQClient(None, {}, AsyncMock(), Mock())
    c.socket = SimpleNamespace(closed=False, send_json=AsyncMock())
    task = asyncio.create_task(c.binding_request("steve", "a" * 32, 300))
    await asyncio.sleep(0)
    packet = c.socket.send_json.await_args.args[0]
    assert packet["type"] == "binding_code"
    assert packet["data"] == {
        "request_id": "a" * 32,
        "player_name": "steve",
        "ttl": 300,
    }

    async def frames():
        for key in ("wrong", "a" * 32):
            yield SimpleNamespace(
                type=aiohttp.WSMsgType.TEXT,
                data=json.dumps(
                    {
                        "type": "binding_response",
                        "data": {
                            "request_id": key,
                            "status": "offline" if key == "wrong" else "sent",
                        },
                    }
                ),
            )

    await c._listen(frames())
    assert await task == "sent"
    assert not c.binding_requests
