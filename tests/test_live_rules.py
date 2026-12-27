"""Offline regressions for rule changes during command and notification work."""

import json
import time
from contextlib import AsyncExitStack
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from huaji_port.huaji.commands import Commands
from huaji_port.huaji.configuration import normalize
from huaji_port.huaji.news import CACHE
from huaji_port.huaji.push_rules import PushRulesPanel
from huaji_port.huaji.runtime import Runtime
from huaji_port.huaji.services import TZ

pytestmark = pytest.mark.asyncio
A, B, REMOVED = ("bot:GroupMessage:" + name for name in ("a", "b", "removed"))
NOW = datetime(2026, 12, 26, 0, 59, tzinfo=TZ)
YESTERDAY = NOW - timedelta(days=1)


class Config(dict):
    def save_config(self):
        pass


@pytest_asyncio.fixture
async def make_bot(tmp_path):
    async with AsyncExitStack() as stack:

        def make(**extensions):
            raw = Config(
                allowed_sessions=[A, B], admin_ids=["admin"], calendar_enabled=False
            )
            raw["extensions_json"] = json.dumps(extensions)
            llm = AsyncMock(return_value="summary")
            bot = Runtime(normalize(raw), None, tmp_path, AsyncMock(), llm, Mock())
            stack.push_async_callback(bot.close)
            panel = PushRulesPanel(SimpleNamespace(config=bot.config, runtime=bot), raw)

            async def save(section, **changes):
                snapshot = panel.snapshot()
                snapshot["rules"][section].update(changes)
                await panel.save({k: snapshot[k] for k in ("rules", "revision")})

            return bot, save

        yield make


@pytest.fixture
def github(make_bot):
    groups = {"team": [A], "default": [B]}
    routes = {"Org/Repo": "team"}
    return make_bot(github=dict(enabled=True, groups=groups, routes=routes))


def issue(repo, private):
    return {
        "repository": {"full_name": repo, "private": private},
        "sender": {"login": "user"},
        "action": "opened",
        "issue": {"number": 1, "html_url": "https://example.invalid/1"},
    }


async def test_private_route_revoked_while_shortening(github):
    bot, save = github

    async def shorten(url):
        await save("github", routes={})
        return url

    bot.github_presentation.shorten = shorten
    await bot.github_event("issues", issue("Org/Repo", True), "id")
    assert bot.config["github"]["routes"] == {}
    assert bot.store.counts() == {}


@pytest.mark.parametrize("private", [True, False])
async def test_repository_route_ignores_case(github, private):
    bot, _ = github
    await bot.github_event("issues", issue("ORG/repo", private), "id")
    assert bot.store.counts() == {"pending": 1}
    assert bot.store.next()[1] == A


async def test_repair_target_revoked_during_fetch(make_bot):
    stale = NOW - timedelta(days=3)
    repair = dict(
        since="2026-01-01T00:00:00+08:00",
        reminder_enabled=True,
        hour=NOW.hour,
        reminder_sessions=[A],
    )
    bot, save = make_bot(repair=repair)

    async def tickets(since=None):
        await save("repair", reminder_sessions=[])
        return [{"eventId": 1, "status": "open", "last_activity": stale}]

    bot.tickets = tickets
    await bot.repair_tick(NOW)
    assert bot.config["repair"]["reminder_sessions"] == []
    assert bot.store.counts() == {}
    assert not bot.store.get(f"repair-day:{NOW.date()}:{A}")


@pytest.fixture
def scheduled(make_bot):
    summary = dict(
        enabled=True, scheduled=True, minute=59, sessions=[A, B], min_messages=1
    )
    bot, save = make_bot(summary=summary)
    for group in (A, B):
        bot.store.record(group, "id", YESTERDAY.timestamp(), "user", "hello")
    return bot, save


