import pytest
from test_documents import DAY, GROUP, page
from test_documents import bot as bot

pytestmark = pytest.mark.asyncio

PROJECT = page("concepts/clubbox", "# ClubBox\n协会的器材管理项目。")
GUIDE = page(
    "process/2026/rooms",
    "# 借教室\n提前申请。\n### 活动取消了怎么办？\n通知管理员释放教室。",
)
REPAIR = page(
    "repair/index",
    "# 维修\n## 报修与工单\n在协会主页预约维修，提交后去维修记录查看进度。",
)


async def test_synced_project_names_work_without_a_prefix_and_expire_on_removal(bot):
    docs = bot.runtime.documents
    docs.source.load.return_value = [PROJECT, GUIDE]
    await bot.runtime._documents_tick(DAY)
    answer = await bot.dispatch("ai", "ClubBox 怎么用？", GROUP, "user")
    assert "/concepts/clubbox" in answer
    assert "器材管理" in bot.generate.await_args.args[1]
    docs.source.load.return_value = [GUIDE]
    await bot.runtime._documents_tick(DAY)
    bot.generate.reset_mock()
    assert "NBTCA" in await bot.dispatch("ai", "ClubBox 怎么用？", GROUP, "user")
    bot.generate.assert_not_awaited()


@pytest.mark.parametrize(
    "question,expected",
    [
        ("请问，活动取消了怎么办?", "通知管理员释放教室"),
        ("截图能当发票吗", "需要发票原件"),
    ],
)
async def test_process_questions_include_the_answer_from_their_own_guide(
    bot, question, expected
):
    bot.runtime.documents.source.load.return_value = [
        GUIDE,
        page(
            "process/2026/budget",
            "# 经费报销\n活动预算\nQ：截图能当发票吗？\n需要发票原件。",
        ),
    ]
    await bot.runtime._documents_tick(DAY)
    reply = await bot.dispatch("ai", question, GROUP, "user")
    assert "/process/2026/" in reply
    assert expected in bot.generate.await_args.args[1]


@pytest.mark.parametrize(
    "question",
    [
        "怎样写 Prompt？",
        "ClubBoxes 怎么用？",
        "What should I do this weekend?",
        "美国计算机协会是什么？",
        "怎么学 Python？",
        "讲讲早已下线的盒子",
        "What's the quickest way home?",
    ],
)
async def test_general_topics_partial_matches_and_archives_stay_local(bot, question):
    docs = bot.runtime.documents
    docs.source.load.return_value = [
        PROJECT,
        page("concepts/prompt", "# Prompt\n计协终端"),
        page("concepts/home", "# Home\n协会主页"),
        page("repair/weekend", "# 维修工单系统 (weekend)\n工单指南"),
        page("archived/2017/box", "# 早已下线的盒子\n旧项目"),
        page("tutorial/python", "# Python\n新手入门"),
    ]
    await bot.runtime._documents_tick(DAY)
    docs.source.load.reset_mock()
    assert "NBTCA" in await bot.dispatch("ai", question, GROUP, "user")
    bot.generate.assert_not_awaited()
    docs.source.load.assert_not_awaited()


@pytest.mark.parametrize(
    "question",
    [
        "电脑坏了，怎么找你们修？",
        "怎么预约修电脑？",
        "报修后怎么看进度？",
        "怎么查看维修记录？",
    ],
)
async def test_booking_and_progress_use_the_live_repair_guide(bot, question):
    bot.runtime.documents.source.load.return_value = [
        REPAIR,
        page("concepts/old", "# 报修小程序\n已停止维护。"),
    ]
    reply = await bot.dispatch("ai", question, GROUP, "user")
    assert "/repair/" in reply and "concepts/old" not in reply
    assert "维修记录" in bot.generate.await_args.args[1]


@pytest.mark.parametrize(
    "question,title,path",
    [
        ("介绍一下电子吧唧", "CABadge", "concepts/badge"),
        ("介绍一下教育邮箱", "教育邮箱用途", "tutorial/manual/mail"),
        ("介绍一下拔电关机", "Home", "concepts/home"),
        ("怎么接单？", "维修工单系统 (weekend)", "repair/weekend"),
        (
            "想给计协写文档，怎么开始？",
            "写一页文档",
            "tutorial/manual/writing-documents",
        ),
        (
            "计协文档里怎么介绍撰写并发布你的第一篇 NBTCA 博客？",
            "撰写并发布你的第一篇 NBTCA 博客",
            "process/2026/blog",
        ),
        (
            "计协项目怎么提 PR？",
            "快速上手 NBTCA 的 GitHub 工作流",
            "tutorial/manual/github-workflow",
        ),
        ("计协的 Logto 有什么用？", "NBTCA 账号", "concepts/account"),
    ],
)
async def test_colloquial_questions_find_the_official_title(bot, question, title, path):
    bot.runtime.documents.source.load.return_value = [
        page(path, f"# {title}\n对应的操作说明。"),
        page("concepts/prompt", "# Prompt\n这是终端。"),
    ]
    reply = await bot.dispatch("ai", question, GROUP, "user")
    assert path in reply and "/concepts/prompt" not in reply
    assert "对应的操作说明" in bot.generate.await_args.args[1]


