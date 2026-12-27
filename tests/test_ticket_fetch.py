import asyncio
import json
from collections import Counter
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from huaji_port.huaji.business import (
    active_tickets,
    calendar_notifications,
    github_targets,
    member_name,
)
from huaji_port.huaji.runtime import Runtime
from huaji_port.huaji.services import TZ

API = "https://example.invalid/api"
BASE = f"{API}/events"
SINCE = datetime(2026, 11, 2, 12, tzinfo=TZ)


def page(status, offset=0):
    return f"{BASE}?status={status}&order=DESC&limit=50&offset={offset}"


def listing(event_id, created=SINCE):
    return {"eventId": event_id, "gmtCreate": created.isoformat()}


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrency", [1, 4, 8])
async def test_details_overlap_once_per_id_and_keep_listing_order(concurrency):
    calls = Counter()
    completed = []
    workers = set()
    running = peak = 0

    async def fetch(url):
        nonlocal running, peak
        calls[url] += 1
        if "?" in url:
            return [listing(i) for i in range(20)]
        workers.add(asyncio.current_task())
        event_id = int(url.rsplit("/", 1)[1])
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0)
        if event_id == 0:
            await asyncio.sleep(0)
        running -= 1
        completed.append(event_id)
        return {
            **listing(event_id),
            "status": "closed" if event_id == 7 else "accepted",
            "assignee": {
                "alias": "alice",
                "avatar": "https://example.invalid/avatar.png",
            },
        }

    tickets = await active_tickets(fetch, API + "/", SINCE, concurrency=concurrency)
    assert peak == len(workers) == concurrency
    if concurrency > 1:
        assert completed[0] != 0
    assert member_name(tickets[0]) == "alice"
    assert tickets[0]["assignee"]["avatar"] == "https://example.invalid/avatar.png"
    assert calls == Counter(
        [page("open"), page("accepted"), page("committed")]
        + [f"{BASE}/{i}" for i in range(20)]
    )
    assert [t["eventId"] for t in tickets] == [i for i in range(20) if i != 7]
    assert all(t["status"] == "accepted" for t in tickets)


@pytest.mark.asyncio
async def test_pages_use_raw_length_and_filter_before_deduplication():
    old = SINCE - timedelta(seconds=1)
    latest = SINCE + timedelta(hours=3)
    pages = {
        page("open"): [listing(i, old) for i in range(50)],
        page("open", 50): [listing("03"), listing(3)],
        page("accepted"): [listing(3)] * 50,
        page("accepted", 50): [listing(2)],
        page("committed"): [listing(1)],
    }
    calls = []

    async def fetch(url):
        calls.append(url)
        if "?" in url:
            return pages[url]
        return {
            **listing(int(url.rsplit("/", 1)[1])),
            "status": "committed",
            "logs": [{"gmtCreate": dt.isoformat()} for dt in (latest, old)],
        }

    tickets = await active_tickets(fetch, API, SINCE, 2)
    assert Counter(url for url in calls if "?" in url) == dict.fromkeys(pages, 2)
    assert [url for url in calls if "?" not in url] == [
        f"{BASE}/{i}" for i in (3, 2, 1)
    ]
    assert [t["eventId"] for t in tickets] == [3, 2, 1]
    assert all(t["last_activity"] == latest for t in tickets)


@pytest.mark.asyncio
async def test_page_shift_recovers_skipped_ticket_and_moved_stage_before_details():
    calls = Counter()

    async def fetch(url):
        calls[url] += 1
        # 101 moved to accepted after both first pages were read. The first
        # offset=50 now starts at 50 instead of 51, with no duplicate to flag it.
        if url == page("open"):
            head = 101 if calls[url] == 1 else 100
            return [listing(i) for i in range(head, head - 50, -1)]
        if url == page("open", 50):
            return [listing(50)]
        if url == page("accepted"):
            return [] if calls[url] == 1 else [listing(101)]
        if url == page("committed"):
            return []
        assert calls[page("open")] == 3
        event_id = int(url.rsplit("/", 1)[1])
        status = "accepted" if event_id == 101 else "open"
        return {**listing(event_id), "status": status}

    tickets = await active_tickets(fetch, API)
    expected = [*range(100, 49, -1), 101]
    assert [t["eventId"] for t in tickets] == expected
    assert all(calls[f"{BASE}/{i}"] == 1 for i in expected)


