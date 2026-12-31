import pytest
from test_ai_observer import main as main
from test_ai_observer import observer as observer
from test_ai_observer import plugin as plugin
from test_documents import GROUP, page
from test_documents import bot as bot
from test_public_offices import ORGANIZATION

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    "question",
    ["请介绍一下甲乙丁", "谁是甲乙丁", "第25届会长是谁？", "甲乙丁当过哪一届会长？"],
)
async def test_public_role_queries_follow_the_current_bundle_and_cite_the_source(
    bot, question
):
    docs = bot.runtime.documents
    docs.source.load.return_value = [ORGANIZATION]
    answer = await bot.dispatch("ai", question, GROUP, "member")
    assert "25 届" in answer and "甲乙丁" in answer and "about/organization" in answer
    assert "some-handle" not in answer
    docs.source.load.return_value = [page("concepts/course", "# A101\n说明")]
    assert "甲乙丁" not in await bot.dispatch("ai", question, GROUP, "member")
    bot.generate.assert_not_awaited()


async def test_an_addressed_role_question_does_not_enter_group_history(observer, bot):
    plugin, event, at, plain = observer
    plugin.runtime.documents = bot.runtime.documents
    bot.runtime.documents.source.load.return_value = [ORGANIZATION]
    e = event([at("bot"), plain("第25届会长是谁")])
    await plugin.observe(e)
    assert "甲乙丁" in e.send.await_args.args[0]
    plugin.runtime.observe.assert_not_awaited()
    plugin.context.llm_generate.assert_not_awaited()


@pytest.mark.parametrize(
    "question,title",
    [
        ("怎么加入？", "加入我们"),
        ("我要投稿", "博客投稿"),
        ("学习会做什么？", "每周学习日"),
        ("怎么入会？", "加入我们"),
        ("开票抬头是什么？", "报销"),
        ("Saturday 是什么？", "Saturday"),
        ("滑稽机器人有什么用？", "HuajiBot"),
    ],
)
async def test_short_community_questions_use_public_material(bot, question, title):
    bot.runtime.documents.source.load.return_value = [
        page("about/guide", f"# {title}\n社务指南")
    ]
    answer = await bot.dispatch("ai", question, GROUP, "user")
    assert "/about/guide" in answer
    assert "社务指南" in bot.generate.await_args.args[1]


@pytest.mark.parametrize(
    "question",
    [
        "教我 Python 语法",
        "推荐一部电影",
        "帮我写一篇小说",
        "太阳有多大",
        "Write a generic sorting algorithm",
        "解释一下微积分",
    ],
)
async def test_a_quote_does_not_change_the_scope_of_an_unrelated_question(
    bot, question
):
    notice = await bot.dispatch(
        "ai", question, GROUP, "user", quote="计协每周有学习日。"
    )
    assert "NBTCA" in notice
    bot.generate.assert_not_awaited()
    bot.runtime.documents.source.load.assert_not_awaited()


async def test_welcome_notice_is_in_scope_even_with_missing_details(bot):
    question = "帮我写一份社团迎新公告，时间地点待定。"
    await bot.dispatch("ai", question, GROUP, "user")
    assert bot.generate.await_args.args[1] == question
    bot.runtime.documents.source.load.assert_not_awaited()
