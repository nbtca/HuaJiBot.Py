import pytest
from test_documents import GROUP, page
from test_documents import bot as bot


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("question", "title", "rule"),
    [
        ("能不能先买了再补审批？活动经费够。", "活动经费报销", "未批先买不予报销。"),
        ("社团借教室要提前多久？考试周能借吗？", "借教室", "考试周一般不允许借。"),
        ("计协能跨部门帮忙吗？", "部门", "成员经常跨部门协作。"),
        ("NBTCA 账号能用在哪些地方？", "NBTCA 账号", "可登录协会主页。"),
        ("协会的软件仓库在校外能直接用吗？", "软件仓库", "仅限校园网内网。"),
        ("第一次负责社团讲座，筹备要做哪些事？", "活动组织", "先交策划书审批。"),
        ("NWD C 是什么？", "NWDC", "项目交流会。"),
        ("C A 1 0 2 怎么参加？", "CA102", "进阶课程。"),
    ],
)
async def test_club_questions_reach_the_model_with_evidence(bot, question, title, rule):
    bot.runtime.documents.source.load.return_value = [
        page("concepts/topic", f"# {title}\n{rule}")
    ]
    reply = await bot.dispatch("ai", question, GROUP, "user")
    assert "concepts/topic" in reply
    prompt = bot.generate.await_args.args[1]
    assert question in prompt and rule in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("question", ["义修可以在旁边看吗？", "维修日能带个朋友吗？"])
async def test_extra_permission_is_not_inferred_from_an_open_event(bot, question):
    bot.runtime.documents.source.load.return_value = [
        page("repair/day", "# 维修日\n面向全校开放。")
    ]
    reply = await bot.dispatch("ai", question, GROUP, "user")
    assert "确认" in reply and "repair/day" in reply
    bot.generate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "question", ["义修收费吗？能带朋友吗？", "义修收费吗，能带朋友吗？"]
)
async def test_an_unsupported_permission_does_not_hide_the_first_question(
    bot, question
):
    bot.runtime.documents.source.load.return_value = [
        page("repair/day", "# 维修日\n维修日免费。")
    ]
    bot.generate.return_value = "维修日免费。"
    reply = await bot.dispatch("ai", question, GROUP, "user")
    assert "维修日免费" in reply and "带朋友" in reply and "确认" in reply


@pytest.mark.asyncio
async def test_preserves_event_datetime_and_redacts_contacts_in_the_same_record(bot):
    bot.runtime.documents.source.load.return_value = [
        page(
            "archived/2024/course",
            "# 讲座\n时间：2024-08-16 18:45–20:30\n记录员：某某某\n"
            "电话 010-12345678、138 1234 5678、1111- 000-000-0000\n"
            "| 对接人 | 甲乙丙 |\n邮箱 a@b.test",
        )
    ]
    await bot.dispatch("ai", "计协 2024 年的讲座几点开始？", GROUP, "user")
    prompt = bot.generate.await_args.args[1]
    assert "2024-08-16 18:45–20:30" in prompt
    assert "某某某" not in prompt and "甲乙丙" not in prompt
    assert "1234" not in prompt and "000" not in prompt and "a@b" not in prompt


@pytest.mark.asyncio
async def test_a_reform_question_includes_changes_under_the_matching_heading(bot):
    bot.runtime.documents.source.load.return_value = [
        page(
            "archived/2019/reform",
            "# 组织架构改革\n## 现状\n"
            + "原来设有三个部门，组织架构改革前各部门分工重叠。\n" * 40
            + "## 具体措施\n### 部门增减\n合并技术一部和技术二部。\n增设活动部。\n"
            "保留后勤部。\n",
        ),
        page(
            "about/organization",
            "# 组织与沿革\n| 2019 改革后 | 技术部、活动部、后勤部 |",
        ),
    ]
    reply = await bot.dispatch(
        "ai", "2019 年计协组织架构改革后有哪几个部门？", GROUP, "user"
    )
    assert "archived/2019/reform" in reply and "about/organization" in reply
    data = bot.generate.await_args.args[1]
    assert "部门增减" in data and "增设活动部" in data and "保留后勤部" in data
    assert "2019 改革后" in data


