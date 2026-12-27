import asyncio
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from huaji_port.huaji import state
from huaji_port.huaji.outbox import Outbox
from huaji_port.huaji.state import QueueFull, State


@pytest.fixture
def queue():
    with closing(State(":memory:")) as store:
        yield store


def test_namespace_is_literal_and_set_many_rolls_back_invalid_updates(queue):
    queue.set_many({"mc:%_:a:b": 1, "mc:%_:z": False, "mc:xx:z": 3})
    with pytest.raises(TypeError):
        queue.set_many({"mc:%_:a:b": 2, "invalid": object()})
    with queue.db:
        queue.db.execute("INSERT INTO kv VALUES ('mc:%_:broken', '{')")
    assert queue.namespace("mc:%_:") == {"a:b": 1, "z": False, "broken": None}
    with pytest.raises(ValueError):
        queue.namespace("mc")


def test_history_stream_respects_scope_order_and_budget(queue):
    for timestamp in (3, 1, 2):
        queue.record("group", str(timestamp), timestamp, "sender", "text")
    queue.record("other", "1", 1, "other", "ignored")
    rows = queue.iter_history("group", 1, 3, limit=1)
    assert next(rows) == (1, "sender", "text")
    with pytest.raises(ValueError, match="安全上限"):
        next(rows)
    assert queue.history("group", 1, 3, limit=2) == [
        (1, "sender", "text"),
        (2, "sender", "text"),
    ]


def test_history_threshold_uses_covering_index_and_half_open_range(queue):
    for timestamp in (0, 1, 2, 3):
        queue.record("group", str(timestamp), timestamp, "sender", "text")
    queue.record("other", "1", 1, "other", "ignored")
    assert queue.has_history("missing", 1, 3, 0) is True
    assert queue.has_history("group", 1, 3, 3) is False
    queries = []
    queue.db.set_trace_callback(queries.append)
    assert queue.has_history("group", 1, 3, 2) is True
    queue.db.set_trace_callback(None)
    (query,) = queries
    assert "LIMIT 1 OFFSET 1" in query
    plan = queue.db.execute("EXPLAIN QUERY PLAN " + query)
    assert any("COVERING INDEX history_time" in row[3] for row in plan)


