import asyncio
import json
import os
import sqlite3
import time
from unittest.mock import AsyncMock

import aiohttp
import pytest
from aiohttp import web
from huaji_port.huaji.business import github_targets
from huaji_port.huaji.configuration import normalize
from huaji_port.huaji.github_bridge import (
    GitHubPresentation,
    build_post,
    push_summary,
    render_card,
    should_broadcast,
)
from huaji_port.huaji.runtime import Runtime
from huaji_port.huaji.services import Services
from huaji_port.huaji.state import State
from PIL import Image

ORIGIN = "bot:GroupMessage:test"


def event(kind="push"):
    body = {
        "repository": {
            "full_name": "nbtca/HuaJiBot.Py",
            "default_branch": "main",
            "private": False,
            "visibility": "public",
            "language": "Python",
            "stargazers_count": 12,
            "forks_count": 3,
            "open_issues_count": 2,
        },
        "sender": {"login": "developer", "type": "User"},
    }
    if kind == "push":
        body.update(
            ref="refs/heads/main",
            compare="https://github.com/nbtca/HuaJiBot.Py/compare/a...b",
            commits=[
                {
                    "id": "abcdef12345",
                    "message": "修复 GitHub 通知\n\n详细说明",
                    "modified": ["main.py"],
                    "added": [],
                    "removed": [],
                }
            ],
        )
    else:
        body.update(
            action="opened" if kind == "issues" else "created",
            issue={
                "number": 42,
                "title": "恢复中文卡片展示",
                "body": "## 需求\n支持 **中文**、多行和 [链接](https://example.com)\n- [x] 已完成",
                "state": "open",
                "html_url": "https://github.com/org/repo/issues/42",
            },
        )
        if kind == "issue_comment":
            body["comment"] = {
                "body": "这是新评论",
                "html_url": "https://github.com/org/repo/issues/42#issuecomment-1",
            }
    return body


@pytest.mark.parametrize(
    "kind,field,value",
    [
        ("push", "ref", "refs/heads/feature"),
        ("push", "ref", "refs/tags/v1"),
        ("issues", "action", "edited"),
        ("issues", "action", "labeled"),
        ("issue_comment", "action", "edited"),
        ("issue_comment", "action", "deleted"),
    ],
)
def test_filter_matches_original_dispatcher(kind, field, value):
    body = event(kind)
    assert should_broadcast(kind, body)
    body[field] = value
    assert not should_broadcast(kind, body)


@pytest.mark.parametrize("kind", ["push", "issues", "issue_comment"])
@pytest.mark.parametrize(
    "sender",
    [
        {"login": "automation", "type": "Bot"},
        {"login": "automation[bot]", "type": "User"},
    ],
)
def test_bots_are_filtered(kind, sender):
    body = event(kind)
    body["sender"] = sender
    assert not should_broadcast(kind, body)


def test_empty_and_dotfiles_only_pushes_are_filtered():
    body = event()
    body["commits"][0]["modified"] = [".github/workflows/ci.yml", ".gitignore"]
    assert not should_broadcast("push", body)
    body["commits"][0]["added"] = ["src/main.py"]
    assert should_broadcast("push", body)
    body["commits"] = []
    assert not should_broadcast("push", body)


@pytest.mark.parametrize(
    "path",
    [
        ".vitepress/theme/EditPage.vue",
        ".vitepress/theme/editor/codemirror.ts",
        ".storybook/main.ts",
        ".well-known/security.txt",
    ],
)
def test_application_source_in_dot_directories_is_broadcast(path):
    body = event()
    body["commits"][0]["modified"] = [path]
    assert should_broadcast("push", body)


def test_documents_pr231_merge_is_not_filtered_as_metadata():
    body = event()
    body["repository"]["full_name"] = "nbtca/documents"
    body["commits"] = [
        {
            "id": "a4335701f6111a98c3d5ededf308bd466c9d2945",
            "message": "Merge pull request #231 from nbtca/codex/fix-markdown-error-messages\n\nfix(editor): show Markdown errors beside affected lines",
            "modified": [
                ".vitepress/theme/EditPage.vue",
                ".vitepress/theme/editor/codemirror.ts",
            ],
            "added": [],
            "removed": [],
        }
    ]
    assert should_broadcast("push", body)
    assert "#231" in build_post("push", body).title