@pytest.mark.asyncio
async def test_workflow_follows_one_link_in_the_same_snapshot(bot):
    bot.runtime.documents.source.load.return_value = [
        page(
            "repair/workflow",
            "# 维修工单系统\n维修工单从报修到结单。详见[系统说明](../concepts/service)。",
        ),
        page(
            "concepts/service",
            "# 后台服务\n维修队使用。\n"
            "| 动作 | 谁能做 |\n| --- | --- |\n| 接单 | 成员 |\n"
            "| 提交 | 接单人 |\n| 关闭 | 管理员审核 |\n",
        ),
        page("concepts/unrelated", "# 无关服务\n管理员审批其他业务。"),
    ]
    reply = await bot.dispatch(
        "ai", "维修工单从报修到结单要经过哪些人？", GROUP, "user"
    )
    assert "repair/workflow" in reply and "concepts/service" in reply
    assert "unrelated" not in reply
    data = bot.generate.await_args.args[1]
    assert "接单人" in data and "管理员审核" in data
    bot.runtime.documents.source.load.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_open_activities_are_distinct_from_formal_recruitment(bot):
    bot.runtime.documents.source.load.return_value = [
        page("concepts/fair", "# 百团大战\n社团招新。详见[加入我们](/about/join)。"),
        page("about/join", "# 加入我们\n不必等正式招新也能参加讲座。"),
    ]
    reply = await bot.dispatch(
        "ai", "错过百团大战，还能参加计协活动吗？", GROUP, "user"
    )
    assert "about/join" in reply
    assert "参加讲座" in bot.generate.await_args.args[1]


@pytest.mark.asyncio
async def test_new_student_gets_joining_instructions_even_without_the_word_recruit(bot):
    bot.runtime.documents.source.load.return_value = [
        page(
            "about/join",
            "# 加入我们\n欢迎任何同学。\n## 在校生\n秋季招新，讲座向全校开放。",
        )
    ]
    await bot.dispatch("ai", "我是大一新生，怎么加入 NBTCA？", GROUP, "user")
    assert "向全校开放" in bot.generate.await_args.args[1]


@pytest.mark.asyncio
async def test_a_course_does_not_pick_up_an_unrelated_event_checklist(bot):
    bot.runtime.documents.source.load.return_value = [
        page(
            "process/general",
            "# 活动组织\n筹备讲座先写策划书。\n其他活动见[义卖](../events/sale)。",
        ),
        page("events/sale", "# 义卖\n提前筹备收款设备。"),
    ]
    reply = await bot.dispatch("ai", "负责社团讲座，筹备到收尾怎么做？", GROUP, "user")
    assert "process/general" in reply
    assert "events/sale" not in reply


@pytest.mark.asyncio
async def test_credits_include_the_responsible_office_and_final_step(bot):
    bot.runtime.documents.source.load.return_value = [
        page(
            "process/credits",
            "# 申请第二课堂学分\n[对接部门](../concepts/offices)\n"
            "### 第一步：核实学分\n核定每人的学分。\n"
            "### 第二步：初审\n交对应部门。\n"
            "### 第三步：提交名单\n审核通过后交正式名单。",
        ),
        page("concepts/offices", "# 办理部门\n校级找学校，院级找学院。"),
    ]
    reply = await bot.dispatch("ai", "活动结束后怎么申报二课？", GROUP, "user")
    assert "concepts/offices" in reply
    data = bot.generate.await_args.args[1]
    assert "核定每人的学分" in data and "交正式名单" in data and "院级找学院" in data


@pytest.mark.asyncio
async def test_private_calendar_links_are_not_included_in_excerpts(bot):
    bot.runtime.documents.source.load.return_value = [
        page(
            "concepts/calendar",
            "# 协会日历\n`https://ical.nbtca.space/events.ics`：活动\n"
            "`https://ical.nbtca.space/private.ics?token=secret`\n"
            "`https://other.example/events.ics?key=secret`",
        ),
    ]
    await bot.dispatch("ai", "怎么订阅协会日历？", GROUP, "user")
    data = bot.generate.await_args.args[1]
    assert "/events.ics" in data and "活动" in data
    assert "private.ics" not in data and "secret" not in data


@pytest.mark.asyncio
async def test_public_procedure_does_not_include_personal_handles_or_a_roster(bot):
    bot.runtime.documents.source.load.return_value = [
        page(
            "concepts/activity",
            "# 迎新会\n迎新会要先准备物资。\n"
            "[SkyBlue](https://github.com/skyblue) 负责迎新会的物资清点。\n"
            "| 迎新会签到 | @cloud-team | 到场登记 |\n"
            '<div class="nb-people-table">\n| 迎新会负责人 | 甲乙丙 |\n</div>',
        )
    ]
    await bot.dispatch("ai", "迎新会要准备什么物资？", GROUP, "user")
    prompt = bot.generate.await_args.args[1]
    assert "物资清点" in prompt and "到场登记" in prompt
    assert (
        "SkyBlue" not in prompt
        and "cloud-team" not in prompt
        and "甲乙丙" not in prompt
    )