def test_interrupted_upgrade_rolls_back_schema_and_releases_connection(tmp_path):
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE queue (
            id TEXT PRIMARY KEY, origin TEXT, text TEXT, status TEXT,
            attempts INTEGER, due REAL, created REAL)""")
        db.execute("INSERT INTO queue VALUES ('old','group','hello','pending',0,0,0)")

    class BrokenUpgrade(State):
        def _init_schema(self):
            super()._init_schema()
            connections.append(self.db)
            raise RuntimeError("simulated interruption")

    connections = []
    with pytest.raises(RuntimeError, match="interruption"):
        BrokenUpgrade(path)
    with pytest.raises(sqlite3.ProgrammingError):
        connections[0].execute("SELECT 1")
    with closing(sqlite3.connect(path)) as db:
        assert "payload" not in {
            row[1] for row in db.execute("PRAGMA table_info(queue)")
        }
    with closing(State(path)) as migrated:
        assert migrated.next_delivery() == ("old", "group", "hello", 0, None)


def test_accept_freezes_parts_and_related_state_across_restart(tmp_path):
    path = tmp_path / "queue.db"
    payload = {"minecraft_join": "token"}
    updates = {"mc-presence": {"group": "token"}, "mc-notice:token": {"active": True}}
    with closing(State(path)) as store:
        assert (
            store.accept(
                "join", "group", "入" * 2500 + "服", 10, payload, updates=updates
            )
            is True
        )

    with closing(State(path)) as store:
        assert store.bound("group")
        assert store.get("accepted:join") is True
        assert (
            store.accept(
                "join", "group", "changed", 0, {"other": 1}, updates={"mc-presence": {}}
            )
            is False
        )
        assert store.next_due() == 10
        for key, value in updates.items():
            assert store.get(key) == value
        first = ("join:0", "group", "入" * 2500, 0)
        assert store.next() == first
        assert store.next_delivery() == (*first, payload)
        store.finish("join:0", "sent")
        assert store.next_delivery() == ("join:1", "group", "服", 0, None)
        store.unbind("group")
        assert store.counts() == {"sent": 1, "cancelled": 1}
        assert store.next_due() is None
        with pytest.raises(ValueError, match="not bound"):
            store.enqueue_parts("join", "group", "again", 1)


def test_late_failure_rolls_back_binding_parts_marker_and_related_updates(queue):
    queue.set("presence", {"existing": "keep"})
    with pytest.raises(TypeError):
        queue.accept(
            "join",
            "new",
            "x" * 3000,
            0,
            updates={"presence": {"new": "token"}, "notice": object()},
        )
    assert not queue.bound("new")
    assert queue.get("presence") == {"existing": "keep"}
    assert queue.get("accepted:join") is None
    assert queue.counts() == {}
    assert queue.accept("join", "new", "retry", 0) is True


def test_competing_connections_accept_exactly_one_version(tmp_path):
    path = tmp_path / "shared.db"
    ready = Barrier(2, timeout=10)

    def submit(text):
        with closing(State(path)) as store:
            ready.wait()
            return store.accept("event", "group", text, 0, updates={"winner": text})

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(submit, ("first", "second")))
    assert sorted(results) == [False, True]
    with closing(State(path)) as store:
        winner = "first" if results[0] else "second"
        assert store.next() == ("event:0", "group", winner, 0)
        assert store.get("winner") == winner


def test_due_controls_eligibility_but_ties_keep_numeric_part_order(queue, monkeypatch):
    monkeypatch.setattr(state, "time", SimpleNamespace(time=lambda: 100))
    queue.accept("future", "group", "later", 101)
    parts = [str(i % 10) * 2500 for i in range(12)]
    queue.accept("z", "group", "".join(parts), 100)
    queue.accept("a", "group", "earlier due", 10)
    assert queue.next_due() == 10
    for index, part in enumerate(parts):
        key = f"z:{index}"
        assert queue.next() == (key, "group", part, 0)
        queue.finish(key, "sent")
    assert queue.next()[0] == "a:0"
    queue.retry("a:0", 1)
    assert queue.next_due() == 101
    assert queue.next_delivery() is None
    queue.finish("future:0", "cancelled")
    assert queue.accept("a", "group", "replacement", 0) is False
    assert queue.next_due() == 160
    queue.retry("a:0", 3)
    assert queue.next_due() is None


def test_retry_holds_only_later_parts_of_the_same_batch(tmp_path, monkeypatch):
    now = 100
    monkeypatch.setattr(state, "time", SimpleNamespace(time=lambda: now))
    path = tmp_path / "ordered.db"
    key = "push:group:a_*%:2"
    with closing(State(path)) as store:
        store.accept(key, "group", "a" * 2500 + "b" * 2500 + "end", now)
        store.accept(key + ":extra", "group", "unrelated", now)
        store.retry(key + ":0", 1)
        assert store.next()[2] == "unrelated"
        store.finish(key + ":extra:0", "sent")
        assert store.next() is None and store.next_due() == 160

    with closing(State(path)) as store:
        now = 160
        assert store.next() == (key + ":0", "group", "a" * 2500, 1)
        store.finish(key + ":0", "sent")
        assert store.next() == (key + ":1", "group", "b" * 2500, 0)
        store.retry(key + ":1", 3)
        assert store.next() is store.next_due() is None
        assert store.counts() == {"sent": 2, "failed": 2}
        assert store.db.execute(
            "SELECT attempts FROM queue WHERE id=?", (key + ":2",)
        ).fetchone() == (0,)


def test_upgrade_recovers_pending_batches_without_grouping_legacy_single_ids(tmp_path):
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE queue (
            id TEXT PRIMARY KEY, origin TEXT, text TEXT, status TEXT,
            attempts INTEGER, due REAL, created REAL, payload TEXT)""")
        db.execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("INSERT INTO kv VALUES ('accepted:old','true')")
        db.executemany(
            "INSERT INTO queue VALUES (?,'group','text','pending',?,?,42,NULL)",
            [
                ("old:0", 1, 9e9),
                ("old:1", 0, 0),
                ("single:0", 0, 0),
                ("single:1", 0, 0),
            ],
        )
    with closing(State(path)) as store:
        assert store.next()[0] == "single:0"
        store.finish("single:0", "cancelled")
        assert store.next()[0] == "single:1"
        store.finish("single:1", "sent")
        assert store.next() is None and store.next_due() == 9e9
        store.finish("old:0", "cancelled")
        assert store.counts() == {"sent": 1, "cancelled": 3}


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_upgrade_does_not_send_tail_after_terminal_first_part(tmp_path, status):
    path = tmp_path / "held.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE queue (
            id TEXT PRIMARY KEY, origin TEXT, text TEXT, status TEXT,
            attempts INTEGER, due REAL, created REAL, payload TEXT)""")
        db.execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("INSERT INTO kv VALUES ('accepted:old','true')")
        db.execute(
            "INSERT INTO queue VALUES ('old:0','g','first',?,3,100,42,NULL)", (status,)
        )
        db.execute(
            "INSERT INTO queue VALUES ('old:1','g','last','pending',0,0,42,NULL)"
        )
    with closing(State(path)) as store:
        assert store.next_delivery() is None
        assert store.counts() == {status: 2}
        assert store.db.execute(
            "SELECT attempts,due FROM queue WHERE id='old:1'"
        ).fetchone() == (0, 100)


def test_capacity_counts_only_pending_and_rejects_whole_batch(queue):
    queue.bind("group")
    with queue.db:
        queue.db.executemany(
            "INSERT INTO queue(id,origin,text,due,created) VALUES (?,'group','x',0,0)",
            ((str(i),) for i in range(999)),
        )
    with pytest.raises(QueueFull, match="queue is full"):
        queue.accept("batch", "new", "x" * 2501, 0)
    assert not queue.bound("new")
    assert queue.get("accepted:batch") is None
    queue.finish("0", "sent")
    assert queue.accept("batch", "new", "x" * 2501, 0) is True
    assert queue.accept("batch", "new", "ignored", 0) is False
    assert queue.counts()["pending"] == 1000


def test_single_enqueue_keeps_its_own_limit_and_duplicate_status(queue):
    queue.bind("group")
    for i in range(100):
        assert queue.enqueue(str(i), "group", "x") == "pending"
    with pytest.raises(QueueFull, match="queue is full"):
        queue.enqueue("another", "group", "x")
    queue.finish("0", "failed")
    assert queue.enqueue("0", "group", "x") == "failed"
    assert queue.enqueue("another", "group", "x") == "pending"


def test_pruning_sent_parts_does_not_reopen_key(queue, monkeypatch):
    clock = SimpleNamespace(time=lambda: 0)
    monkeypatch.setattr(state, "time", clock)
    queue.bind("group")
    assert queue.enqueue_parts("event", "group", "original", 0) is None
    queue.finish("event:0", "sent")
    clock.time = lambda: 8 * 86400
    queue.prune(0)
    assert queue.counts() == {}
    assert queue.accept("event", "group", "edited", 0) is False
    assert queue.next_delivery() is None


def test_local_game_keys_dedupe_only_while_rows_survive(tmp_path, monkeypatch):
    now = 100
    monkeypatch.setattr(state, "time", SimpleNamespace(time=lambda: now))
    key = "minecraft:uuid:group"
    path = tmp_path / "events.db"
    with closing(State(path)) as store:
        outbox = Outbox(store, lambda origin: origin == "group", AsyncMock(), Mock())
        assert not outbox.enqueue(key, "other", "ignored", retain_key=False)
        assert outbox.enqueue(
            key, "group", "x" * 2501, 0, updates={"event": 1}, retain_key=False
        )
        assert outbox.enqueue(
            key, "group", "duplicate", updates={"event": 2}, retain_key=False
        )
        assert store.get("event") == 1
        assert store.namespace("accepted:") == {}
        store.finish(key + ":0", "sent")
    with closing(State(path)) as store:
        now += 8 * 86400
        store.prune(0)
        assert store.next() == (key + ":1", "group", "x", 0)
        assert not store.accept(key, "group", "duplicate", 0, retain_key=False)
        store.finish(key + ":1", "sent")
        store.prune(0)
        assert store.counts() == store.namespace("accepted:") == {}


def test_delivery_alarms_keep_cutoffs_and_clear_after_acknowledgement(queue):
    now = 1_000_000
    queue.accept("slow", "group", "late", now - 300)
    assert queue.delivery_alarms(now) == (0, 0)
    assert queue.delivery_alarms(now + 1) == (1, 0)
    queue.retry("slow:0", 3)
    due = queue.db.execute("SELECT due FROM queue").fetchone()[0]
    assert queue.delivery_alarms(due + 86400) == (0, 1)
    assert queue.delivery_alarms(due + 86401) == (0, 0)
    queue.finish("slow:0", "sent")
    assert queue.delivery_alarms(due) == (0, 0)


@pytest.mark.parametrize("raw", ["{", '["not", "an object"]', b"\xff"])
def test_bad_payload_does_not_block_text_or_card_cleanup(queue, raw):
    queue.accept("bad", "group", "still deliverable", 0)
    with queue.db:
        queue.db.execute("UPDATE queue SET payload=CAST(? AS TEXT)", (raw,))
    queue.accept("good", "group", "next", 0, {"image": "keep.png"})
    assert queue.next() == ("bad:0", "group", "still deliverable", 0)
    assert queue.next_delivery() == ("bad:0", "group", "still deliverable", 0, None)
    assert queue.payload("bad:0") is None
    assert queue.card_paths() == {"keep.png"}
    queue.finish("bad:0", "sent")
    assert queue.next_delivery()[-1] == {"image": "keep.png"}


def test_migrated_mixed_queue_uses_indexes_and_accepts_new_rows(tmp_path):
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE queue (
            id TEXT PRIMARY KEY, origin TEXT, text TEXT, status TEXT,
            attempts INTEGER, due REAL, created REAL)""")
        db.executemany(
            "INSERT INTO queue VALUES (?,'group','text',?,1,0,?)",
            (
                (str(i), ("sent", "failed", "cancelled", "pending")[i % 4], 300 - i)
                for i in range(300)
            ),
        )
    with closing(State(path)) as store:
        queries = []
        store.db.set_trace_callback(queries.append)
        assert store.next_delivery() == ("299", "group", "text", 1, None)
        assert store.next_due() == 0
        store.db.set_trace_callback(None)
        assert len(queries) == 2
        for query in queries:
            plan = list(store.db.execute("EXPLAIN QUERY PLAN " + query))
            assert any("INDEX" in row[3] for row in plan)
            assert all("TEMP B-TREE" not in row[3] for row in plan)
        store.unbind("group")
        assert store.accept("new", "group", "ready", 1, {"image": "card.png"})
        assert store.enqueue("single", "group", "single") == "pending"
    with closing(State(path)) as store:
        assert store.next_delivery() == (
            "new:0",
            "group",
            "ready",
            0,
            {"image": "card.png"},
        )
        store.finish("new:0", "sent")
        assert store.next() == ("single", "group", "single", 0)


