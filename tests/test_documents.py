from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from huaji_port.huaji.commands import Commands
from huaji_port.huaji.configuration import normalize
from huaji_port.huaji.runtime import Runtime
from huaji_port.huaji.services import TZ
from huaji_port.huaji.summaries import SummaryError
from test_ai_observer import main as main
from test_ai_observer import observer as observer
from test_ai_observer import plugin as plugin

GROUP = "bot:GroupMessage:club"
DAY = datetime(2026, 12, 31, 10, tzinfo=TZ)


def page(path, text):
    return {"path": path + ".md", "content": text}


REPAIR = page(
    "repair/repair-day",
    "---\nmaintainers: hidden\n---\n# 维修日\n"
    "老成员会带新人练手。〔旁听方式待核实〕\n"
    '<!-- not published -->\n<Figure alt="caption" />\n'
    "```sh\necho hidden\n```\n"
    "联系 12345678901\n",
)
PAST = page("archived/2017/repair", "# 2017 年维修日\n那次活动在旧校区。")


@pytest_asyncio.fixture
async def bot(tmp_path):
    cfg = normalize({"allowed_sessions": [GROUP]})
    cfg["summary"].update(enabled=True, sessions=[GROUP], min_messages=1)
    model = AsyncMock(return_value="问一下本场的组织者。")
    rt = Runtime(cfg, SimpleNamespace(http=None), tmp_path, AsyncMock(), model, Mock())
    try:
        rt.documents.source.load = AsyncMock(return_value=[REPAIR, PAST])
        yield Commands(rt, model)
    finally:
        await rt.close()


@pytest.mark.asyncio
async def test_repair_day_uses_the_current_public_guide(bot):
    question = "第一次来义修可以旁听吗？"
    reply = await bot.dispatch("ai", question, GROUP, "user")
    assert "https://docs.nbtca.space/repair/repair-day" in reply
    assert "旧校区" not in reply
    bot.runtime.documents.source.load.assert_awaited_once_with()
    _, text, system = bot.generate.await_args.args
    assert question in text and "老成员会带新人练手" in text
    assert "待核实" in text and "旧校区" not in text
    assert "hidden" not in text and "caption" not in text
    assert "12345678901" not in text and "not published" not in text
    assert "老成员" not in system
    assert bot.generate.await_args.kwargs["isolated"]


@pytest.mark.asyncio
async def test_archive_is_labelled_and_only_used_for_history(bot):
    bot.runtime.documents.source.load.return_value = [
        PAST,
        page("archived/2022/repair", "# 维修日\n另一次维修日的地点。"),
    ]
    reply = await bot.dispatch("ai", "2017 年的维修日在哪儿办的？", GROUP, "user")
    assert "https://docs.nbtca.space/archived/2017/repair" in reply
    text = bot.generate.await_args.args[1]
    assert "旧校区" in text and "历史存档" in text
    assert "另一次" not in text


@pytest.mark.asyncio
async def test_recruitment_is_not_a_match_for_an_unrelated_guide(bot):
    bot.runtime.documents.source.load.return_value = [
        page("tutorial/windows", "# 从零开始安装系统\n请先接通电源。"),
        page("about/join", "# 加入我们\n欢迎新同学。\n当年的招新方式请留意通知。"),
    ]
    reply = await bot.dispatch("ai", "招新什么时候开始？", GROUP, "user")
    assert "about/join" in reply and "windows" not in reply
    assert "留意通知" in bot.generate.await_args.args[1]


@pytest.mark.asyncio
async def test_new_policy_is_found_in_the_body_of_a_page(bot):
    bot.runtime.documents.source.load.return_value = [
        page("process/lab", "# 工作室\n工作室周末开放。\n## 耗材清单\n激光刻刀需预约。")
    ]
    reply = await bot.dispatch("ai", "计协的激光刻刀要预约吗？", GROUP, "user")
    assert "process/lab" in reply
    assert "激光刻刀需预约" in bot.generate.await_args.args[1]


