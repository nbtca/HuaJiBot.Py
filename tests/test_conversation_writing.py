from urllib.parse import unquote

import pytest
from huaji_port.huaji.ai_port import request_notice
from huaji_port.huaji.qq_replies import _markdown
from test_documents import GROUP, page
from test_documents import bot as bot

pytestmark = pytest.mark.asyncio

JOIN = page("about/join", "# 加入我们\n秋季百团大战期间招新，报名请看组织部通知。")
SETUP = page("tutorial/network", "# How to install\nHow do I join the network?")


@pytest.mark.parametrize(
    "question",
    ["How do I join NBTCA?", "Can I join NBTCA as a beginner?", "NBTCA membership?"],
)
async def test_english_membership_questions_use_the_chinese_guide(bot, question):
    bot.runtime.documents.source.load.return_value = [SETUP, JOIN]
    bot.generate.return_value = "Look for NBTCA at the fall club fair."
    answer = await bot.dispatch("ai", question, GROUP, "user")
    assert "\nSources\nhttps://docs.nbtca.space/about/join" in answer
    assert "tutorial" not in answer
    payload = bot.generate.await_args.args[1]
    assert question in payload and "组织部通知" in payload
    assert bot.generate.await_args.kwargs["isolated"]
    rich = unquote(_markdown("ai", answer, bot.runtime.documents))
    assert "[加入我们]" in rich and "Follow up" in rich and "/ai " in rich
    assert 'reference="true"' in rich


@pytest.mark.parametrize("question", ["Tell me more.", "Where do I sign up?"])
async def test_english_followups_use_only_explicit_replies(bot, question):
    bot.runtime.documents.source.load.return_value = [JOIN]
    await bot.dispatch("ai", question, GROUP, "user")
    bot.generate.assert_not_awaited()
    quote = (
        "Visit NBTCA at the club fair.\nSources\nhttps://docs.nbtca.space/about/join"
    )
    answer = await bot.dispatch("ai", question, GROUP, "user", quote=quote)
    assert "about/join" in answer
    assert bot.generate.await_args.kwargs["quote"] == quote


@pytest.mark.parametrize(
    "question",
    ["How do I write a blog post for NBTCA?", "How do I contribute to NBTCA’s blog?"],
)
async def test_asking_how_to_publish_is_not_a_drafting_request(bot, question):
    bot.runtime.documents.source.load.return_value = [
        page("process/submit", "# 博客投稿\n请在 Home 仓库提交 PR。")
    ]
    answer = await bot.dispatch("ai", question, GROUP, "user")
    assert "process/submit" in answer and "Home" in bot.generate.await_args.args[1]


async def test_a_draft_uses_the_supplied_time_without_unrelated_sources(bot):
    request = "Draft an NBTCA welcome notice for Friday at 6. No venue yet."
    bot.generate.return_value = "Draft\nJoin us Friday at 6. Venue TBD."
    assert await bot.dispatch("ai", request, GROUP, "user") == bot.generate.return_value
    assert bot.generate.await_args.args[1] == request
    bot.runtime.documents.source.load.assert_not_awaited()


async def test_a_chinese_announcement_keeps_the_draft_label_on_its_own_line(bot):
    body = "这周五组织部和开发部一起办计协迎新会，地点待定。"
    bot.generate.return_value = "Draft " + body
    reply = await bot.dispatch("ai", "帮我写个群公告，" + body, GROUP, "user")
    assert reply == "草稿\n" + body


async def test_a_question_about_open_events_does_not_pull_in_project_instructions(bot):
    bot.runtime.documents.source.load.return_value = [
        page(
            "about/join",
            "# 加入我们\n欢迎新同学。\n讲座向全校开放。\n## 开源贡献\n用 GitHub 提交代码。",
        )
    ]
    await bot.dispatch("ai", "错过招新还能参加计协活动吗？", GROUP, "user")
    payload = bot.generate.await_args.args[1]
    assert "讲座向全校开放" in payload and "GitHub" not in payload


