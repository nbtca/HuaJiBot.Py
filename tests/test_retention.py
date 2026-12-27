from datetime import datetime
from unittest.mock import patch

from huaji_port.huaji.state import State

DAY = 86400
NOW = datetime.fromisoformat("2026-12-26T00:30:00+08:00").timestamp()


def test_failed_content_expires_without_releasing_deduplication_key(tmp_path):
    store = State(tmp_path / "state.db")
    try:
        with patch("time.time", return_value=NOW):
            store.accept("sample", "group", "private", NOW, {"image": "card.png"})
            store.retry("sample:0", 3)
        with patch("time.time", return_value=NOW + 89 * DAY):
            store.prune(0)
            assert "card.png" in store.card_paths()
        with patch("time.time", return_value=NOW + 91 * DAY):
            store.prune(0)
            assert not store.card_paths()
            assert store.db.execute("SELECT text,status FROM queue").fetchone() == (
                "",
                "failed",
            )
            assert store.get("accepted:sample")
    finally:
        store.close()


def test_legacy_marker_gets_a_full_retention_window_after_upgrade(tmp_path):
    path = tmp_path / "state.db"
    store = State(path)
    store.bind("group")
    store.set("accepted:github:delivery", True)
    with patch("time.time", return_value=NOW):
        store.prune(0)
    store.close()

    store = State(path)
    with patch("time.time", return_value=NOW + 29 * DAY):
        store.prune(0)
        store.enqueue_parts("github:delivery", "group", "duplicate", 0)
        assert store.next() is None
    with patch("time.time", return_value=NOW + 31 * DAY):
        store.prune(0)
        store.enqueue_parts("github:delivery", "group", "new", 0)
        assert store.next()[:3] == ("github:delivery:0", "group", "new")
    store.close()


def test_later_pending_and_failed_parts_keep_the_marker(tmp_path):
    store = State(tmp_path / "state.db")
    store.bind("group")
    key = "repair:event:group12"
    with patch("time.time", return_value=NOW):
        store.enqueue_parts(key, "group", "x" * 2501, 0)
        store.finish(key + ":0", "sent")
    with patch("time.time", return_value=NOW + 8 * DAY):
        store.prune(0)
    with patch("time.time", return_value=NOW + 45 * DAY):
        store.prune(0)
        store.enqueue_parts(key, "group", "duplicate", 0)
        assert store.counts() == {"pending": 1}
        store.retry(key + ":1", 3)
        store.enqueue("other", "group", "new")
    with patch("time.time", return_value=NOW + 90 * DAY):
        store.prune(0)
        assert store.get("accepted:" + key)
        assert store.counts() == {"failed": 1, "pending": 1}
    store.close()


def test_prune_removes_only_old_daily_state_and_retired_markers(tmp_path):
    store = State(tmp_path / "state.db")
    store.bind("group")
    with patch("time.time", return_value=NOW - 40 * DAY):
        store.enqueue_parts("news:juya:2026-11-16:group", "group", "old", 0)
        store.finish("news:juya:2026-11-16:group:0", "sent")
        store.set("summary:2026-11-25:group:retry", 2)
        store.set("summary:2026-11-26:group:attempts", 3)
        store.set("repair-day:2026-11-25:group", True)
        store.set("juya:at:group", False)
        store.set("mc-notice:token", {"message_ids": ["receipt"]})
        store.set("mc-events:group", ["Chat"])
        store.set("accepted:push:group:id", True)
    with patch("time.time", return_value=NOW - 32 * DAY):
        store.prune(0)
        assert store.get("accepted:news:juya:2026-11-16:group")
    with patch("time.time", return_value=NOW):
        store.prune(0)
        assert store.get("accepted:news:juya:2026-11-16:group") is None
        assert store.get("summary:2026-11-25:group:retry") is None
        assert store.get("summary:2026-11-26:group:attempts") == 3
        assert store.get("repair-day:2026-11-25:group") is None
        assert store.get("juya:at:group") is False
        assert store.get("mc-notice:token") == {"message_ids": ["receipt"]}
        assert store.get("mc-events:group") == ["Chat"]
        assert store.get("accepted:push:group:id") is True
    store.close()
