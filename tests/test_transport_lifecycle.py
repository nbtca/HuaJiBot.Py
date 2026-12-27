import asyncio
import gc
import json
import struct
from contextlib import asynccontextmanager, closing, contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest
import pytest_asyncio
from huaji_port.huaji.minecraft import MinecraftEvents, query_players
from huaji_port.huaji.outbox import Outbox
from huaji_port.huaji.state import QueueFull, State
from huaji_port.huaji.transports import MQClient, NSQConsumer


class Socket:
    def __init__(self):
        self.closed = False
        self.incoming = asyncio.Queue()
        self.sent = asyncio.Queue()

    async def __aiter__(self):
        while (data := await self.incoming.get()) is not None:
            yield SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=data)

    async def send_json(self, value):
        self.sent.put_nowait(value)

    async def request_id(self):
        value = await asyncio.wait_for(self.sent.get(), 1)
        assert value["type"] == "get_player_list_request"
        return value["data"]["request_id"]

    def reply(self, key, name):
        self.incoming.put_nowait(
            json.dumps(
                {
                    "type": "get_player_list_response",
                    "source": {"display_name": name},
                    "data": {"request_id": key, "players": [{"name": name}]},
                }
            )
        )


@pytest_asyncio.fixture
async def bridge():
    ws = Socket()
    ready = asyncio.Event()

    @asynccontextmanager
    async def connect(*args, **kwargs):
        ready.set()
        try:
            yield ws
        finally:
            ws.closed = True

    client = MQClient(
        SimpleNamespace(ws_connect=connect),
        {"address": "ws://offline"},
        AsyncMock(),
        Mock(),
    )
    reader = asyncio.create_task(client.run())
    try:
        await asyncio.wait_for(ready.wait(), 1)
        yield client, ws, reader
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


@pytest.mark.asyncio
async def test_shared_query_keeps_all_replies_when_first_caller_cancels(bridge):
    client, ws, _ = bridge
    first, second, third = [asyncio.create_task(client.query(0.1)) for _ in range(3)]
    key = await ws.request_id()
    ws.reply(key, "A")
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert list(client.pending) == [key]
    ws.reply("unrelated", "other")
    ws.reply(key, "B")
    a, b = await asyncio.gather(second, third)
    assert [v["source"]["display_name"] for v in a] == ["A", "B"]
    assert a == b
    a[0]["data"]["players"].clear()
    assert b[0]["data"]["players"] == [{"name": "A"}]
    assert ws.sent.empty() and client.pending == {}

    fresh = asyncio.create_task(client.query(0.1))
    assert await ws.request_id() != key
    ws.reply(key, "late")
    assert await fresh == []
    assert client.pending == {}


@pytest.mark.asyncio
async def test_distinct_timeouts_and_last_waiter_cleanup(bridge):
    client, ws, _ = bridge
    long = asyncio.create_task(client.query(30))
    key = await ws.request_id()
    assert await client.query(0) == []
    assert await ws.request_id() != key
    assert list(client.pending) == [key]
    long.cancel()
    with pytest.raises(asyncio.CancelledError):
        await long
    assert client.pending == {}


@pytest.mark.asyncio
async def test_new_roster_gets_a_fresh_shared_query_and_old_keeps_partial_reply(bridge):
    client, ws, _ = bridge
    first = asyncio.create_task(client.query())
    old = await ws.request_id()
    ws.reply(old, "A")
    ready = asyncio.Event()
    client.receive.side_effect = lambda _: ready.set()
    ws.incoming.put_nowait(
        json.dumps(
            {
                "type": "active_clients_change",
                "data": {"clients": [{"headers": {"client-type": ["minecraft"]}}]},
            }
        )
    )
    ws.incoming.put_nowait('{"type":"ready"}')
    await asyncio.wait_for(ready.wait(), 1)
    shared = asyncio.gather(client.query(), client.query())
    new = await ws.request_id()
    assert new != old
    ws.reply(new, "B")
    a, b = await asyncio.wait_for(shared, 1)
    assert a == b and a[0]["source"]["display_name"] == "B"
    assert ws.sent.empty() and not first.done()
    ws.incoming.put_nowait(None)
    assert (await asyncio.wait_for(first, 1))[0]["source"]["display_name"] == "A"
    assert not client.pending and not client.server_count