@pytest.mark.asyncio
async def test_unstable_filtered_pages_leave_daily_reminder_retryable(tmp_path):
    origin = "test:GroupMessage:repairs"
    config = {
        "tickets_url": API,
        "allowed_sessions": [origin],
        "news": {"enabled": False},
        "repair": {
            "reminder_enabled": True,
            "reminder_sessions": [origin],
            "since": SINCE.isoformat(),
        },
    }
    old = SINCE - timedelta(days=1)
    calls = Counter()

    async def fetch(url, ttl):
        assert ttl == 0
        calls[url] += 1
        if url == page("open"):
            return json.dumps([listing(i, old) for i in range(100, 50, -1)])
        if url == page("open", 50):
            # The first page stays identical and all rows predate the cutoff.
            return json.dumps([listing(51 - min(calls[url], 3), old)])
        assert url in (page("accepted"), page("committed"))
        return "[]"

    services = SimpleNamespace(http=None, fetch=fetch)
    bot = Runtime(config, services, tmp_path, Mock(), None, Mock())
    key = f"repair-day:{SINCE.date()}:{origin}"
    try:
        with pytest.raises(ValueError, match="工单分页持续变动"):
            await bot.repair_tick(SINCE)
        assert calls[page("open", 50)] == 3
        assert not bot.store.get(key)
        await bot.repair_tick(SINCE + timedelta(minutes=1))
        assert bot.store.get(key)
    finally:
        bot.store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "detail",
    [
        listing(1),
        {**listing(1), "status": None},
        {**listing(1), "status": " "},
        {**listing(1), "status": False},
        {"status": "closed"},
        {**listing(2), "status": "closed"},
        {**listing(2), "status": "accepted"},
        {**listing(True), "status": "open"},
        {**listing(1.9), "status": "open"},
    ],
)
async def test_invalid_detail_never_counts_as_closed_or_another_ticket(detail):
    async def fetch(url):
        if "?" in url:
            return [listing(1)] if url == page("open") else []
        return detail

    with pytest.raises(ValueError, match="Saturday (status|eventId)"):
        await active_tickets(fetch, API)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bad_page", "message"),
    [
        ({}, "Invalid Saturday list"),
        ([listing(1)] * 51, "Invalid Saturday list"),
        ([listing(1)] * 50, "工单分页超过上限"),
    ],
)
async def test_bad_or_truncated_page_never_returns_partial_results(bad_page, message):
    async def fetch(url):
        if url == page("open"):
            return [listing(1)]
        if url == page("accepted"):
            return bad_page
        assert url == page("committed")
        return []

    with pytest.raises(ValueError, match=message):
        await active_tickets(fetch, API, SINCE, max_pages=1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "detail_error", [ConnectionError, asyncio.CancelledError, None]
)
async def test_failure_or_cancellation_drains_siblings(detail_error):
    ready = asyncio.Event()
    blocked = asyncio.Event()
    started = set()
    finished = set()

    async def fetch(url):
        if "?" in url:
            return [listing(1), listing(2)] if url == page("open") else []
        started.add(url)
        if len(started) == 2:
            ready.set()
        try:
            if detail_error and url == f"{BASE}/1":
                await ready.wait()
                raise detail_error("detail failed")
            await blocked.wait()
        finally:
            await asyncio.sleep(0)
            finished.add(url)

    task = asyncio.create_task(active_tickets(fetch, API, SINCE))
    try:
        await asyncio.wait_for(ready.wait(), timeout=2)
        if detail_error is None:
            task.cancel()
        with pytest.raises(detail_error or asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)
        assert finished == started
    finally:
        blocked.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def test_calendar_reminder_boundaries_and_digest_order_per_rule():
    class Event(dict):
        def decoded(self, key):
            return self[key]

    now = SINCE  # Monday at noon
    start = now + timedelta(minutes=58)
    earlier = now - timedelta(hours=1)
    events = [
        Event(UID="c", SUMMARY="deadline", DTSTART=now.date() + timedelta(days=1)),
        Event(UID="a", SUMMARY="repair", DTSTART=start),
        Event(
            UID="b",
            SUMMARY="meeting",
            DTSTART=earlier,
            DTEND=now + timedelta(minutes=20),
        ),
        Event(UID="d", SUMMARY="next week", DTSTART=now + timedelta(days=7)),
        Event(STATUS="CANCELLED"),
    ]
    rules = [
        {"session": "all"},
        {"session": "club", "mode": "whitelist", "keywords": ["deadline"]},
    ]
    club = {"daily": True, "weekly": True, "daily_hour": 12, "weekly_hour": 12}
    jobs = list(calendar_notifications(events, rules, now, club))
    assert [job[0] for job in jobs] == [
        f"calendar:a:{start.isoformat()}:start:all",
        f"calendar:b:{earlier.isoformat()}:end:all",
        "club:daily:2026-11-02:all",
        "club:weekly:2026-11-02:all",
        "club:daily:2026-11-02:club",
        "club:weekly:2026-11-02:club",
    ]
    assert jobs[0][3] == (now - timedelta(minutes=2)).timestamp()
    assert jobs[1][3] == (now + timedelta(minutes=15)).timestamp()
    assert jobs[2][2] == jobs[4][2]
    assert "• deadline" in jobs[2][2]
    assert "1️⃣ [11月02日] repair\n2️⃣ [11月03日] deadline" in jobs[3][2]
    assert "next week" not in jobs[3][2]
    assert "1️⃣ [11月03日] deadline" in jobs[5][2]
    assert "repair" not in jobs[5][2]


@pytest.mark.parametrize("digests", [False, True])
def test_calendar_times_are_decoded_once_across_many_subscriptions(digests):
    calls = Counter()

    class Event(dict):
        def decoded(self, key):
            calls[key] += 1
            return self[key]

    events = [
        Event(
            UID=str(i),
            SUMMARY="meeting",
            DTSTART=SINCE + timedelta(hours=i),
            DTEND=SINCE + timedelta(hours=i + 1),
        )
        for i in range(30)
    ]
    rules = [
        {"session": f"group-{i}", "mode": "blacklist", "keywords": ["private"]}
        for i in range(80)
    ]
    club = {"daily": digests, "weekly": digests, "daily_hour": 12, "weekly_hour": 12}
    jobs = list(calendar_notifications(iter(events), rules, SINCE, club))
    count = 3 if digests else 1
    assert [origin for _, origin, _, _ in jobs] == [
        r["session"] for r in rules for _ in range(count)
    ]
    assert calls == {"DTSTART": len(events), "DTEND": len(events)}


def test_github_routes_ignore_case_but_private_repositories_need_a_route():
    config = {
        "routes": {"Org/Project": "team"},
        "groups": {"team": ["club"], "default": ["public"]},
    }
    repo = {"full_name": "ORG/project", "private": True}
    assert github_targets({"repository": repo}, config) == ["club"]
    assert config["routes"] == {"Org/Project": "team"}
    repo["full_name"] = "Org/Other"
    assert github_targets({"repository": repo}, config) == []
    repo["private"] = False
    assert github_targets({"repository": repo}, config) == ["public"]