@pytest.mark.parametrize("action", ["opened", "closed", "reopened"])
def test_issue_actions_and_comment_links(action):
    body = event("issues")
    body["action"] = action
    assert should_broadcast("issues", body)
    assert "#42" in build_post("issues", body).text()
    body = event("issue_comment")
    assert build_post("issue_comment", body).url.endswith("#issuecomment-1")


def test_merge_summary_and_commit_limit():
    commits = [
        {
            "id": "merge",
            "message": "Merge pull request #123 from org/feature\n\n恢复 GitHub Bridge",
        }
    ]
    commits += [{"id": str(i) * 12, "message": f"Commit {i}\nbody"} for i in range(8)]
    number, title, subjects, hidden = push_summary(commits)
    assert number == 123 and title == "恢复 GitHub Bridge"
    assert len(subjects) == 5 and hidden == 3 and subjects[0][1] == "Commit 0"


@pytest.mark.parametrize("kind", ["push", "issues", "issue_comment"])
def test_card_renders_offline_with_chinese(tmp_path, kind):
    path = tmp_path / (kind + ".png")
    render_card(build_post(kind, event(kind)), path)
    with Image.open(path) as image:
        assert image.width == 1000 and 400 <= image.height <= 1200
        assert image.mode == "RGB"
        assert len(image.getcolors(maxcolors=1000000)) > 10


@pytest.mark.asyncio
async def test_authenticated_shortlink_caching_and_redirect_fallback(tmp_path):
    calls = []
    followed = []

    async def shorten(request):
        calls.append(dict(request.headers))
        assert await request.json() == {"url": "https://github.com/org/repo"}
        return web.json_response({"url": "https://short.example/abc"}, status=201)

    async def redirect(request):
        raise web.HTTPFound("/leak")

    async def leak(request):
        followed.append(True)
        return web.json_response({"url": "https://wrong.example"})

    app = web.Application()
    app.router.add_post("/short", shorten)
    app.router.add_post("/redirect", redirect)
    app.router.add_route("*", "/leak", leak)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    cfg = {
        "short_link": {
            "enabled": True,
            "api": f"http://127.0.0.1:{port}/short",
            "token": "test-token",
            "access_client_id": "test-id",
            "access_client_secret": "test-secret",
        }
    }
    try:
        async with aiohttp.ClientSession() as http:
            presentation = GitHubPresentation(http, cfg, tmp_path, lambda _: None)
            for _ in range(2):
                assert (
                    await presentation.shorten("https://github.com/org/repo")
                    == "https://short.example/abc"
                )
            assert len(calls) == 1
            assert calls[0]["Authorization"] == "Bearer test-token"
            assert calls[0]["CF-Access-Client-Id"] == "test-id"
            assert calls[0]["CF-Access-Client-Secret"] == "test-secret"
            cfg["short_link"]["api"] = f"http://127.0.0.1:{port}/redirect"
            assert (
                await presentation.shorten("https://github.com/other/repo")
                == "https://github.com/other/repo"
            )
            assert followed == []
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_shortlink_retries_on_transient_timeout_and_5xx(tmp_path):
    slow_attempts = 0
    flaky_attempts = 0
    bad_attempts = 0

    async def slow_then_ok(request):
        nonlocal slow_attempts
        slow_attempts += 1
        if slow_attempts == 1:
            await asyncio.sleep(0.3)
        return web.json_response({"url": "https://short.example/slow"}, status=201)

    async def error_then_ok(request):
        nonlocal flaky_attempts
        flaky_attempts += 1
        if flaky_attempts == 1:
            return web.Response(status=502, text="bad gateway")
        return web.json_response({"url": "https://short.example/flaky"}, status=201)

    async def bad_request(request):
        nonlocal bad_attempts
        bad_attempts += 1
        return web.Response(status=400, text="bad request")

    app = web.Application()
    app.router.add_post("/slow", slow_then_ok)
    app.router.add_post("/flaky", error_then_ok)
    app.router.add_post("/bad", bad_request)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    logs = []
    cfg = {
        "short_link": {
            "enabled": True,
            "api": f"http://127.0.0.1:{port}/slow",
            "token": "test-token",
        }
    }
    try:
        async with aiohttp.ClientSession() as http:
            default_presentation = GitHubPresentation(http, cfg, tmp_path, logs.append)
            assert default_presentation.short_link_timeout >= 6.0

            presentation = GitHubPresentation(
                http, cfg, tmp_path, logs.append, short_link_timeout=0.15
            )
            assert (
                await presentation.shorten(
                    "https://github.com/nbtca/nbtca-ios/pull/5#issuecomment-7370953662"
                )
                == "https://short.example/slow"
            )
            assert slow_attempts == 2

            cfg["short_link"]["api"] = f"http://127.0.0.1:{port}/flaky"
            assert (
                await presentation.shorten("https://github.com/org/repo/issues/1")
                == "https://short.example/flaky"
            )
            assert flaky_attempts == 2

            cfg["short_link"]["api"] = f"http://127.0.0.1:{port}/bad"
            assert (
                await presentation.shorten("https://github.com/org/repo/issues/2")
                == "https://github.com/org/repo/issues/2"
            )
            assert bad_attempts == 1
            assert any("400" in entry for entry in logs)
    finally:
        await runner.cleanup()


