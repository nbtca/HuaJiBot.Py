import hashlib
from datetime import datetime, timedelta

from huaji_port.huaji.news_card import render_news
from huaji_port.huaji.news_selection import Story, render
from huaji_port.huaji.ticket_card import render_tickets
from PIL import Image, ImageChops

NOW = datetime(2026, 12, 31, 12)


def _ticket_card(tmp_path, threshold=3, **fields):
    ticket = {
        "eventId": 123456789,
        "status": "accepted",
        "model": "Laptop 16 Pro Max Ultra Edition 2026",
        "problem": "开机蓝屏",
        "assignee": {"alias": "维修志愿者甲"},
        "last_activity": NOW - timedelta(days=5),
        **fields,
    }
    path = tmp_path / "tickets.png"
    render_tickets(path, "1 张进行中", [ticket], NOW, {"accepted": threshold})
    with Image.open(path) as image:
        return image.copy()


def test_long_ticket_numbers_and_models_leave_room_for_the_problem(tmp_path):
    original = _ticket_card(tmp_path)
    renumbered = _ticket_card(tmp_path, eventId=987654321)
    changed = _ticket_card(tmp_path, problem="无法联网")
    number = ImageChops.difference(original, renumbered).getbbox()
    problem = ImageChops.difference(original, changed).getbbox()
    assert number and problem
    assert number[2] + 8 <= problem[0]


def test_overdue_status_is_visible_without_color(tmp_path):
    late = _ticket_card(tmp_path, model="", assignee=None)
    normal = _ticket_card(tmp_path, threshold=7, model="", assignee=None)
    late_mask = late.convert("L").point(lambda value: 255 if value else 0)
    normal_mask = normal.convert("L").point(lambda value: 255 if value else 0)
    changed_pixels = ImageChops.difference(late_mask, normal_mask).histogram()[255]
    assert changed_pixels > 250


def test_news_rerenders_old_cached_editions_with_larger_excerpts(tmp_path):
    day = str(NOW.date())
    body = (
        f"【橘鸦 AI 早报】{day}\n【开发工具】\n1. 编译工具更新\n"
        "  现在可以直接调试。\n  来源 example.org\n今日共 1 条，精选 1 条"
    )
    old = tmp_path / f"juya-light-{hashlib.sha256(body.encode()).hexdigest()[:20]}.png"
    Image.new("RGB", (1080, 800)).save(old)
    path = render_news(tmp_path, day, body)
    changed = render_news(
        tmp_path, day, body.replace("现在可以直接调试。", "需要重新安装软件。")
    )
    assert path != str(old)
    with Image.open(path) as original, Image.open(changed) as updated:
        excerpt = ImageChops.difference(original, updated).getbbox()
        assert excerpt and excerpt[3] - excerpt[1] >= 32


def test_twelve_distinct_news_sections_still_fit_on_one_card(tmp_path):
    day = str(NOW.date())
    stories = [
        Story(
            f"行业动向{i % 12}",
            f"第{i}版开发工具升级后兼容更多设备，新增实时调试和代码补全功能，同时支持从历史版本迁移项目和配置",
            f"https://example.org/{i}",
            "软件升级后，用户可在开发者工具页面中开启原生调试功能并查看调试记录。",
            str(i),
        )
        for i in range(36)
    ]
    body = render(day, (stories, ""), stories)
    assert body.count("【行业动向") == 12
    path = render_news(tmp_path, day, body)
    assert path
    with Image.open(path) as image:
        assert image.height < 4500