@pytest.mark.asyncio
async def test_replaces_removed_documents_and_uses_frontmatter_title(bot):
    await bot.dispatch("ai", "维修日是什么？", GROUP, "user")
    bot.runtime.documents.source.load.return_value = [
        page("about/lab", "---\ntitle: 月球实验室\n---\n周三开放。")
    ]
    reply = await bot.dispatch("ai", "NBTCA 的月球实验室什么时候开？", GROUP, "user")
    assert "/about/lab" in reply and "repair-day" not in reply
    assert "周三开放" in bot.generate.await_args.args[1]
    assert "维修日" not in bot.generate.await_args.args[1]


@pytest.mark.asyncio
async def test_quote_can_identify_the_topic_but_is_not_saved(bot):
    await bot.dispatch("ai", "能旁听吗？", GROUP, "user", quote="你可以来参加维修日。")
    assert "老成员" in bot.generate.await_args.args[1]
    assert bot.generate.await_args.kwargs["quote"] == "你可以来参加维修日。"
    await bot.dispatch("ai", "能旁听吗？", GROUP, "user")
    assert bot.generate.await_args.args[1] == "能旁听吗？"


@pytest.mark.asyncio
async def test_new_question_takes_priority_over_an_unrelated_quote(bot):
    bot.runtime.documents.source.load.return_value = [
        REPAIR,
        page("process/costs", "# 活动经费报销流程\n经费需要先审批。"),
    ]
    reply = await bot.dispatch(
        "ai",
        "义修是干什么的？",
        GROUP,
        "user",
        quote="协会的活动经费报销流程要求先审批。",
    )
    assert "/repair/repair-day" in reply and "/process/costs" not in reply


@pytest.mark.asyncio
async def test_contact_details_do_not_reach_the_model(bot):
    bot.runtime.documents.source.load.return_value = [
        page(
            "archived/2010/service",
            "# 2010 维修队电话 000-0000-0000\n当年有维修队。\n电话：0000- 000-000-0000\n邮箱 test@example.org",
        )
    ]
    await bot.dispatch("ai", "2010 年维修队的电话是什么？", GROUP, "user")
    prompt = bot.generate.await_args.args[1]
    assert "当年有维修队" in prompt
    assert "000" not in prompt and "example.org" not in prompt


@pytest.mark.asyncio
async def test_source_refresh_cannot_race_a_group_removal(bot):
    async def revoke():
        bot.config["allowed_sessions"].clear()
        return [REPAIR]

    bot.runtime.documents.source.load.side_effect = revoke
    assert await bot.dispatch("ai", "维修日是什么？", GROUP, "user") is None
    bot.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabled_unauthorized_and_unverified_requests_stay_local(bot):
    await bot.dispatch("ai", "维修日", "other", "user")
    await bot.dispatch("ai", "维修日", GROUP, "user", quote="")
    bot.config["ai_enabled"] = False
    await bot.dispatch("ai", "维修日", GROUP, "user")
    bot.runtime.documents.source.load.assert_not_awaited()
    bot.generate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("question", ["第一次来义修可以旁听吗？", "维修日能带朋友吗？"])
async def test_public_event_does_not_imply_permission_for_an_unmentioned_activity(
    bot, question
):
    bot.runtime.documents.source.load.return_value = [
        page("repair/repair-day", "# 维修日\n面向全校开放，新成员有老成员带。")
    ]
    reply = await bot.dispatch("ai", question, GROUP, "user")
    assert "确认" in reply and "repair/repair-day" in reply
    bot.generate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "question", ["美国计算机协会是什么？", "怎样写 Prompt？", "怎么创办一个社团？"]
)
async def test_unrelated_questions_skip_the_source_and_model(bot, question):
    assert "NBTCA" in await bot.dispatch("ai", question, GROUP, "user")
    bot.runtime.documents.source.load.assert_not_awaited()
    bot.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_club_announcement_keeps_the_original_prompt(bot):
    question = "帮我写一份社团公告"
    await bot.dispatch("ai", question, GROUP, "user")
    bot.runtime.documents.source.load.assert_not_awaited()
    assert bot.generate.await_args.args[1] == question