def config():
    return normalize(
        {
            "allowed_sessions": [ORIGIN],
            "extensions_json": json.dumps(
                {"github": {"enabled": True, "groups": {"default": [ORIGIN]}}}
            ),
        }
    )


@pytest.mark.asyncio
async def test_original_mq_envelope_dedupe_and_media_survive_restart(tmp_path):
    cfg = config()
    media = AsyncMock(return_value=True)
    send = AsyncMock(return_value=True)
    runtime = Runtime(cfg, None, tmp_path, send, None, lambda _: None, send_media=media)
    image = runtime.card_directory / "card.png"
    image.parent.mkdir()
    render_card(build_post("push", event()), image)
    runtime.github_presentation.card = AsyncMock(return_value=str(image))
    envelope = {
        "type": "webhook",
        "data": {
            "headers": {"X-GitHub-Event": ["push"], "X-GitHub-Delivery": ["stable-id"]},
            "body": json.dumps(event()),
        },
    }
    await runtime.github_mq_event(envelope)
    await runtime.github_mq_event(envelope)
    runtime.github_presentation.card.assert_awaited_once()
    assert runtime.store.counts() == {"pending": 1}
    await runtime.close()
    runtime = Runtime(cfg, None, tmp_path, send, None, lambda _: None, send_media=media)
    await runtime.delivery_once()
    media.assert_awaited_once()
    send.assert_not_awaited()
    assert runtime.store.counts() == {"sent": 1}
    await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke", [None, "route", "session"])
async def test_mq_partial_admission_survives_restart_and_rechecks_routes(
    tmp_path, revoke
):
    second = "bot:GroupMessage:second"
    cfg = config()
    cfg["allowed_sessions"].append(second)
    cfg["github"]["groups"]["default"] = [ORIGIN, second]
    envelope = {
        "type": "webhook",
        "data": {
            "headers": {"X-GitHub-Event": "issues", "X-GitHub-Delivery": "sample"},
            "body": event("issues"),
        },
    }
    bot = Runtime(cfg, None, tmp_path, AsyncMock(), None, print, send_media=AsyncMock())
    try:
        bot.github_presentation.shorten = AsyncMock(return_value=None)
        bot.github_presentation.card = AsyncMock(return_value="card.png")
        with bot.store.db as db:
            db.executemany(
                "INSERT INTO queue(id,origin,text,due,created) VALUES (?,?,'x',0,0)",
                ((str(i), ORIGIN) for i in range(999)),
            )
        await bot.github_mq_event(envelope)
        await bot.github_mq_event(envelope)
        await bot.retry_github(None)
        bot.github_presentation.card.assert_awaited_once()
        assert bot.store.get("accepted:github:sample:" + ORIGIN)
        assert not bot.store.get("accepted:github:sample:" + second)
        assert bot.store.deferred_count() == 1
        assert "github_deferred" in bot.health.report(time.time())["problems"]
        bot.store.finish("0", "sent")
    finally:
        await bot.close()

    if revoke == "route":
        cfg["github"]["groups"]["default"] = [ORIGIN]
    if revoke == "session":
        cfg["allowed_sessions"] = [ORIGIN]
    bot = Runtime(cfg, None, tmp_path, AsyncMock(), None, print)
    try:
        assert "card.png" in bot.store.card_paths()
        await bot.retry_github(None)
        await bot.retry_github(None)
        assert bot.store.deferred_count() == 0
        assert bot.store.counts()["pending"] == (999 if revoke else 1000)
        assert bool(bot.store.get("accepted:github:sample:" + second)) == (not revoke)
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_full_deferred_queue_persists_current_frame_before_pausing(
    tmp_path, monkeypatch
):
    from huaji_port.huaji import runtime
    from huaji_port.huaji.state import QueueFull

    monkeypatch.setattr(runtime, "_DEFERRED_LIMIT", 1)
    bot = Runtime(config(), None, tmp_path, AsyncMock(), None, print)
    bot.github_presentation.shorten = AsyncMock(return_value=None)
    bot.store.set("github-deferred:github:old:" + ORIGIN, {"origin": ORIGIN})
    full = asyncio.Event()

    def saturated(*args, **kwargs):
        full.set()
        raise QueueFull()

    monkeypatch.setattr(bot, "enqueue", saturated)
    frame = {
        "type": "webhook",
        "data": {
            "headers": {"X-GitHub-Event": "issues", "X-GitHub-Delivery": "new"},
            "body": event("issues"),
        },
    }
    task = asyncio.create_task(bot.github_mq_event(frame))
    try:
        await asyncio.wait_for(full.wait(), 2)
        assert not task.done()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await bot.close()
    store = State(tmp_path / "huaji.db")
    try:
        assert store.get("github-deferred:github:new:" + ORIGIN)["origin"] == ORIGIN
    finally:
        store.close()