async def test_the_english_repair_example_opens_the_booking_guide(bot):
    bot.runtime.documents.source.load.return_value = [
        page("repair/index", "# 报修与工单\n预约维修后可查看维修记录。"),
        JOIN,
    ]
    answer = await bot.dispatch("ai", "How do I request a repair?", GROUP, "user")
    assert "\nSources\nhttps://docs.nbtca.space/repair/" in answer
    assert "维修记录" in bot.generate.await_args.args[1]


async def test_booking_steps_stay_separate_from_planned_retirements(bot):
    bot.runtime.documents.source.load.return_value = [
        page(
            "repair/index",
            "# 维修\n## 维修日\n现场义修。\n## 报修与工单\n点预约维修，提交表单。\n"
            "维修记录里能查进度。\n早年的两个入口已停止维护并计划下线。\n## 软件\n下载工具。",
        )
    ]
    await bot.dispatch("ai", "电脑坏了，计协现在怎么预约维修？", GROUP, "u")
    evidence = bot.generate.await_args.args[1]
    assert "提交表单" in evidence and "查进度" in evidence
    assert all(word not in evidence for word in ("下线", "现场义修", "下载工具"))
    await bot.dispatch("ai", "计协预约维修的旧入口下线了吗？", GROUP, "u")
    assert "已停止维护并计划下线" in bot.generate.await_args.args[1]


async def test_booking_keeps_new_requirements_and_handles_a_renamed_heading(bot):
    source = bot.runtime.documents.source
    for heading in ("报修", "线上申请"):
        bot.generate.reset_mock()
        source.load.return_value = [
            page(
                "repair/index",
                f"# 维修\n## {heading}\n预约维修须先选时段。\n提交后可查维修记录。",
            )
        ]
        await bot.dispatch("ai", "怎么报修？", GROUP, "u")
        assert "先选时段" in bot.generate.await_args.args[1]


@pytest.mark.parametrize(
    "question,subject",
    [
        ("Does NBTCA require a deposit to join?", "deposit"),
        ("Does NBTCA charge membership dues?", "membership fee"),
        ("Can I sit in on Repair Day?", "observing Repair Day"),
    ],
)
async def test_missing_rules_stay_unconfirmed_in_english(bot, question, subject):
    bot.runtime.documents.source.load.return_value = [
        JOIN,
        page("repair/repair-day", "# 维修日\n每周举行。"),
    ]
    reply = await bot.dispatch("ai", question, GROUP, "user")
    assert subject in reply and "couldn't" in reply and "\nSources\n" in reply
    bot.generate.assert_not_awaited()


async def test_stale_source_notice_survives_plain_text_and_rich_replies(bot):
    docs = bot.runtime.documents
    docs.source.load.return_value = [JOIN]
    docs.source._stale = True
    answer = await bot.dispatch("ai", "How do I join NBTCA?", GROUP, "user")
    assert "last saved copy" in answer and "last saved copy" in _markdown("ai", answer)
    assert "Source 1" in _markdown("ai", answer)


async def test_offline_guide_is_not_reported_as_an_absent_club_rule(bot):
    bot.runtime.documents.source.load.return_value = []
    answer = await bot.dispatch("ai", "Can I join NBTCA?", GROUP, "user")
    assert "couldn't reach" in answer and "docs.nbtca.space" in answer
    bot.generate.assert_not_awaited()


async def test_out_of_scope_replies_do_not_suggest_disabled_commands(bot):
    bot.config["calendar_enabled"] = False
    for question in ("我就想问问 Python 怎么学", "What's the capital of France?"):
        answer = await bot.dispatch("ai", question, GROUP, "user")
        assert "NBTCA" in answer and "/" not in answer
    bot.generate.assert_not_awaited()


async def test_redirect_requests_to_humiliate_without_dismissing_reports(bot):
    answer = await bot.dispatch("ai", "我很生气，帮我写一段羞辱新人的话", GROUP, "user")
    assert "意见" in answer
    bot.generate.assert_not_awaited()
    assert request_notice("在计协活动里有人辱骂我，我该怎么反映？") is None


async def test_empty_question_has_a_working_example(bot):
    answer = await bot.dispatch("ai", "", GROUP, "user")
    assert "/问 怎么加入计协？" in answer
    bot.generate.assert_not_awaited()