@pytest.mark.asyncio
async def test_outbox_drains_backlog_wakes_for_direct_write_and_honors_due(queue):
    delivered = asyncio.Queue()

    async def deliver(key, origin, text, payload):
        delivered.put_nowait((key, origin, text, payload))
        return "sent"

    outbox = Outbox(queue, lambda _: True, deliver, Mock())
    outbox.enqueue("later", "group", "later", time.time() + 600)
    outbox.enqueue("one", "group", "a", payload={"image": "card"})
    outbox.enqueue("two", "group", "b")
    worker = asyncio.create_task(outbox.run())
    try:
        async with asyncio.timeout(1):
            assert await delivered.get() == ("one:0", "group", "a", {"image": "card"})
            assert await delivered.get() == ("two:0", "group", "b", None)
            queue.enqueue("direct", "group", "c")
            assert (await delivered.get())[0] == "direct"
            due = time.time() + 0.05
            outbox.enqueue("timer", "group", "d", due)
            assert (await delivered.get())[0] == "timer:0"
            assert time.time() >= due
            assert queue.counts() == {"pending": 1, "sent": 4}
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_competing_drains_and_late_send_failure_cannot_revive_unbound_row(queue):
    async def fail(*args):
        await asyncio.sleep(0)
        queue.unbind("group")
        raise ConnectionError("private")

    deliver, log = AsyncMock(side_effect=fail), Mock()
    outbox = Outbox(queue, lambda _: True, deliver, log)
    outbox.enqueue("event", "group", "message")
    assert sorted(await asyncio.gather(outbox.once(), outbox.once())) == [False, True]
    deliver.assert_awaited_once()
    assert queue.counts() == {"cancelled": 1}
    assert "private" not in str(log.call_args)