@pytest.mark.asyncio
async def test_image_failure_falls_back_to_text(tmp_path):
    runtime = Runtime(
        config(),
        None,
        tmp_path,
        AsyncMock(return_value=True),
        None,
        lambda _: None,
        send_media=AsyncMock(side_effect=ConnectionError()),
    )
    image = runtime.card_directory / "test.png"
    image.parent.mkdir()
    render_card(build_post("issues", event("issues")), image)
    runtime.enqueue(
        "github:test", ORIGIN, "fallback text", payload={"image": str(image)}
    )
    await runtime.delivery_once()
    runtime.send.assert_awaited_once_with(ORIGIN, "fallback text")
    assert runtime.store.counts() == {"sent": 1}
    await runtime.close()


@pytest.mark.parametrize(
    "fields,public",
    [
        ({"private": False}, True),
        ({"visibility": "public"}, True),
        ({"private": False, "visibility": "public"}, True),
        ({}, False),
        ({"private": True}, False),
        ({"private": 0}, False),
        ({"private": "false"}, False),
        ({"visibility": "internal"}, False),
        ({"private": False, "visibility": "private"}, False),
        ({"private": False, "visibility": "internal"}, False),
        ({"private": False, "visibility": None}, False),
        ({"private": True, "visibility": "public"}, False),
        ({"private": None, "visibility": "public"}, False),
    ],
)
def test_only_unambiguously_public_repos_use_default_route(fields, public):
    body = {"repository": {"full_name": "Org/Repo", **fields}}
    cfg = {"groups": {"default": ["all"], "team": [ORIGIN]}}
    assert github_targets(body, cfg) == (["all"] if public else [])
    cfg["routes"] = {"org/repo": "team"}
    assert github_targets(body, cfg) == [ORIGIN]


@pytest.mark.asyncio
async def test_private_or_filtered_event_never_builds_card_or_shortlink(tmp_path):
    runtime = Runtime(
        config(),
        None,
        tmp_path,
        AsyncMock(),
        None,
        lambda _: None,
        send_media=AsyncMock(),
    )
    runtime.github_presentation.card = AsyncMock()
    runtime.github_presentation.shorten = AsyncMock()
    body = event()
    body["repository"]["private"] = True
    await runtime.github_event("push", body, "conflict")
    body["repository"]["visibility"] = "private"
    await runtime.github_event("push", body, "private")
    del body["repository"]["private"], body["repository"]["visibility"]
    await runtime.github_event("push", body, "unknown")
    body = event("issues")
    body["action"] = "edited"
    await runtime.github_event("issues", body, "edited")
    runtime.github_presentation.card.assert_not_awaited()
    runtime.github_presentation.shorten.assert_not_awaited()
    assert runtime.store.counts() == {}
    await runtime.close()


def test_old_queue_database_migrates_without_losing_text(tmp_path):
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE queue (id TEXT PRIMARY KEY,origin TEXT,text TEXT,status TEXT,attempts INTEGER,due REAL,created REAL)"
    )
    db.execute("INSERT INTO queue VALUES ('old','target','text','pending',0,0,0)")
    db.commit()
    db.close()
    state = State(path)
    assert state.next() == ("old", "target", "text", 0)
    assert state.payload("old") is None
    state.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["push", "issues", "issue_comment"])
