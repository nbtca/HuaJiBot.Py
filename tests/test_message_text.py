from contextlib import closing

import pytest
from huaji_port.huaji.message_text import message_parts
from huaji_port.huaji.state import QueueFull, State


@pytest.mark.parametrize(
    "text,limit,expected",
    [
        ("", 1, []),
        ("短句。\n", 4, ["短句。\n"]),
        ("甲乙\n\n丙\n丁。戊 己", 9, ["甲乙\n\n", "丙\n丁。戊 己"]),
        ("甲乙\n丙丁。戊 己", 7, ["甲乙\n", "丙丁。戊 己"]),
        ("甲乙。丙 丁戊", 6, ["甲乙。", "丙 丁戊"]),
        ("abc. de fg", 8, ["abc.", " de fg"]),
        ("abc de fg", 6, ["abc ", "de fg"]),
        ("1234\r\n5678", 5, ["1234", "\r\n567", "8"]),
        ("abcdefgh", 3, ["abc", "def", "gh"]),
    ],
)
def test_breaks_preserve_separators_in_reading_order(text, limit, expected):
    assert message_parts(text, limit) == expected


@pytest.mark.parametrize("break_after", ["。", " ", "\n", "\n\n"])
def test_short_intro_before_an_oversized_line_does_not_add_a_message(break_after):
    text = "开头" * 5 + break_after + "甲" * 2900 + "\n"
    assert message_parts(text, 2500) == [text[:2500], text[2500:]]


def test_an_early_break_keeps_a_complete_line_together():
    line = "乙" * 2499 + "\n"
    text = "标题\n" + line + "结尾"
    assert message_parts(text, 2500) == ["标题\n", line, "结尾"]
    assert message_parts(text, 2500, prefer_breaks=False) == [text[:2500], text[2500:]]


@pytest.mark.parametrize("limit", [0, -1])
def test_invalid_limits_are_rejected(limit):
    with pytest.raises(ValueError):
        message_parts("消息", limit)


@pytest.mark.parametrize(
    "unit",
    [
        "e\u0301",
        "o\u0308\u0301",
        "👍🏽",
        "👩🏽‍💻",
        "👨‍👩‍👧‍👦",
        "🇨🇳",
        "🏳️‍🌈",
        "1️⃣",
        "👨🏿‍👩🏿‍👧🏿‍👦🏿",
    ],
)
@pytest.mark.parametrize("prefer_breaks", [True, False])
def test_every_boundary_inside_a_display_unit_moves_before_it(unit, prefer_breaks):
    for offset in range(1, len(unit)):
        prefix = "文" * (len(unit) - offset)
        assert message_parts(prefix + unit, len(unit), prefer_breaks=prefer_breaks) == [
            prefix,
            unit,
        ]


@pytest.mark.parametrize("separator", ["。", "\n", " ", "，", "）"])
@pytest.mark.parametrize("prefer_breaks", [True, False])
def test_a_link_can_move_to_the_next_part_without_losing_its_query(
    separator, prefer_breaks
):
    link = "https://example.org/a;p=v/b?x=1&next=/c?param=2#point"
    text = "参考资料：" + link + separator + "继续"
    parts = message_parts(text, len(link), prefer_breaks=prefer_breaks)
    assert parts == ["参考资料：", link, separator + "继续"]


def test_sentence_punctuation_inside_a_complete_link_is_not_a_break():
    link = "https://example.org/a;p=v/b?x=1&next=/c?param=2#point"
    text = link + " 后续的说明"
    assert message_parts(text, len(link) + 2) == [link + " ", "后续的说明"]


@pytest.mark.parametrize("formatting", ["[详情]({})", "({}).", "{}.", "<{}>", "‘{}’"])
def test_enclosing_punctuation_does_not_make_an_exact_fit_link_oversized(formatting):
    link = "https://example.org/path_(v2)?page=2"
    text = "查看：" + formatting.format(link) + " 后续说明"
    parts = message_parts(text, len(link))
    assert link in parts and "".join(parts) == text


def test_an_oversized_link_is_cut_without_disrupting_the_next_one():
    long_link = "https://example.org/" + "a" * 150_000
    short_link = "https://example.org/index"
    text = long_link + "\n参考：" + short_link
    parts = message_parts(text, 32)
    assert "".join(parts) == text
    assert all(0 < len(part) <= 32 for part in parts)
    assert short_link in parts[-1]


@pytest.mark.parametrize("limit", [1, 2, 3, 4, 7, 13, 40])
def test_even_oversized_units_always_make_progress(limit):
    text = ("甲。\n\n👨‍👩‍👧‍👦👍🏽a\u0301 \r\n https://example.org/?n=2\n" * 3) + " "
    parts = message_parts(text, limit)
    assert "".join(parts) == text
    assert all(0 < len(part) <= limit for part in parts)


def test_queue_keeps_one_attachment_and_one_batch_after_a_semantic_break():
    first = "甲" * 2490 + "\n\n"
    second = "https://example.org/meeting"
    payload = {"image": "notice.png"}
    with closing(State(":memory:")) as queue:
        assert queue.accept("notice", "group", first + second, 0, payload)
        assert queue.next_delivery() == ("notice:0", "group", first, 0, payload)
        queue.finish("notice:0", "sent")
        assert queue.next_delivery() == ("notice:1", "group", second, 0, None)
        assert queue.db.execute("SELECT DISTINCT batch_id FROM queue").fetchall() == [
            ("notice",)
        ]


def test_queue_capacity_counts_actual_parts_and_rolls_back_the_entire_message():
    with closing(State(":memory:")) as queue:
        assert queue.accept("earlier", "other", "x" * (998 * 2500), 0)
        text = ("甲" * 1600 + "\n") * 3
        with pytest.raises(QueueFull):
            queue.accept("notice", "group", text, 0, updates={"cursor": 42})
        assert not queue.bound("group")
        assert queue.counts() == {"pending": 998}
        assert queue.get("accepted:notice") is None
        assert queue.get("cursor") is None
