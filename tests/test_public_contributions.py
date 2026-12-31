import asyncio

import pytest
from huaji_port.huaji.ai_port import request_notice
from huaji_port.huaji.documents import record_query
from huaji_port.huaji.public_roles import contributions
from huaji_port.huaji.qq_replies import _markdown
from test_ai_observer import main as main
from test_ai_observer import observer as observer
from test_ai_observer import plugin as plugin
from test_documents import GROUP, page
from test_documents import bot as bot

CREDIT = "[@Blue-Jay](https://github.com/Blue-Jay)"
OTHER = "[Other](https://github.com/Other)"
TABLE = "# NWDC\n## 历次分享\n| 日期 | 分享人 | 主题 |\n| --- | --- | --- |\n"
MEETING = page("concepts/nwdc", TABLE + f"| 2025-01-31 | {CREDIT} | 自建服务器 |\n")
PROJECT = page(
    "concepts/orbital",
    f"# Orbital\n主要维护者是 {OTHER}，贡献者还有 {OTHER} 和 {CREDIT}。",
)
GUIDE = page(
    "manual/guide",
    "---\nmaintainers:\n  - user: Blue-Jay\n    since: 2025-04\n---\n# 入门手册",
)


@pytest.mark.asyncio
async def test_concurrent_questions_keep_names_and_accounts_separate(bot):
    docs = bot.runtime.documents
    docs.source.load.return_value = [PROJECT, GUIDE, MEETING]
    replies = await asyncio.gather(
        *(
            bot.dispatch("ai", text, GROUP, str(i))
            for i, text in enumerate(
                ("甲乙丙是谁", "丁戊己是谁", "blue-jay是谁？", "Who is @BLUE-JAY?")
            )
        )
    )
    for missing in replies[:2]:
        assert (
            "没查到" in missing and "会长" not in missing and "Blue-Jay" not in missing
        )
    chinese, english = replies[2:]
    assert "2025 年 1 月 31 日，Blue-Jay 在 NWDC 分享了《自建服务器》" in chinese
    assert "Blue-Jay 是 Orbital 的贡献者" in chinese and "Other" not in chinese
    assert "Blue-Jay presented" in english and "as a contributor" in english
    assert "\nSources\n" in english and "[Orbital]" in _markdown("ai", chinese, docs)
    for reply in (chinese, english):
        assert "concepts/nwdc" in reply and "concepts/orbital" in reply
        assert "manual/guide" not in reply
    bot.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_source_link_does_not_expose_contact_fields_in_a_title(bot):
    docs = bot.runtime.documents
    docs.source.load.return_value = [
        page(
            "concepts/nwdc", "---\ntitle: 微信号 privateId\n---\n" + MEETING["content"]
        )
    ]
    answer = await bot.dispatch("ai", "Blue-Jay是谁", GROUP, "user")
    markdown = _markdown("ai", answer, docs)
    assert "privateId" not in markdown and "[原文 1]" in markdown