@pytest.mark.asyncio
@pytest.mark.parametrize("bridge", [{}, {"name": "shared"}])
async def test_parallel_queries_keep_live_output_and_merge_matching_targets(bridge):
    started = asyncio.Barrier(3)

    async def players():
        await started.wait()
        return [
            {"source": {"display_name": "A"}, "data": {"players": [{"name": "Alex"}]}},
            {"source": {"display_name": "A"}, "data": {"players": []}},
            {"source": {"display_name": "B"}, "data": {"players": []}},
            {"data": {"players": [None]}},
        ]

    async def offline():
        await started.wait()
        raise ConnectionError("private")

    async def timeout():
        await started.wait()
        return []

    clients = [
        SimpleNamespace(config=bridge, query=players),
        SimpleNamespace(config={"name": "C"}, query=offline),
        SimpleNamespace(config={}, query=timeout),
    ]
    services = SimpleNamespace(
        minecraft=AsyncMock(return_value="A 玩家列表：\nAlex 未知 未知")
    )
    async with asyncio.timeout(2):
        result = await query_players(clients, [{"name": "A"}], services)
    services.minecraft.assert_awaited_once_with({"A": [{"name": "Alex"}]})
    assert result == (
        "A 玩家列表：\nAlex 未知 未知\nB 没有玩家在线！\n"
        "服务器：消息桥返回了无效的玩家列表。\nC：消息桥连接不可用。\n消息桥：查询超时！"
    )
    assert await query_players([], None, services) is None


@pytest.mark.asyncio
async def test_shared_send_failure_does_not_poison_retry(bridge):
    client, ws, _ = bridge
    ws.send_json = AsyncMock(side_effect=ConnectionError("write failed"))
    errors = await asyncio.gather(
        client.query(0), client.query(0), return_exceptions=True
    )
    assert all(isinstance(error, ConnectionError) for error in errors)
    ws.send_json.assert_awaited_once()
    assert client.pending == {}
    ws.send_json.side_effect = None
    assert await client.query(0) == []
    assert ws.send_json.await_count == 2


@pytest.mark.asyncio
async def test_cancel_during_failed_send_cannot_drop_retry_or_leak_error(
    bridge, monkeypatch
):
    client, ws, _ = bridge
    errors = Mock()
    monkeypatch.setattr(asyncio.get_running_loop(), "call_exception_handler", errors)
    retry = None

    async def send(value):
        nonlocal retry
        if retry is None:
            retry = asyncio.create_task(client.query(0))
            first.cancel()
            raise ConnectionError("write failed")

    ws.send_json = send
    first = asyncio.create_task(client.query(0))
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await retry == []
    first = None
    gc.collect()
    errors.assert_not_called()
    assert client.pending == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_reader", [True, False])
async def test_reader_exit_releases_all_callers_and_pending_sends(
    bridge, cancel_reader
):
    client, ws, reader = bridge
    sending = asyncio.Event()

    async def blocked_send(value):
        sending.set()
        await asyncio.Future()

    ws.send_json = blocked_send
    queries = [asyncio.create_task(client.query()) for _ in range(2)]
    await asyncio.wait_for(sending.wait(), 1)
    if cancel_reader:
        reader.cancel()
    else:
        ws.incoming.put_nowait(None)
    errors = await asyncio.wait_for(asyncio.gather(*queries, return_exceptions=True), 1)
    assert all(isinstance(error, ConnectionError) for error in errors)
    assert client.socket is None and client.pending == {}
    with pytest.raises(ConnectionError):
        await client.query()


