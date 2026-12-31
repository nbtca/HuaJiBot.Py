import pytest
from test_documents import GROUP, page
from test_documents import bot as bot

pytestmark = pytest.mark.asyncio


async def test_membership_excerpts_cover_both_audiences_and_application_rules(bot):
    bot.runtime.documents.source.load.return_value = [
        page(
            "about/join",
            "# 加入我们\n欢迎任何人。\n## 本校学生\n招新以当届安排为准。\n## 开源贡献\n校外可以参与项目。",
        )
    ]
    await bot.dispatch("ai", "怎么入会？", GROUP, "u")
    prompt = bot.generate.await_args.args[1]
    assert "当届安排" in prompt and "校外可以参与项目" in prompt


@pytest.mark.parametrize(
    "question,title,body,expected",
    [
        (
            "计协规定新人必须先交 500 元押金，是真的吗？",
            "加入我们",
            "报名方式以当届通知为准。",
            "押金",
        ),
        (
            "计协 2027 年迎新会几点开始？",
            "迎新会",
            "2025 年曾讨论迎新会的安排。",
            "2027 年",
        ),
    ],
)
async def test_missing_specific_rules_or_event_years_do_not_invite_guesses(
    bot, question, title, body, expected
):
    bot.runtime.documents.source.load.return_value = [
        page("concepts/topic", f"# {title}\n{body}")
    ]
    answer = await bot.dispatch("ai", question, GROUP, "u")
    assert "没查到" in answer and expected in answer and "/concepts/topic" in answer
    bot.generate.assert_not_awaited()


async def test_an_explicit_rule_is_preserved_when_the_source_changes(bot):
    bot.runtime.documents.source.load.return_value = [
        page("about/join", "# 加入我们\n体验活动不收押金。")
    ]
    await bot.dispatch("ai", "计协新人要交押金吗？", GROUP, "u")
    assert "体验活动不收押金" in bot.generate.await_args.args[1]


async def test_posting_guides_keep_the_review_step_within_the_excerpt_budget(bot):
    guide = (
        "# 协会博客投稿\n社员都可以投稿。\n## 投稿前先确认\n"
        + ("检查图片和格式。" * 19 + "\n") * 6
    )
    guide += "## 评审和修改\n创建 PR，维护者评审后再合并。"
    bot.runtime.documents.source.load.return_value = [page("process/post", guide)]
    await bot.dispatch("ai", "我要投稿", GROUP, "u")
    assert "维护者评审后再合并" in bot.generate.await_args.args[1]


async def test_current_booking_instructions_do_not_mix_in_historical_event_restrictions(
    bot,
):
    bot.runtime.documents.source.load.return_value = [
        page(
            "repair/index",
            "# 维修\n## 报修与工单\n在主页预约维修，登录后提交表单。\n通过维修记录查看进度。",
        ),
        page("repair/repair-day", "# 预约维修\n往届现场不修硬件。"),
    ]
    answer = await bot.dispatch("ai", "计协现在怎么预约维修？", GROUP, "u")
    prompt = bot.generate.await_args.args[1]
    assert "维修记录" in prompt and "登录后提交" in prompt and "不修硬件" not in prompt
    assert answer.endswith("/repair/")


async def test_short_posting_question_preserves_the_published_submission_sequence(bot):
    source = bot.runtime.documents.source
    for verb in ("填写", "更新"):
        line = f"投稿时{verb}文章，再创建 PR。维护者评审后合并。"
        source.load.return_value = [
            page("process/post", "# 协会博客投稿\n投稿说明\n" + line)
        ]
        answer = await bot.dispatch("ai", "我要投稿", GROUP, "member")
        assert answer == line + "\n参考资料\nhttps://docs.nbtca.space/process/post"
    bot.generate.assert_not_awaited()