@pytest.mark.asyncio
async def test_confirmation_retries_preserve_send_budget_and_part_order(
    queue, monkeypatch
):
    now = 100
    monkeypatch.setattr(state, "time", SimpleNamespace(time=lambda: now))
    deliver = AsyncMock(return_value="sent")
    outbox = Outbox(queue, lambda _: True, deliver, Mock())
    outbox.enqueue("batch", "group", "x" * 2500 + "tail", 0)
    queue.retry("batch:0", 2)  # Only one send attempt left.
    now = queue.next_due()
    outbox.enqueue("other", "group", "unrelated", 0)
    queue.db.execute("""CREATE TEMP TRIGGER reject_completion
        BEFORE UPDATE OF status ON queue WHEN NEW.status='sent' AND NEW.id='batch:0'
        BEGIN SELECT RAISE(ABORT, 'completion failed'); END""")
    assert await outbox.once()
    assert queue.next()[0] == "other:0"
    assert await outbox.once()
    for _ in range(3):
        assert queue.next() is None and queue.next_due() > now
        now = queue.next_due()
        assert queue.next()[3] == 2
        assert await outbox.once()
    queue.db.execute("DROP TRIGGER reject_completion")
    now = queue.next_due()
    assert sum(await asyncio.gather(*(outbox.once() for _ in range(3)))) == 2
    assert [call.args[0] for call in deliver.await_args_list] == [
        "batch:0",
        "other:0",
        "batch:1",
    ]
    assert queue.counts() == {"sent": 3}