async def test_speaker_guide_and_event_overview_with_the_same_title(bot):
    bot.runtime.documents.source.load.return_value = [
        page("concepts/ca102", "# CA102\n讲座介绍。"),
        page("tutorial/manual/ca102", "# CA102\n如何设计课程。"),
    ]
    intro = await bot.dispatch("ai", "CA102 是什么？", GROUP, "user")
    assert "concepts/ca102" in intro
    preparation = await bot.dispatch("ai", "我想讲 CA102，讲义在哪？", GROUP, "user")
    assert "tutorial/manual/ca102" in preparation
    assert "如何设计课程" in bot.generate.await_args.args[1]


@pytest.mark.parametrize(
    "question,title,path",
    [
        ("计协的短链接怎么用？", "shortlink", "concepts/shortlink"),
        ("计协的维修手册在哪？", "维修操作指南", "repair/guide"),
    ],
)
async def test_service_aliases_rank_the_relevant_guide_first(
    bot, question, title, path
):
    bot.runtime.documents.source.load.return_value = [
        page("concepts/list", "# 维修手册与短链接清单\n全站服务列表。"),
        page(path, f"# {title}\n服务说明。"),
    ]
    reply = await bot.dispatch("ai", question, GROUP, "user")
    assert reply.split("\n参考资料\n")[1].splitlines()[0].endswith(path)


async def test_school_verification_materials_exclude_unofficial_shortcuts(bot):
    bot.runtime.documents.source.load.return_value = [
        page(
            "tutorial/manual/verification",
            "# GitHub Education 认证指南\n## 申请 GitHub Education\n"
            "请上传学校出具的在读证明。\n社区里流传的做法是自己手写在读信息。",
        ),
    ]
    answer = await bot.dispatch("ai", "GitHub 学生包怎么申请？", GROUP, "user")
    assert "manual/verification" in answer
    evidence = bot.generate.await_args.args[1]
    assert "学校出具" in evidence and "手写在读信息" not in evidence


async def test_guide_location_uses_an_explicit_speaker_audience(bot):
    bot.runtime.documents.source.load.return_value = [
        page("concepts/ca101", "# CA101\n介绍这门讲座。"),
        page("tutorial/manual/ca101", "# CA101\n这一页写给准备讲 CA101 的成员。"),
    ]
    answer = await bot.dispatch("ai", "我想讲 CA101，讲义在哪？", GROUP, "u")
    assert "讲师手册" in answer and "tutorial/manual/ca101" in answer
    assert "concepts/ca101" not in answer
    bot.generate.assert_not_awaited()


async def test_usage_questions_include_how_to_use_the_service(bot):
    bot.runtime.documents.source.load.return_value = [
        page(
            "concepts/shortlink",
            "# shortlink\n短网址服务。\n## 做什么\n在管理界面新建链接。",
        ),
    ]
    await bot.dispatch("ai", "计协的短链接怎么用？", GROUP, "user")
    assert "在管理界面新建链接" in bot.generate.await_args.args[1]


async def test_informal_example_is_not_presented_as_an_eligibility_rule(bot):
    bot.runtime.documents.source.load.return_value = [
        page(
            "tutorial/manual/verification",
            "# GitHub Education 认证指南\n## 申请 GitHub Education\n"
            "〔这个格式不是平台规定的，是往届同学试出来的写法。〕示例日期为 2028.6。\n请按实际情况填写。",
        ),
    ]
    await bot.dispatch("ai", "GitHub 学生包怎么申请？", GROUP, "user")
    assert "示例日期" not in bot.generate.await_args.args[1]
    assert "按实际情况填写" in bot.generate.await_args.args[1]


async def test_short_links_keep_required_path_placeholders(bot):
    bot.runtime.documents.source.load.return_value = [
        page(
            "concepts/shortlink",
            "# shortlink\n使用 link.nbtca.space/<路径>。\n<Figure alt='ignore'/>",
        )
    ]
    await bot.dispatch("ai", "计协的短链接怎么用？", GROUP, "user")
    evidence = bot.generate.await_args.args[1]
    assert "link.nbtca.space/<路径>" in evidence and "Figure" not in evidence


@pytest.mark.parametrize(
    "text", ["介绍一下操作系统", "操作系统是什么？", "计协的操作系统是谁写的？"]
)
async def test_matching_an_exact_tutorial_title_never_searches_for_a_person(bot, text):
    bot.runtime.documents.source.load.return_value = [
        page("tutorial/os", "# 操作系统\n协会编写的入门资料。"),
    ]
    await bot.runtime._documents_tick(DAY)
    answer = await bot.dispatch("ai", text, GROUP, "user")
    assert "/tutorial/os" in answer and "任职" not in answer


async def test_exact_guide_links_do_not_open_general_technology_chat(bot):
    bot.runtime.documents.source.load.return_value = [
        page("tutorial/os", "# 操作系统\n协会编写的入门资料。"),
    ]
    await bot.runtime._documents_tick(DAY)
    answer = await bot.dispatch("ai", "介绍一下操作系统", GROUP, "user")
    assert "计协" in answer and "《操作系统》" in answer
    assert "NBTCA" in await bot.dispatch("ai", "帮我写一个操作系统", GROUP, "user")
    bot.generate.assert_not_awaited()