@pytest.mark.asyncio
async def test_an_unrelated_roster_does_not_fill_unused_excerpt_space(bot):
    bot.runtime.documents.source.load.return_value = [
        page(
            "concepts/course",
            "# CA103\nCA103 由校友分享工作经历。\n"
            "## 参加过的同学\n讲者甲和讲者乙。\n## 举办周期\nCA103 的举办周期待核实。",
        )
    ]
    await bot.dispatch("ai", "CA103 讲什么？", GROUP, "user")
    prompt = bot.generate.await_args.args[1]
    assert "分享工作经历" in prompt and "举办周期待核实" in prompt
    assert "讲者甲" not in prompt


@pytest.mark.asyncio
async def test_comparison_finds_a_project_by_its_parenthesized_alias(bot):
    bot.runtime.documents.source.load.return_value = [
        page("concepts/engine", "# Engine\nEngine 是[平台](./service)的后台。"),
        page(
            "concepts/service", "# 统一服务平台（Orbit）\n平台包含前台、后台和移动端。"
        ),
    ]
    reply = await bot.dispatch(
        "ai", "计协的 Orbit 和 Engine 是一个东西吗？", GROUP, "user"
    )
    assert "concepts/engine" in reply and "concepts/service" in reply
    data = bot.generate.await_args.args[1]
    assert "平台的后台" in data and "包含前台" in data


@pytest.mark.asyncio
async def test_a_second_question_keeps_its_evidence_in_a_comparison(bot):
    bot.runtime.documents.source.load.return_value = [
        page("concepts/front", "# Solar\nSolar 是浏览器界面。"),
        page(
            "concepts/engine",
            "# Engine\nEngine 是后台服务。\n旧版入口已停用，新入口在主页。",
        ),
    ]
    await bot.dispatch(
        "ai", "计协的 Solar 和 Engine 有什么关系？旧版入口还能用吗？", GROUP, "user"
    )
    prompt = bot.generate.await_args.args[1]
    assert "浏览器界面" in prompt and "旧版入口已停用" in prompt


@pytest.mark.asyncio
async def test_relationship_does_not_imply_a_past_restriction_is_current(bot):
    bot.runtime.documents.source.load.return_value = [
        page(
            "concepts/old",
            "# 技术展\n技术展是早年的活动。\n技术展是[开放日](./new)的前身。",
        ),
        page(
            "concepts/new",
            "# 开放日\n开放日展示社团项目。\n2016 年那场开放日不允许拍照。",
        ),
    ]
    await bot.dispatch("ai", "计协的技术展和开放日有什么关系？", GROUP, "user")
    data = bot.generate.await_args.args[1]
    assert "前身" in data and "展示社团项目" in data
    assert "不允许拍照" not in data


@pytest.mark.asyncio
async def test_an_explicit_historical_question_keeps_the_past_rule(bot):
    bot.runtime.documents.source.load.return_value = [
        page(
            "concepts/new",
            "# 开放日\n开放日展示社团项目。\n2016 年那场开放日不允许拍照。",
        )
    ]
    await bot.dispatch("ai", "计协 2016 年那场开放日能拍照吗？", GROUP, "user")
    assert "2016 年那场开放日不允许拍照" in bot.generate.await_args.args[1]


@pytest.mark.asyncio
async def test_unrelated_table_headers_do_not_become_evidence_for_the_next_meeting(bot):
    bot.runtime.documents.source.load.return_value = [
        page(
            "concepts/talk",
            "# 技术分享会\n社内交流项目。\n## 往届讨论\n| 选题 | 讲者 |\n| 设计 | 同学 |",
        )
    ]
    await bot.dispatch("ai", "下次技术分享会在哪儿？", GROUP, "user")
    data = bot.generate.await_args.args[1]
    assert "社内交流项目" in data and "选题" not in data


@pytest.mark.asyncio
@pytest.mark.parametrize("question", ["美国的计算机协会成立于哪年？", "N W D 是什么？"])
async def test_similar_names_and_partial_acronyms_get_local_guidance(bot, question):
    assert "NBTCA" in await bot.dispatch("ai", question, GROUP, "user")
    bot.runtime.documents.source.load.assert_not_awaited()
    bot.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_writing_a_club_introduction_bypasses_lookup(bot):
    question = "帮我写一段计协简介"
    await bot.dispatch("ai", question, GROUP, "user")
    assert bot.generate.await_args.args[1] == question
    bot.runtime.documents.source.load.assert_not_awaited()


@pytest.mark.asyncio
async def test_club_package_scope_survives_personal_handle_redaction(bot):
    bot.runtime.documents.source.load.return_value = [
        page(
            "concepts/prompt",
            "# Prompt\nNBTCA 的终端客户端，包名是 @nbtca/prompt。维护者 @person。",
        )
    ]
    await bot.dispatch("ai", "NBTCA 的 Prompt 是什么？", GROUP, "user")
    data = bot.generate.await_args.args[1]
    assert "@nbtca/prompt" in data and "@person" not in data