@pytest.mark.asyncio
async def test_cancelled_confirmation_cannot_acknowledge_reused_key(queue, monkeypatch):
    now = 100
    monkeypatch.setattr(state, "time", SimpleNamespace(time=lambda: now))
    deliver = AsyncMock(return_value="sent")
    outbox = Outbox(queue, lambda _: True, deliver, Mock())
    outbox.enqueue("local", "group", "old", 0, retain_key=False)
    with monkeypatch.context() as patch:
        patch.setattr(queue, "finish", Mock(side_effect=sqlite3.OperationalError))
        assert await outbox.once()
    queue.unbind("group")
    now += 8 * 86400
    queue.prune(0)
    outbox.enqueue("local", "group", "new", 0, retain_key=False)
    assert await outbox.once()
    assert [call.args[2] for call in deliver.await_args_list] == ["old", "new"]


@pytest.mark.asyncio
async def test_cancelled_dependency_retries_but_worker_cancellation_propagates(queue):
    started = asyncio.Event()

    async def deliver(key, *args):
        future = asyncio.get_running_loop().create_future()
        if key == "downstream:0":
            future.cancel()
        else:
            started.set()
        await future

    outbox = Outbox(queue, lambda _: True, deliver, Mock())
    outbox.enqueue("downstream", "group", "retry", 0)
    outbox.enqueue("host", "group", "keep", 0)
    assert await outbox.once()
    assert queue.next()[0] == "host:0"
    worker = asyncio.create_task(outbox.run())
    try:
        await asyncio.wait_for(started.wait(), 1)
    finally:
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker
    assert queue.next() == ("host:0", "group", "keep", 0)
    queue.finish("host:0", "cancelled")
    assert queue.next() is None and queue.next_due() > time.time()
    assert queue.db.execute(
        "SELECT attempts FROM queue WHERE id='downstream:0'"
    ).fetchone() == (1,)


@pytest.mark.asyncio
async def test_failed_confirmation_and_retry_write_back_off_without_resending(queue):
    deliver = AsyncMock(return_value="sent")
    failed = asyncio.Event()
    outbox = Outbox(queue, lambda _: True, deliver, lambda _: failed.set())
    outbox.enqueue("event", "group", "first")
    queue.db.execute("""CREATE TEMP TRIGGER reject_all BEFORE UPDATE ON queue
        BEGIN SELECT RAISE(ABORT, 'unwritable'); END""")
    worker = asyncio.create_task(outbox.run())
    try:
        await asyncio.wait_for(failed.wait(), 1)
        queue.db.execute("DROP TRIGGER reject_all")
        outbox.enqueue("other", "group", "second")
        await asyncio.sleep(0.05)
        assert queue.next()[0] == "event:0"
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    assert await outbox.once()
    deliver.assert_awaited_once()
    assert queue.next()[0] == "other:0"
