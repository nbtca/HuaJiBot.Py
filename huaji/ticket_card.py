"""Render the active repair tickets as an image card in the GitHub card style."""

from PIL import Image, ImageDraw

from .business import STAGES, stalled
from .github_bridge import (
    FAINT,
    GUTTER,
    MUTED,
    SCALE,
    WIDTH,
    card_fonts,
    fit,
    round_corners,
)
from .octicons import draw_icon

STAGE_COLORS = {"open": "#3fb950", "accepted": "#d29922", "committed": "#a371f7"}
LATE = "#f85149"
MAX_ROWS = 12


def render_tickets(path, title, tickets, now, thresholds=None, configured_font=""):
    """Draw tickets grouped by stage; ages past the stage threshold are red."""
    late = {t["eventId"] for t in stalled(tickets, now, thresholds or {})}
    fonts = card_fonts(configured_font)
    header, sub, body, small = (
        fonts["title"],
        fonts["subtitle"],
        fonts["body"],
        fonts["sha"],
    )
    groups = []
    for status, label in STAGES.items():
        items = sorted(
            (t for t in tickets if t["status"] == status),
            key=lambda t: t["last_activity"],
        )
        if items:
            groups.append((status, label, items))
    # Share the row budget so every stage keeps at least its oldest ticket.
    shown = [1] * len(groups)
    budget = max(MAX_ROWS, len(groups)) - len(groups)
    while budget and any(n < len(g[2]) for n, g in zip(shown, groups, strict=True)):
        for index, (_, _, items) in enumerate(groups):
            if budget and shown[index] < len(items):
                shown[index] += 1
                budget -= 1
    groups = [
        (status, label, items[:count], len(items) - count)
        for (status, label, items), count in zip(groups, shown, strict=True)
    ]
    row, head, gap = 30 * SCALE, 34 * SCALE, 10 * SCALE
    top, footer = 76 * SCALE, 52 * SCALE
    height = (
        top
        + sum(
            head + (len(items) + (1 if hidden else 0)) * row + gap
            for _, _, items, hidden in groups
        )
        + footer
    )
    image = Image.new("RGB", (WIDTH * SCALE, height), "#000000")
    draw = ImageDraw.Draw(image)
    left, right = GUTTER * SCALE, (WIDTH - 12) * SCALE

    draw_icon(image, "tools", "#58a6ff", (15 * SCALE, 15 * SCALE), 30 * SCALE)
    header.draw(image, (left, 8 * SCALE), "nbtca / 维修工单", "#a7a9b5")
    header.draw(image, (right - header.getlength(title), 8 * SCALE), title, "#58a6ff")
    x = left
    for status, label, items, hidden in groups:
        count = len(items) + hidden
        centre = 36 * SCALE + sub.size // 2 + 2 * SCALE
        draw.ellipse(
            (x, centre - 7 * SCALE, x + 14 * SCALE, centre + 7 * SCALE),
            fill=STAGE_COLORS[status],
        )
        x = sub.draw(image, (x + 20 * SCALE, 36 * SCALE), f"{label} {count}", MUTED)
        x += 16 * SCALE

    y = top
    for status, label, items, hidden in groups:
        fonts["heading"].draw(image, (left, y), label, STAGE_COLORS[status])
        y += head
        for ticket in items:
            age = max(0, (now - ticket["last_activity"]).days)
            age_text = f"{age} 天" if age else "不到 1 天"
            age_x = right - body.getlength(age_text)
            small.draw(image, (left, y + 3 * SCALE), f"#{ticket['eventId']}", FAINT)
            member = (ticket.get("member") or {}).get("alias") or ""
            text = " · ".join(
                str(x)
                for x in (ticket.get("model"), ticket.get("problem"), member)
                if x
            )
            text_x = left + 56 * SCALE
            body.draw(
                image,
                (text_x, y),
                fit(text, body, age_x - text_x - 12 * SCALE),
                "#e6edf3",
            )
            body.draw(
                image,
                (age_x, y),
                age_text,
                LATE if ticket["eventId"] in late else MUTED,
            )
            y += row
        if hidden:
            body.draw(image, (left + 56 * SCALE, y), f"…还有 {hidden} 张", FAINT)
            y += row
        y += gap
    fonts["footer"].draw(
        image, (left, height - 37 * SCALE), f"更新于 {now:%m-%d %H:%M}", "#a7a9b5"
    )

    image = round_corners(image, 15 * SCALE)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    image.save(temporary, format="PNG", optimize=True)
    temporary.replace(path)