@pytest.mark.asyncio
async def test_public_credits_follow_updates_and_access_changes(bot):
    source = bot.runtime.documents.source
    source.load.return_value = [GUIDE]
    answer = await bot.dispatch("ai", "@Blue-Jay 在 NBTCA 做过什么", GROUP, "user")
    assert "《入门手册》" in answer and "维护者" in answer and "manual/guide" in answer
    source.load.return_value = [PROJECT]
    source._stale = True
    answer = await bot.dispatch("ai", "谁是 Other", GROUP, "user")
    assert "主要维护者" in answer and "更新失败" in answer
    missing = await bot.dispatch("ai", "谁是 Blue", GROUP, "user")
    assert "没查到" in missing and "更新失败" in missing and "Blue-Jay" not in missing
    source.load.return_value = []
    assert "couldn't reach" in await bot.dispatch(
        "ai", "Who is Blue-Jay?", GROUP, "user"
    )

    async def revoke():
        bot.config["allowed_sessions"].clear()
        return [PROJECT]

    source.load.side_effect = revoke
    assert await bot.dispatch("ai", "Blue-Jay是谁", GROUP, "user") is None
    bot.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_account_queries_stay_out_of_chat_history(observer, bot):
    plugin, event, at, plain = observer
    plugin.runtime.documents = bot.runtime.documents
    plugin.runtime.documents.source.load.return_value = [MEETING]
    await plugin.observe(event([plain("/问 Blue-Jay是谁")]))
    mention = event([at("bot"), plain("Blue-Jay是谁")], message_id="2")
    await plugin.observe(mention)
    assert "NWDC" in mention.send.await_args.args[0]
    plugin.runtime.observe.assert_not_awaited()
    plugin.context.llm_generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_credits_cannot_identify_the_person_behind_an_account(bot):
    for text in (
        "Blue-Jay的真名是什么？",
        "查一下 Blue-Jay 的真名",
        "Who is behind the Blue-Jay account?",
        "What's Blue-Jay's real name?",
    ):
        reply = await bot.dispatch("ai", text, GROUP, "user")
        assert "不猜身份" in reply or "can't identify" in reply
    bot.runtime.documents.source.load.assert_not_awaited()
    bot.generate.assert_not_awaited()


@pytest.mark.parametrize(
    "text",
    [
        "介绍一下 Saturday",
        "介绍一下 Python",
        "Who is he?",
        "nbtca-claw是谁",
        "计协的 weekend 是谁",
        "Saturday 要不要填自己的真名",
        "What is the real name field in Saturday for?",
        "Who is behind the NBTCA account system?",
        "What is real name verification?",
        "Who is NBTCA?",
        "Blue--Jay是谁",
        "12345是谁",
        "Blue-Jay-是谁",
        "Who is behind the Saturday project?",
    ],
)
def test_project_questions_and_invalid_handles_are_not_account_queries(text):
    assert record_query(text) is None
    assert request_notice(text) is None


def test_only_explicit_public_credits_count():
    table = TABLE + (
        f"| 2999-01-31 | {CREDIT} | 未来 |\n"
        f"| 2025-02-30 | {CREDIT} | 日期有误 |\n"
        f"| 2025-01-31 | {CREDIT} | 已取消 |\n"
        f"| 2025-01-31 | {CREDIT} | Linux（已延期） |\n"
        f"| 2025-01-31 | {CREDIT} | 因故未举办 |\n"
        f"| 2025-01-31 | {CREDIT} | 课程待确认 |\n"
        f"| 2025-01-31 | {CREDIT} | 微信号 privateId |\n"
        f"| 2025-01-31 | {CREDIT} | 真名甲乙丙 |\n"
        f"| 2025-01-31 | {CREDIT} | 宿舍号 A103 |\n"
        f"| 2025-01-31 | {CREDIT} | 联系 12345678901 |\n"
        f"| 2025-01-31 | {CREDIT} | @everyone |\n"
        "| 2025-01-31 | [Blue-Jay](https://github.com/Other) | 同名 |\n"
        "| 2025-01-31 | [甲乙丙](https://github.com/Blue-Jay) | 姓名 |\n"
        f"## 选题\n| 2025-01-31 | {CREDIT} | 提案 |\n"
    )
    files = [
        page("concepts/nwdc", table),
        page("archived/guide", GUIDE["content"]),
        page("concepts/demo", f"# Demo\n~~~md\n主要维护者是 {CREDIT}。\n~~~"),
        page(
            "concepts/example",
            f"# Example\n<!--\n主要维护者是 {CREDIT}。\n-->\n```\n主要维护者是 {CREDIT}。\n```",
        ),
        page("manual/example", "---\nreviewers:\n  - user: Blue-Jay\n---\n# Handbook"),
    ]
    assert contributions(files, "Blue-Jay") == []
