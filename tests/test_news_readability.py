from types import SimpleNamespace

import pytest
from huaji_port.huaji import news
from huaji_port.huaji.news_selection import Story
from test_news import DAY, NOW


@pytest.mark.parametrize(
    "sentence",
    [
        "Upgrade by Friday.",
        "Migrate to v1.2.3 before Jan. 15.",
        "The old API shuts down on March 1.",
        "The API shutdown is scheduled for Friday.",
        "Version 2 reaches end-of-life on April 10.",
        "OpenAI.com will retire the U.S. endpoint on Feb. 5.",
        "Support for older clients ends on April 10.",
        "The beta is deprecated.",
        "The U.K. service will no longer accept requests.",
        "Legacy clients stop working on Friday.",
    ],
)
def test_english_excerpts_quote_the_deadline_or_shutdown_verbatim(sentence):
    story = Story(
        "开发工具", "SDK update", detail=f"What's new? Try it! {sentence} Read more."
    )
    assert story.excerpt(68) == sentence


@pytest.mark.parametrize(
    "detail",
    [
        "OpenAI.com now serves SDK v1.2.3 in the U.S. and Canada.",
        "Dr. Li tested two releases, e.g. v1.2.3 and v1.3.0.",
        "The build runs on node.js with 1.5 GB of memory.",
    ],
)
def test_domains_versions_and_abbreviations_stay_together(detail):
    assert Story("开发工具", "SDK", detail=detail).excerpt(68) == detail


@pytest.mark.parametrize("token", ["synchronization", "OpenAI.com", "v1.2.3", "U.S."])
def test_budget_never_splits_a_word_or_identifier(token):
    lead = "The new SDK supports"
    story = Story("开发工具", "SDK", detail=f"{lead} {token} and other features.")
    assert story.excerpt(len(lead) + 4) == lead + "…"


def test_a_single_word_wider_than_the_excerpt_does_not_leave_a_fragment():
    assert Story("工具", "更新", detail="a" * 80).excerpt(68) == ""


def test_contractions_with_curly_apostrophes_stay_intact():
    story = Story("工具", "更新", detail="This release doesn’t support older clients.")
    assert story.excerpt(len("This release doesn’")) == "This release…"


def test_chinese_text_around_an_english_identifier_keeps_its_own_boundaries():
    story = Story("工具", "更新", detail="下周五停用旧版，请迁移到OpenAI.com的新接口。")
    assert story.excerpt(16) == "下周五停用旧版，请迁移到…"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "date, failed, expected",
    [
        (DAY, False, ""),
        (DAY, True, "这次没能更新，先看今天的缓存。"),
        ("2026-12-19", False, "今天的早报还没取到，先看最近一期。"),
        ("2026-12-19", True, "今天的早报没取到，先看缓存里的最近一期。"),
    ],
)
async def test_news_command_gives_one_notice_before_the_edition(
    monkeypatch, date, failed, expected
):
    monkeypatch.setattr(news, "datetime", SimpleNamespace(now=lambda zone: NOW))
    cache = {
        "next": float("inf"),
        "issues": {date: "当期正文"},
        "failures": int(failed),
    }
    runtime = SimpleNamespace(store={news.CACHE: cache})
    result = await news.News(runtime, {}).command("文字")
    assert result == "\n".join(filter(None, [expected, "当期正文"]))
