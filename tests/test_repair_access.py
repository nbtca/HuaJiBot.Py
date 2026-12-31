import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from huaji_port.huaji import saturday
from huaji_port.huaji.commands import Commands
from huaji_port.huaji.configuration import normalize
from huaji_port.huaji.routing import parse_command
from huaji_port.huaji.runtime import Runtime
from test_ai_observer import GROUP
from test_ai_observer import main as main
from test_ai_observer import observer as observer
from test_ai_observer import plugin as plugin

OTHER = "bot:GroupMessage:other"
USER = "member"
ORIGIN = "https://auth.example.org"
AUTH = {"origin": ORIGIN, "client_id": "public-client"}
TOKEN = "synthetic.private.token"


def config(auth):
    return normalize(
        {
            "allowed_sessions": [GROUP, OTHER],
            "admin_ids": ["someone-else"],
            "tickets_enabled": True,
            "extensions_json": json.dumps(
                {
                    "repair": {"reminder_sessions": [GROUP, OTHER]},
                    "saturday": auth,
                }
            ),
        }
    )


@pytest.mark.parametrize(
    "origin",
    [
        "http://example.org",
        "https://evil.test@host",
        "https://host/a",
        "https://host?key",
        "https://host#comment",
        "https://host\\@else",
        "https://host:0",
    ],
)
def test_rejects_ambiguous_or_insecure_origins(origin):
    with pytest.raises(ValueError):
        config(dict(AUTH, origin=origin))


def test_slash_required():
    assert parse_command("维修 42") is None
    assert parse_command("@bot /维修 42") is None
    assert parse_command("@nbtca-claw /维修 42") == ("repair", "42")


@pytest_asyncio.fixture
async def bot(tmp_path, monkeypatch):
    from huaji_port.huaji import repair_access

    app = web.Application()
    replies = []

    async def exchange(request):
        data = await request.post()
        assert data["resource"] == "https://api.nbtca.space"
        assert data["redirect_uri"] == ORIGIN + "/saturday/callback"
        assert data["grant_type"] == "authorization_code"
        assert data["client_id"] == "public-client"
        assert len(data["code_verifier"]) >= 43
        replies.append(data)
        return web.json_response(
            dict(
                access_token=TOKEN,
                token_type="Bearer",
                expires_in=600,
                scope="events:read"
                if data["code"] == "ok"
                else "events:read events:write",
            )
        )

    app.router.add_post("/token", exchange)
    async with TestServer(app) as auth, aiohttp.ClientSession() as http:
        monkeypatch.setattr(repair_access, "TOKEN_URL", str(auth.make_url("/token")))
        monkeypatch.setattr(saturday, "profile_id", AsyncMock(return_value="p" * 43))
        monkeypatch.setattr(
            saturday, "query", AsyncMock(return_value="42 号工单待审核。")
        )
        runtime = Runtime(
            config(AUTH),
            SimpleNamespace(http=http),
            tmp_path,
            AsyncMock(),
            AsyncMock(),
            print,
        )
        routes = web.Application()
        runtime.repairs.register(routes)
        async with TestClient(TestServer(routes)) as client:
            command = Commands(runtime, AsyncMock())

            async def send(arg, user=USER, group=GROUP):
                return await command.dispatch("repair", arg, group, user)

            try:
                yield SimpleNamespace(
                    rt=runtime, send=send, client=client, replies=replies
                )
            finally:
                await runtime.close()


async def start(bot):
    msg = await bot.send("绑定")
    assert USER not in msg and TOKEN not in msg
    link = msg.split(ORIGIN)[1].strip()
    redirect = await bot.client.get(link, allow_redirects=False)
    assert redirect.status == 302
    params = parse_qs(urlsplit(redirect.headers["Location"]).query)
    assert params["scope"] == ["events:read"]
    assert params["code_challenge_method"] == ["S256"]
    assert "code_verifier" not in params
    assert params["resource"] == ["https://api.nbtca.space"]
    cookie = redirect.headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=Lax" in cookie
    return params["state"][0], cookie.split(";")[0]


async def callback(bot, state, cookie, code="ok"):
    return await bot.client.get(
        "/saturday/callback",
        params={"state": state, "code": code},
        headers={"Cookie": cookie},
    )


async def begin(bot):
    state, cookie = await start(bot)
    res = await callback(bot, state, cookie)
    assert res.status == 200
    text = await res.text()
    assert TOKEN not in text and "p" * 43 not in text
    assert res.headers["Cache-Control"] == "no-store"
    assert (await callback(bot, state, cookie)).status >= 400
    return "确认 " + text.split("/维修 确认 ")[1].split()[0]


@pytest.mark.asyncio
async def test_user_login_is_bound_to_one_group_and_one_sender(bot):
    confirm = await begin(bot)
    assert "绑定" in await bot.send("42")
    assert "成功" not in await bot.send(confirm, "someone-else")
    assert "成功" not in await bot.send(confirm)
    assert not bot.rt.repairs.pending
    confirm = await begin(bot)
    assert "成功" not in await bot.send(confirm, group=OTHER)
    assert "成功" not in await bot.send(confirm)
    assert not bot.rt.repairs.pending
    confirm = await begin(bot)
    assert "成功" not in await bot.send("确认 0000")
    saturday.query.assert_not_awaited()
    assert "成功" in await bot.send(confirm)
    assert "成功" not in await bot.send(confirm)
    assert "待审核" in await bot.send("42")
    assert saturday.query.await_args.args[1:] == (TOKEN, 42)
    await bot.send("队列")
    assert saturday.query.await_args.args[1:] == (TOKEN, None)
    assert "绑定" in await bot.send("42", "someone-else")
    assert "绑定" in await bot.send("42", group=OTHER)
    assert "解绑" in await bot.send("解绑")
    assert "绑定" in await bot.send("42")
    assert saturday.query.await_count == 2


