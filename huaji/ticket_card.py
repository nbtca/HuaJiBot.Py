"""Render the active repair tickets as an image card in the GitHub card style."""

from PIL import Image, ImageDraw

from .business import STAGES, member_name, stalled, ticket_assignee
from .card_assets import CardFont, units
from .github_bridge import (
    GUTTER,
    MUTED,
    SCALE,
    WIDTH,
    card_fonts,
    fit,
    paste_avatar,
)
from .octicons import draw_icon

STAGE_COLORS = {"open": "#3fb950", "accepted": "#d29922", "committed": "#a371f7"}
LATE = "#f85149"
SECONDARY = "#b8c6d4"
MAX_ROWS = 12
AVATAR = 20 * SCALE
NAME_WIDTH = 90 * SCALE


def render_tickets(
    path, title, tickets, now, thresholds=None, configured_font="", avatars=None
):
    """Group tickets by stage and label overdue rows in red.

    avatars maps an avatar URL to image bytes; members without one get an initial.
    """
    avatars = avatars or {}
    late = {t["eventId"] for t in stalled(tickets, now, thresholds or {})}
    fonts = card_fonts(configured_font)
    header, sub, small = fonts["title"], fonts["subtitle"], fonts["body"]
    body = CardFont(18 * SCALE, extra=configured_font)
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
    row, head, gap = 32 * SCALE, 34 * SCALE, 10 * SCALE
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
    left, right = 16 * SCALE, (WIDTH - 12) * SCALE

    draw_icon(image, "tools", "#58a6ff", (15 * SCALE, 15 * SCALE), 30 * SCALE)
    x = GUTTER * SCALE
    header.draw(image, (x, 8 * SCALE), "nbtca / 维修工单", "#a7a9b5")
    header.draw(image, (right - header.getlength(title), 8 * SCALE), title, "#58a6ff")
    for status, label, items, hidden in groups:
        count = len(items) + hidden
        centre = 36 * SCALE + sub.size // 2 + 2 * SCALE
        draw.ellipse(
            (x, centre - 7 * SCALE, x + 14 * SCALE, centre + 7 * SCALE),
            fill=STAGE_COLORS[status],
        )
        x = sub.draw(image, (x + 20 * SCALE, 36 * SCALE), f"{label} {count}", MUTED)
        x += 16 * SCALE

    def age_text(ticket):
        age = max(0, (now - ticket["last_activity"]).days)
        text = f"{age} 天" if age else "不到 1 天"
        return text + " · 超期" if ticket["eventId"] in late else text

    shown_tickets = [t for _, _, items, _ in groups for t in items]
    id_width = max(small.getlength(f"#{t['eventId']}") for t in shown_tickets)
    text_x = left + id_width + 10 * SCALE
    age_width = max(body.getlength(age_text(t)) for t in shown_tickets)
    name_x = int(right - age_width) - 10 * SCALE - NAME_WIDTH
    face_x = name_x - AVATAR - 6 * SCALE
    y = top
    for status, label, items, hidden in groups:
        fonts["heading"].draw(image, (left, y), label, STAGE_COLORS[status])
        y += head
        for ticket in items:
            age = age_text(ticket)
            age_x = right - body.getlength(age)
            small.draw(image, (left, y + 2 * SCALE), f"#{ticket['eventId']}", SECONDARY)
            end_x = age_x
            if member := member_name(ticket):
                end_x = face_x
                name = fit(member, body, NAME_WIDTH)
                face_y = y + (body.size - AVATAR) // 2 + 2 * SCALE
                url = ticket_assignee(ticket).get("avatar") or ""
                if not paste_avatar(image, avatars.get(url), (face_x, face_y), AVATAR):
                    draw.ellipse(
                        (face_x, face_y, face_x + AVATAR, face_y + AVATAR),
                        fill="#30363d",
                    )
                    initial = next(units(member))
                    small.draw(
                        image,
                        (
                            face_x + (AVATAR - small.getlength(initial)) // 2,
                            face_y + (AVATAR - small.size) // 2 - SCALE,
                        ),
                        initial,
                        "#e6edf3",
                    )
                body.draw(image, (name_x, y), name, SECONDARY)
            room = end_x - text_x - 10 * SCALE
            if room < body.size * 3:
                raise ValueError("Ticket columns leave no room for the problem")
            text = " · ".join(
                str(x) for x in (ticket.get("problem"), ticket.get("model")) if x
            )
            body.draw(image, (text_x, y), fit(text, body, room), "#e6edf3")
            body.draw(
                image,
                (age_x, y),
                age,
                LATE if ticket["eventId"] in late else MUTED,
            )
            y += row
        if hidden:
            body.draw(image, (text_x, y), f"…还有 {hidden} 张", SECONDARY)
            y += row
        y += gap
    fonts["footer"].draw(
        image, (left, height - 37 * SCALE), f"更新于 {now:%m-%d %H:%M}", "#a7a9b5"
    )
    hint = "文字版请发 /工单 文字"
    body.draw(
        image, (right - body.getlength(hint), height - 35 * SCALE), hint, "#58a6ff"
    )

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    image.save(temporary, format="PNG", optimize=True)
    temporary.replace(path)