@pytest.mark.asyncio
async def test_bad_frames_do_not_interrupt_bounded_reply_collection(bridge):
    client, ws, _ = bridge
    query = asyncio.create_task(client.query())
    key = await ws.request_id()
    ws.incoming.put_nowait("invalid-json-secret")
    ws.incoming.put_nowait("[]")
    for data in (None, [], {"request_id": []}):
        ws.incoming.put_nowait(
            json.dumps({"type": "get_player_list_response", "data": data})
        )
    ws.reply(key, ["invalid source name"])
    client.receive.side_effect = [AttributeError("invalid nested data: secret"), None]
    ws.incoming.put_nowait('{"type":"webhook","data":null}')
    ws.incoming.put_nowait('{"type":"player_chat"}')
    for i in range(101):
        ws.reply(key, str(i))
    ws.incoming.put_nowait(None)
    result = await asyncio.wait_for(query, 1)
    assert [v["source"]["display_name"] for v in result] == [str(i) for i in range(100)]
    client.receive.assert_awaited_with({"type": "player_chat"})
    assert "secret" not in str(client.log.call_args_list)
    assert "reconnect" not in str(client.log.call_args_list)
    assert client.pending == {}


@contextmanager
def minecraft(path=":memory:"):
    with closing(State(path)) as store:
        yield MinecraftEvents(store, Outbox(store, bool, AsyncMock(), Mock()))


@pytest.mark.parametrize("legacy", [True, False])
def test_server_switches_keep_other_defaults_across_reload(tmp_path, legacy):
    rules = [
        {"session": "group", "disabled_events": ["Chat"]},
        {"session": "group", "disabled_events": ["PlayerDeath"]},
    ]
    if not legacy:
        for revision, rule in zip(("a", "b"), rules, strict=True):
            rule["events_revision"] = revision
    path = tmp_path / "settings.db"
    for enabled, extra in [(False, {"PlayerAchievement"}), (True, set())]:
        with minecraft(path) as events:
            events.set_event(rules, "PlayerAchievement", enabled)
        with minecraft(path) as reader:
            assert set(reader.disabled_events(rules[0])) == {"Chat"} | extra
            assert set(reader.disabled_events(rules[1])) == {"PlayerDeath"} | extra


def test_new_legacy_server_inherits_only_switches_changed_in_chat(tmp_path):
    first = {"session": "group", "disabled_events": ["Chat"]}
    added = {"session": "group", "disabled_events": ["PlayerDeath"]}
    path = tmp_path / "settings.db"
    with minecraft(path) as events:
        events.set_event([first], "JoinLeft", False)
    with minecraft(path) as reader:
        assert reader.disabled_events(added) == ["JoinLeft", "PlayerDeath"]
        reader.set_event([added, first], "JoinLeft", True)
        assert reader.disabled_events(first) == ["Chat"]
        assert reader.disabled_events(added) == ["PlayerDeath"]


def fill_queue(store, count=1000):
    with store.db:
        store.db.executemany(
            "INSERT INTO queue (id,origin,text,due,created) VALUES (?,'filler','text',0,0)",
            ((str(i),) for i in range(count)),
        )


@pytest.mark.asyncio
async def test_queue_pressure_retries_only_missing_groups_for_each_frame(bridge):
    client, ws, _ = bridge
    cfg = {"groups": [{"session": group} for group in ("A", "A", "B")]}
    chat = json.dumps({"type": "player_chat", "data": {"message": "hi"}})
    full, done = asyncio.Event(), asyncio.Event()
    with minecraft() as events:
        fill_queue(events.store, 999)

        async def receive(value):
            if value["type"] == "done":
                done.set()
                return
            try:
                events.receive(cfg, value)
            except QueueFull:
                full.set()
                raise

        client.receive = receive
        ws.incoming.put_nowait(chat)
        ws.incoming.put_nowait(chat)
        ws.incoming.put_nowait('{"type":"done"}')
        await asyncio.wait_for(full.wait(), 1)
        events.store.unbind("filler")
        await asyncio.wait_for(done.wait(), 2)
        rows = events.store.db.execute(
            "SELECT origin FROM queue WHERE status='pending' ORDER BY rowid"
        )
        assert [origin for (origin,) in rows] == ["A", "B", "A", "B"]
        assert events.store.namespace("accepted:") == {}