@pytest.mark.asyncio
async def test_unavailable_source_does_not_invent_club_policy(bot):
    bot.runtime.documents.source.load.return_value = []
    reply = await bot.dispatch("ai", "计协的报销流程是什么？", GROUP, "user")
    assert "暂时" in reply and "https://docs.nbtca.space/" in reply
    bot.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_document_does_not_trigger_a_claim(bot):
    reply = await bot.dispatch("ai", "计协的月球基地在哪儿？", GROUP, "user")
    assert "没查到" in reply and "repair-day" not in reply
    bot.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_opt_in_mentions_use_the_same_docs_without_tools_or_history(
    observer, bot
):
    plugin, event, at, plain = observer
    plugin.runtime.documents = bot.runtime.documents
    question = event([at("bot"), plain("维修日是什么？")])
    await plugin.observe(question)
    assert "/repair/repair-day" in question.send.await_args.args[0]
    call = plugin.context.llm_generate.await_args.kwargs
    assert "老成员" in call["prompt"] and call["tools"] is None
    assert call["contexts"] == []


@pytest.mark.asyncio
async def test_no_available_prompt_space_keeps_the_entire_conversation(bot):
    rt = bot.runtime
    rt.config["summary"]["max_prompt_chars"] = 256
    text = "维修日" + "嗯" * 113
    rt.store.record(GROUP, "1", DAY.timestamp(), "甲", text)
    await rt.summary.generate(GROUP, DAY.date())
    data = bot.generate.await_args.args[1]
    assert text in data and len(data) <= 256
    assert "协会文档摘录" not in data


@pytest.mark.asyncio
async def test_live_calendar_stays_a_read_only_answer(bot):
    bot.services.calendar = AsyncMock(return_value="今天没有日程")
    reply = await bot.dispatch("ai", "社团今天有哪些日程", GROUP, "user")
    assert reply == "今天没有日程"
    bot.generate.assert_not_awaited()
    bot.runtime.documents.source.load.assert_not_awaited()


@pytest.mark.asyncio
async def test_summary_keeps_working_when_no_snapshot_is_available(bot):
    rt = bot.runtime
    rt.documents.source.load.return_value = []
    rt.store.record(GROUP, "1", DAY.timestamp(), "甲", "维修日改到周三。")
    bot.generate.return_value = "【社务动态】\n维修日改到周三。"
    assert "维修日改到周三。" in await rt.summary.generate(GROUP, DAY.date())
    assert "协会文档摘录" not in bot.generate.await_args.args[1]
    bot.generate.assert_awaited_once()


@pytest.mark.asyncio
async def test_history_in_chat_never_adds_an_archived_notice_to_the_digest(bot):
    rt = bot.runtime
    rt.store.record(GROUP, "1", DAY.timestamp(), "甲", "有人记得 2017 年的维修日吗？")
    await rt.summary.generate(GROUP, DAY.date())
    text = bot.generate.await_args.args[1]
    assert "有人记得" in text and "旧校区" not in text
    assert "协会文档摘录" in text


@pytest.mark.asyncio
async def test_summary_only_uses_background_at_the_final_pass(bot):
    rt = bot.runtime
    rt.config["summary"]["max_prompt_chars"] = 600
    rt.store.record(GROUP, "1", DAY.timestamp(), "甲", "义修能旁听吗？" + "哈" * 480)
    rt.store.record(GROUP, "2", DAY.timestamp() + 1, "乙", "还有人想来。")
    rt.documents.source.load.return_value = [
        page("repair/repair-day", "# 维修日\n甲：我负责订教室。")
    ]
    bot.generate.side_effect = [
        "甲：义修能旁听吗？",
        "乙：还有人想来。",
        "【参与机会】\n有人想旁听。\n【待办】\n甲：我负责订教室。",
    ]
    result = await rt.summary.generate(GROUP, DAY.date())
    first, second, final = bot.generate.await_args_list
    assert "订教室" not in first.args[1] + second.args[1]
    assert "订教室" in final.args[1] and "订教室" not in result
    assert "旁听" in result


@pytest.mark.asyncio
async def test_summary_rechecks_consent_after_loading_documents(bot):
    rt = bot.runtime
    rt.store.record(GROUP, "1", DAY.timestamp(), "甲", "义修能旁听吗？")

    async def revoke():
        rt.config["summary"]["sessions"].clear()
        return [REPAIR]

    rt.documents.source.load.side_effect = revoke
    authorized = rt.summary.consent(GROUP, rt.allowed)
    with pytest.raises(SummaryError, match="授权"):
        await rt.summary.generate(GROUP, DAY.date(), authorized=authorized)
    bot.generate.assert_not_awaited()
