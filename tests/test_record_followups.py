import pytest
from huaji_port.huaji.qq_replies import _markdown, quote_body
from test_documents import GROUP, page
from test_documents import bot as bot
from test_public_contributions import GUIDE, MEETING, PROJECT
from test_public_roles import LECTURE, ORGANIZATION

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    "text", ["甲乙丙做过什么", "甲乙丙有什么贡献？", "甲乙丙 讲过什么"]
)
async def test_full_name_can_lead_straight_to_public_service(bot, text):
    bot.runtime.documents.source.load.return_value = [LECTURE, ORGANIZATION]
    answer = await bot.dispatch("ai", text, GROUP, "user")
    assert "DEV108" in answer and "concepts/dev108" in answer
    bot.generate.assert_not_awaited()


@pytest.mark.parametrize(
    "question",
    [
        "他做过什么",
        "她在计协做过什么？",
        "还有什么贡献",
        "能再解释一下吗",
        "他负责什么",
    ],
)
async def test_verified_office_answer_can_start_a_local_followup(bot, question):
    docs = bot.runtime.documents
    docs.source.load.return_value = [ORGANIZATION]
    office = await bot.dispatch("ai", "第16届会长是谁", GROUP, "user")
    quoted = quote_body(_markdown("ai", office, docs))
    docs.source.load.return_value = [LECTURE]
    reply = await bot.dispatch("ai", question, GROUP, "user", quote=quoted)
    assert "甲乙丙" in reply and "dev108" in reply and "会长" not in reply
    bot.generate.assert_not_awaited()


async def test_followup_reports_the_limit_of_the_record(bot):
    bot.runtime.documents.source.load.return_value = [ORGANIZATION]
    quote = "据《组织与沿革》，甲乙丙是计协 16 届会长。  组织与沿革  追问"
    answer = await bot.dispatch("ai", "他做过什么", GROUP, "user", quote=quote)
    assert "没查到" in answer and "16 届会长" in answer
    assert "about/organization" in answer
    bot.generate.assert_not_awaited()


@pytest.mark.parametrize(
    "question,expected,excluded",
    [
        ("Blue-Jay 参与过哪些项目？", "Orbital", "NWDC"),
        ("他分享过什么", "自建服务器", "Orbital"),
        ("这个账号维护了哪些文档", "入门手册", "Orbital"),
        ("What did they contribute?", "contributor", "入门手册"),
    ],
)
async def test_account_followups_select_the_requested_credits_before_truncation(
    bot, question, expected, excluded
):
    docs = bot.runtime.documents
    docs.source.load.return_value = [MEETING, PROJECT, GUIDE]
    quote = await bot.dispatch("ai", "Blue-Jay是谁", GROUP, "user")
    answer = await bot.dispatch("ai", question, GROUP, "user", quote=quote)
    assert expected in answer and excluded not in answer and "Blue-Jay" in answer
    bot.generate.assert_not_awaited()


async def test_quoted_public_answer_is_not_part_of_a_new_question(bot):
    docs = bot.runtime.documents
    docs.source.load.return_value = [
        ORGANIZATION,
        page("about/join", "# 加入我们\n欢迎加入。"),
    ]
    quote = await bot.dispatch("ai", "甲乙丙是谁", GROUP, "user")
    await bot.dispatch("ai", "怎么加入计协？", GROUP, "user", quote=quote)
    assert not bot.generate.await_args.kwargs.get("quote")
    assert "甲乙丙" not in bot.generate.await_args.args[1]


async def test_new_short_topic_takes_priority_over_the_record(bot):
    docs = bot.runtime.documents
    docs.source.load.return_value = [
        ORGANIZATION,
        page("about/join", "# 加入我们\n招新报名流程。"),
    ]
    quote = await bot.dispatch("ai", "甲乙丙是谁", GROUP, "user")
    answer = await bot.dispatch("ai", "怎么报名", GROUP, "user", quote=quote)
    assert "about/join" in answer and "甲乙丙" not in answer
    assert not bot.generate.await_args.kwargs.get("quote")


async def test_english_account_queries_keep_their_sources_and_language(bot):
    docs = bot.runtime.documents
    docs.source.load.return_value = [MEETING, PROJECT, GUIDE]
    quote = await bot.dispatch("ai", "What did Blue-Jay contribute?", GROUP, "user")
    assert "Blue-Jay" in quote and "Orbital" in quote and "Sources" in quote
    reply = await bot.dispatch(
        "ai", "What did they maintain?", GROUP, "user", quote=quote
    )
    assert "as a maintainer" in reply and "manual/guide" in reply
    bot.generate.assert_not_awaited()


async def test_attributing_activity_does_not_promote_a_cancelled_event(bot):
    bot.runtime.documents.source.load.return_value = [
        page(
            "concepts/ca103",
            "# CA103\n## 办过的一场\n"
            "2099 年 6 月 2 日晚，会长甲乙丁牵头，请回校友会的三位副会长：甲乙丙、甲乙戊、甲乙己。三人各讲一段——\n"
            "2025 年 2 月 3 日那场在教室，后来取消。主讲是甲乙丙。",
        ),
    ]
    assert "没查到" in await bot.dispatch("ai", "甲乙丙是谁", GROUP, "user")
    bot.generate.assert_not_awaited()


@pytest.mark.parametrize(
    "quote",
    [
        None,
        "听说甲乙丙参加过这届活动。",
        "据《组织与沿革》，甲乙丙是计协 16 届会长。\n据《组织与沿革》，甲乙丁是计协 15 届会长。",
        "据《组织与沿革》，16 届副会长是甲乙戊、甲乙己。",
    ],
)
async def test_no_guessing_the_subject_from_prose_or_lists(bot, quote):
    reply = await bot.dispatch("ai", "他做过什么", GROUP, "user", quote=quote)
    assert "姓名" in reply and "甲乙" not in reply
    bot.runtime.documents.source.load.assert_not_awaited()
    bot.generate.assert_not_awaited()


async def test_unverified_quotes_are_rejected_even_for_personal_followups(bot):
    assert "引用" in await bot.dispatch("ai", "他做过什么", GROUP, "user", quote="")
    bot.runtime.documents.source.load.assert_not_awaited()
    bot.generate.assert_not_awaited()


async def test_host_and_invited_speakers_have_distinct_roles(bot):
    event = page(
        "concepts/ca103",
        "# CA103\n## 办过的一场\n"
        "2023 年 6 月 2 日晚，会长甲乙丁牵头，请回校友会的三位副会长：甲乙丙、甲乙戊、甲乙己。三人各讲一段——\n"
        "- **甲乙丙**讲项目。\n- **甲乙戊**讲求职。\n- **甲乙己**讲行业。\n"
        "## 筹备\n- **甲乙庚**拟讲开发。",
    )
    bot.runtime.documents.source.load.return_value = [event, ORGANIZATION]
    speaker = await bot.dispatch("ai", "甲乙戊讲过什么", GROUP, "user")
    assert "CA103" in speaker and "2023 年 6 月 2 日" in speaker
    assert "主讲" in speaker and "甲乙丙" not in speaker and "牵头" not in speaker
    host = await bot.dispatch("ai", "甲乙丁做过什么", GROUP, "user")
    assert "牵头" in host and "CA103" in host and "主讲" not in host
    assert "没查到" in await bot.dispatch("ai", "甲乙庚是谁", GROUP, "user")
    bot.generate.assert_not_awaited()