@pytest.mark.asyncio
async def test_full_queue_preserves_join_receipt_for_recall_after_restart(tmp_path):
    path = tmp_path / "notices.db"
    cfg = {"groups": [{"session": "group"}]}
    join = {"type": "player_join", "data": {"player_name": "Alex"}}
    with minecraft(path) as events:
        store = events.store
        fill_queue(store)
        with pytest.raises(QueueFull):
            events.receive(cfg, join)
        assert not store.namespace("mc-presence:") and not store.namespace("mc-notice:")
        store.unbind("filler")
        events.receive(cfg, join)
        key, origin, text, _, payload = store.next_delivery()
        token = payload["minecraft_join"]
        send = AsyncMock(return_value=["receipt"])
        # Retrying after saving a receipt must not send the join twice.
        for _ in range(2):
            assert await events.join(token, origin, text, send) == "sent"
        send.assert_awaited_once_with(origin, text)
        store.finish(key, "sent")
        store.db.execute("DELETE FROM queue WHERE origin='filler'")
        fill_queue(store)
        with pytest.raises(QueueFull):
            events.receive(cfg, {**join, "type": "player_quit"})
        assert not store.namespace("mc-presence:")
        assert await events.join(token, origin, text, send) == "cancelled"
        await events.retry_recalls(None)
        assert store.namespace("mc-deferred-recall:") == {token: origin}
    with minecraft(path) as recovered:
        recovered.store.unbind("filler")
        await recovered.retry_recalls(None)
        assert not recovered.store.namespace("mc-deferred-recall:")
        assert recovered.store.next_delivery()[-1] == {"minecraft_recall": token}
        recall = AsyncMock()
        await recovered.recall(token, origin, recall)
        recall.assert_awaited_once_with("group", "receipt")
        assert not recovered.store.namespace("mc-notice:")


@pytest.mark.asyncio
async def test_nsq_rejects_bad_subscription_before_connecting(monkeypatch):
    connect = AsyncMock(side_effect=AssertionError("unexpected connection"))
    monkeypatch.setattr(asyncio, "open_connection", connect)
    cfg = {"address": "localhost:4150", "topic": "valid", "channel": "bad\nname"}
    with pytest.raises(ValueError, match="topic/channel"):
        await NSQConsumer(cfg, AsyncMock(), Mock()).consume()
    connect.assert_not_awaited()


@pytest.mark.asyncio
async def test_nsq_cancel_during_persistence_closes_without_ack(monkeypatch):
    reader = asyncio.StreamReader()
    writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
    monkeypatch.setattr(
        asyncio, "open_connection", AsyncMock(return_value=(reader, writer))
    )
    body = bytes(10) + b"0123456789abcdef{}"
    for kind, raw in [(0, b"OK"), (0, b"OK"), (2, body)]:
        reader.feed_data(struct.pack(">II", len(raw) + 4, kind) + raw)
    started = asyncio.Event()

    async def persist(message_id, event):
        started.set()
        await asyncio.Future()

    cfg = {"address": "localhost:4150", "topic": "topic", "channel": "ch#ephemeral"}
    task = asyncio.create_task(NSQConsumer(cfg, persist, Mock()).consume())
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    writes = [call.args[0] for call in writer.write.call_args_list]
    assert writes[-2:] == [b"SUB topic ch#ephemeral\n", b"RDY 1\n"]
    assert not any(data.startswith((b"REQ ", b"FIN ")) for data in writes)
    writer.close.assert_called_once()
    writer.wait_closed.assert_awaited_once()
