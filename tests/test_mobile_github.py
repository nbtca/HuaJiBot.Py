import pytest
from huaji_port.huaji.github_bridge import (
    CONTENT_WIDTH,
    SCALE,
    build_post,
    card_fonts,
    card_rows,
    plain_markdown,
)
from PIL import Image


def _push(branch):
    return build_post(
        "push",
        {
            "repository": {"full_name": "nbtca/HuaJiBot.Py"},
            "sender": {"login": "developer"},
            "ref": "refs/heads/" + branch,
            "commits": [{"id": "abc1234", "message": "Fix the calendar view"}],
        },
    )


def test_push_title_wraps_without_losing_the_commit_count():
    post = _push("release/improve-display-for-small-screens-and-high-contrast")
    *heading, commit = card_rows(post, card_fonts())
    assert 1 < len(heading) <= 3
    assert all(
        sum(font.getlength(text) for text, _, font in row) <= CONTENT_WIDTH * SCALE
        for row in heading
    )
    title = "".join(text for row in heading for text, _, _ in row)
    assert title.replace(" ", "") == post.title.replace(" ", "")
    assert commit[0][0].strip() == "abc1234"


def test_push_title_marks_truncation_before_commit_rows():
    *heading, commit = card_rows(_push("a" * 200), card_fonts())
    assert len(heading) == 3
    assert heading[-1][-1][0].endswith("…")
    assert commit[-1][0] == "Fix the calendar view"


@pytest.mark.parametrize("symbol", ["☑", "☑️"])
def test_offline_checked_task_has_a_full_size_box_and_an_inner_mark(symbol):
    assert plain_markdown("- [x] Done") == "☑ Done"
    font = card_fonts()["body"]
    image = Image.new("L", (font.size * 2, font.size * 2))
    font.draw(image, (0, 0), symbol, 255)
    glyph = image.crop(image.getbbox())
    assert glyph.width == glyph.height
    assert font.size * 0.8 <= glyph.height <= font.size
    inset = glyph.width // 4
    center = glyph.crop((inset, inset, glyph.width - inset, glyph.height - inset))
    assert center.getextrema() == (0, 255)