@pytest.mark.parametrize("change", ["sessions", "scheduled"])
async def test_reopening_schedule_never_restores_revoked_work(scheduled, change):
    bot, save = scheduled
    key = f"summary:{YESTERDAY.date()}:{A}"
    previous = f"summary:{(YESTERDAY - timedelta(days=1)).date()}:{A}"
    bot.enqueue(previous, A, "private" * 600)
    bot.enqueue("other", A, "unrelated")
    bot.store.set_many({key + ":attempts": 1, key + ":retry": NOW.timestamp()})
    authorized = bot.summary.consent(A, bot.allowed, scheduled=True)
    await save("summary", **{change: [B] if change == "sessions" else False})
    await save("summary", **{change: [A, B] if change == "sessions" else True})
    assert not authorized()
    assert bot.store.get(key + ":retry") is None
    await bot.summary_tick(NOW)
    assert bot.store.counts() == {"pending": 2, "cancelled": 2}
    assert not bot.store.get("accepted:" + key)
    assert bot.store.get(f"accepted:summary:{YESTERDAY.date()}:{B}")


async def test_unrelated_save_during_last_summary_minute(scheduled):
    bot, save = scheduled

    async def generate(origin, text, prompt):
        if origin == A:
            await save("calendar", enabled=True)
        return "summary"

    bot.summary.llm.side_effect = generate
    await bot.summary_tick(NOW)
    assert bot.config["calendar_enabled"]
    assert bot.store.counts() == {"pending": 2}
    for group in (A, B):
        assert bot.store.get(f"accepted:summary:{YESTERDAY.date()}:{group}")


@pytest.mark.parametrize("midflight", [False, True], ids=["before", "during"])
async def test_replacing_summary_config_disables_scheduled_work(scheduled, midflight):
    bot, _ = scheduled

    def disable(*args):
        bot.config["summary"] = {**bot.config["summary"], "enabled": False}
        return "summary"

    if midflight:
        bot.summary.llm.side_effect = disable
    else:
        disable()
    await bot.summary_tick(NOW)
    assert bot.summary.llm.await_count == int(midflight)
    assert not bot.config["summary"]["enabled"]
    assert bot.store.counts() == {}
    assert not bot.store.get(f"summary:{YESTERDAY.date()}:{A}:done")


@pytest.mark.parametrize("legacy", [True, False])
async def test_event_toggle_preserves_other_switches_per_server(make_bot, legacy):
    def client(revision, event):
        rule = dict(session=A, disabled_events=[event])
        if not legacy:
            rule["events_revision"] = revision
        return {"address": f"wss://{revision}.invalid", "groups": [rule]}

    clients = [client("one", "Chat"), client("two", "PlayerDeath")]
    bot, _ = make_bot(minecraft_clients=clients)
    # A second reader sees only committed overrides and the original defaults.
    reader, _ = make_bot(minecraft_clients=clients)
    commands = Commands(bot, None)
    status = await commands.dispatch("events", "", A, "user")
    assert "聊天：部分开启（1/2）" in status and "死亡：部分开启（1/2）" in status
    for switch, added in [("关", {"PlayerAchievement"}), ("开", set())]:
        await commands.dispatch("events", f"进度 {switch}", A, "admin")
        for runtime in (bot, reader):
            one, two = Commands(runtime, None).minecraft_rules(A)
            assert set(runtime.disabled_events(one)) == {"Chat"} | added
            assert set(runtime.disabled_events(two)) == {"PlayerDeath"} | added


async def test_disabled_news_tolerates_removed_group(make_bot):
    bot, save = make_bot(news={"enabled": False, "sessions": [REMOVED]})
    await save("calendar", enabled=True)
    assert bot.news is None and not bot.config["news"]["enabled"]
    assert not bot.allowed(REMOVED)


@pytest.mark.parametrize("bad", [REMOVED, B])
async def test_bad_legacy_subscription_is_isolated(make_bot, bad):
    bot, _ = make_bot(news={"sessions": [B] if bad == B else []})
    store = bot.store
    store.set(CACHE, {"next": time.time() + 600, "issues": {str(NOW.date()): "today"}})
    store.set("juya:at:" + A, "08:00")
    # State.set always writes valid JSON, so inject a damaged legacy row directly.
    with store.db:
        store.db.execute(
            "INSERT INTO kv(key,value) VALUES (?, '{')", ("juya:at:" + bad,)
        )
    await bot.news.tick(NOW)
    assert store.counts() == {"pending": 1}
    await bot.delivery_once()
    bot.send.assert_awaited_once_with(A, "today")