async def test_image_notification_contains_only_card_and_short_link(tmp_path, kind):
    send, media = AsyncMock(return_value=True), AsyncMock(return_value=True)
    runtime = Runtime(
        config(), None, tmp_path, send, None, lambda _: None, send_media=media
    )
    image = runtime.card_directory / "card.png"
    image.parent.mkdir()
    render_card(build_post(kind, event(kind)), image)
    runtime.github_presentation.card = AsyncMock(return_value=str(image))
    runtime.github_presentation.shorten = AsyncMock(
        return_value="https://short.example/abc"
    )
    await runtime.github_event(kind, event(kind), "concise")
    assert runtime.store.next()[2] == "https://short.example/abc"
    await runtime.delivery_once()
    media.assert_awaited_once_with(ORIGIN, "https://short.example/abc", str(image))
    send.assert_not_awaited()
    assert runtime.store.counts() == {"sent": 1}
    await runtime.close()


@pytest.mark.asyncio
async def test_card_delivery_failure_preserves_short_link(tmp_path):
    send = AsyncMock(return_value=True)
    runtime = Runtime(
        config(),
        None,
        tmp_path,
        send,
        None,
        lambda _: None,
        send_media=AsyncMock(side_effect=ConnectionError()),
    )
    image = runtime.card_directory / "card.png"
    image.parent.mkdir()
    render_card(build_post("push", event()), image)
    runtime.github_presentation.card = AsyncMock(return_value=str(image))
    runtime.github_presentation.shorten = AsyncMock(
        return_value="https://short.example/abc"
    )
    await runtime.github_event("push", event(), "failed-image")
    await runtime.delivery_once()
    send.assert_awaited_once_with(ORIGIN, "https://short.example/abc")
    assert runtime.store.counts() == {"sent": 1}
    await runtime.close()


@pytest.mark.asyncio
async def test_github_websocket_normal_entry_delivers_real_card(tmp_path):
    authenticated = []

    async def handler(request):
        authenticated.append(request.headers.get("Authorization"))
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        await socket.send_json(
            {
                "type": "webhook",
                "data": {
                    "headers": {
                        "X-GitHub-Event": ["issues"],
                        "X-GitHub-Delivery": ["network-id"],
                    },
                    "body": event("issues"),
                },
            }
        )
        async for _ in socket:
            pass
        return socket

    app = web.Application()
    app.router.add_get("/", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    cfg = normalize(
        {
            "allowed_sessions": [ORIGIN],
            "extensions_json": json.dumps(
                {
                    "github": {
                        "enabled": True,
                        "address": f"ws://127.0.0.1:{port}/",
                        "token": "mq-test",
                        "groups": {"default": [ORIGIN]},
                    }
                }
            ),
        }
    )
    services = Services(cfg)
    await services.start()
    send, media = AsyncMock(return_value=True), AsyncMock(return_value=True)
    runtime = Runtime(
        cfg, services, tmp_path, send, None, lambda _: None, send_media=media
    )
    # The Markdown checkbox is a Twemoji character. Exercise the real
    # fallback renderer without contacting either public CDN.
    runtime.github_presentation.assets._download = AsyncMock(side_effect=OSError)
    try:
        await runtime.start()
        async with asyncio.timeout(10):
            while not media.await_count:
                await asyncio.sleep(0.01)
        assert authenticated == ["Bearer mq-test"]
        media.assert_awaited_once()
        with Image.open(media.await_args.args[2]) as card:
            assert card.format == "PNG"
        assert media.await_args.args[1] == event("issues")["issue"]["html_url"]
        send.assert_not_awaited()
    finally:
        await runtime.close()
        await services.close()
        await runner.cleanup()


def test_card_cleanup_preserves_referenced_pending_images(tmp_path):
    state = State(tmp_path / "q.db")
    state.bind(ORIGIN)
    directory = tmp_path / "github-cards"
    directory.mkdir()
    used, unused = directory / "used.png", directory / "unused.png"
    for path in (used, unused):
        path.write_bytes(b"old")
        os.utime(path, (time.time() - 8 * 86400,) * 2)
    state.enqueue_parts("image", ORIGIN, "notice", 0, {"image": str(used)})
    presentation = GitHubPresentation(None, {}, directory, lambda _: None)
    presentation.prune(state.card_paths())
    assert used.exists() and not unused.exists()
    state.close()