@pytest.mark.asyncio
async def test_qq_cannot_replay_an_exposed_code_even_from_an_unconfigured_group(
    bot, observer
):
    plugin, event, _, plain = observer
    plugin.runtime = bot.rt
    for template, group in [
        ("/维修 {}", "unconfigured"),
        ("/问 帮我看看 /维修 {}", GROUP),
        ("/维修 {}", GROUP),
    ]:
        confirm = await begin(bot)
        e = event(
            [plain(template.format(confirm))], origin=group, sender="not-the-owner"
        )
        await plugin.observe(e)
        assert "成功" not in await bot.send(confirm)
        assert not bot.rt.repairs.sessions
    saturday.query.assert_not_awaited()


@pytest.mark.asyncio
async def test_another_browser_opening_a_qq_link_cannot_replace_the_first_cookie(bot):
    state, cookie = await start(bot)
    sign_in = bot.rt.repairs.pending[GROUP, USER]
    second = await bot.client.get(
        "/saturday/login?request=" + sign_in.link, allow_redirects=False
    )
    second_state = parse_qs(urlsplit(second.headers["Location"]).query)["state"][0]
    second_cookie = second.headers["Set-Cookie"].split(";")[0]
    assert state != second_state and cookie.split("=")[0] != second_cookie.split("=")[0]
    assert (await callback(bot, state, second_cookie)).status == 400
    assert (await callback(bot, state, cookie)).status == 200
    assert (await callback(bot, second_state, second_cookie)).status == 400
    assert len(bot.replies) == 1


@pytest.mark.asyncio
async def test_user_can_confirm_and_revoke_during_a_slow_qq_query(bot, observer):
    plugin, event, _, plain = observer
    plugin.runtime = bot.rt
    plugin.commands = Commands(bot.rt, AsyncMock())
    plugin.gate.enter(GROUP, USER, "busy", 10)
    for i, arg in enumerate((await begin(bot), "解绑")):
        e = event([plain("/维修 " + arg)], sender=USER, message_id=str(i))
        e.plain_result = lambda text: SimpleNamespace(use_markdown=lambda enabled: text)
        await plugin.on_command(e)
        e.send.assert_awaited_once()
        assert bool(bot.rt.repairs.sessions) == (i == 0)
    assert GROUP in plugin.gate.busy
    assert "绑定" in await bot.send("42")


@pytest.mark.asyncio
async def test_browser_and_grant_checks(bot):
    state, cookie = await start(bot)
    assert (await callback(bot, state, "wrong=value")).status >= 400
    assert not bot.replies
    state, cookie = await start(bot)
    assert (await callback(bot, state, cookie, "broad")).status >= 400
    saturday.profile_id.assert_not_awaited()
    assert "绑定" in await bot.send("队列")
    assert TOKEN not in str(bot.rt.config)


@pytest.mark.asyncio
async def test_no_repair_calls_after_group_revocation(bot):
    confirm = await begin(bot)
    bot.rt.config["repair"]["reminder_sessions"].clear()
    assert "成功" not in await bot.send(confirm)
    assert "未开启" in await bot.send("42")
    saturday.query.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arg", ["42 联系方式", "通过 42", "我的报修", "0", "42 43", "-1", "9" * 30]
)
async def test_only_a_single_public_ticket_or_the_queue_can_be_read(bot, arg):
    await bot.send(await begin(bot))
    assert TOKEN not in await bot.send(arg)
    saturday.query.assert_not_awaited()


@pytest.mark.asyncio
async def test_revoking_during_query_discards_answer(bot):
    await bot.send(await begin(bot))

    async def revoke(*args):
        await bot.send("解绑")
        return "42 号工单待审核。"

    saturday.query.side_effect = revoke
    assert await bot.send("42") is None


@pytest.mark.asyncio
async def test_denied_token_requires_login_again(bot):
    await bot.send(await begin(bot))
    saturday.query.side_effect = saturday.Reauthorize
    for _ in range(2):
        assert "绑定" in await bot.send("队列")
    saturday.query.assert_awaited_once()


@pytest.mark.asyncio
async def test_ticket_management_stays_out_of_observer_and_quoted_prompts(observer):
    bot, event, at, plain = observer
    e = event([at("bot"), plain("/维修 确认 12345678")])
    await bot.observe(e)
    bot.runtime.observe.assert_not_awaited()
    bot.context.llm_generate.assert_not_awaited()
    e.message_obj.message = [
        SimpleNamespace(
            type="Reply",
            sender_id="bot",
            id="id",
            message_str="【维修查询】42 号工单待审核。",
        )
    ]
    e.message_str = e.message_obj.message_str = "/问 帮我解释一下"
    bot.runtime.config = bot.config
    bot.runtime.services = bot.services
    bot.commands = Commands(bot.runtime, bot._generate)
    await bot.on_command(e)
    bot.context.llm_generate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "snippet",
    [
        "/维修 确认 123456abcdef",
        "https://example.org/saturday/login?request=fake",
        "https://example.org/saturday/callback?code=fake",
    ],
)
async def test_pasted_login_data_stays_out_of_history_and_model_prompts(
    observer, snippet
):
    bot, event, at, plain = observer
    bot.runtime.config = bot.config
    bot.runtime.services = bot.services
    bot.commands = Commands(bot.runtime, bot._generate)
    e = event([at("bot"), plain("/问 帮我看 " + snippet)])
    await bot.observe(e)
    await bot.on_command(e)
    bot.runtime.observe.assert_not_awaited()
    bot.context.llm_generate.assert_not_awaited()
    assert "单独发送" in e.send.await_args.args[0]
