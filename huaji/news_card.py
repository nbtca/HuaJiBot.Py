"""Light Juya bulletin, rendered offline from the same cached text as the fallback."""

import hashlib
import re
from datetime import date
from functools import lru_cache
from pathlib import Path
from tempfile import NamedTemporaryFile

from PIL import Image, ImageDraw

from .card_assets import CardFont, units
from .github_bridge import words

PAPER = "#FFFBF3"
INK = "#172431"
ACCENT = "#CE421D"
MUTED = "#455565"
RULE = "#DCD8CA"
WIDTH = 1080
COLUMN = 883


def _sections(body, day):
    """Accept only complete, numbered editions, including pre-upgrade caches."""
    title, *rest = body.splitlines()
    if title != f"【橘鸦 AI 早报】{day}":
        return None
    groups = []
    count = 0
    for line in rest:
        if not line:
            continue
        if label := re.fullmatch(r"【(.{1,20})】", line):
            groups.append((label[1], []))
        elif groups and line.startswith(f"{count + 1}. "):
            groups[-1][1].append([line.split(". ", 1)[1]])
            count += 1
        elif groups and groups[-1][1] and line.startswith("  "):
            groups[-1][1][-1].append(line.strip())
        elif stats := re.fullmatch(r"今日共 (\d+) 条，精选 (\d+) 条", line):
            if count and count == int(stats[2]) and all(items for _, items in groups):
                return groups, count, int(stats[1])
            break
        else:
            break
    return None


def _wrap(title, font):
    """Keep words together and rebalance short final lines."""
    tokens = []
    for part in words(title):
        if not part:
            continue
        if font.getlength(part) > COLUMN:
            tokens.extend(units(part))
        else:
            tokens.append(part)
    lines = []
    while tokens:
        width = 0
        choices = []
        for index, part in enumerate(tokens, 1):
            width += font.getlength(part)
            if width > COLUMN:
                break
            if index == len(tokens) or tokens[index] not in "，。；、！？」）》：":
                choices.append(index)
        end = choices[-1] if choices else 1
        if end < len(tokens) and font.getlength("".join(tokens[end:])) < COLUMN * 0.4:
            cuts = [
                i
                for i in choices
                if font.getlength("".join(tokens[:i])) > COLUMN * 0.52
                and font.getlength("".join(tokens[i:])) <= COLUMN
            ]
            if cuts:
                end = min(
                    cuts,
                    key=lambda i: (
                        tokens[i - 1] not in ("，", " ", "："),
                        abs(i - len(tokens) * 0.62),
                    ),
                )
        lines.append("".join(tokens[:end]).strip())
        tokens = tokens[end:]
    return lines


def _sunrise(image):
    art = Image.new("RGB", (800, 400), PAPER)
    draw = ImageDraw.Draw(art)
    draw.pieslice(
        (432 - 264, 334 - 264, 432 + 264, 334 + 264), 180, 360, fill="#FF6937"
    )
    for j in range(5):
        y = 202 + 32 * j
        draw.rectangle((160, y, 704, y + 12 + 4 * j), fill=PAPER)
    for x, y, size in [(51, 62, 25), (104, 23, 37), (317, 54, 15)]:
        draw.polygon(
            [
                (2 * (x + dx * size), 2 * (y + dy * size))
                for dx, dy in [
                    (-1, -0.4),
                    (-0.1, -0.1),
                    (0.95, -0.6),
                    (0.3, 0.03),
                    (0, 0.45),
                    (-0.35, 0.07),
                ]
            ],
            fill=INK,
        )
    for j, (left, right) in enumerate([(12, 357), (76, 387), (54, 305)]):
        y = 316 + j * 20
        draw.rectangle((left * 2, y, right * 2, y + 6), fill=INK)
    image.paste(art.resize((400, 200), Image.Resampling.LANCZOS), (630, 150))


def render_news(directory, day, body):
    parsed = _sections(body, day)
    if not parsed:
        return None
    groups, count, total = parsed
    digest = hashlib.sha256(body.encode()).hexdigest()[:20]
    path = directory / f"juya-light-v2-{digest}.png"
    if path.is_file():
        return str(path)

    @lru_cache(None)
    def font(size, bold=False):
        return CardFont(size, bold)

    rich = any(len(item) > 1 for _, items in groups for item in items)
    title_step = 52 if rich else 59
    rows = []
    y = 386
    number = 0
    for label, items in groups:
        rows.append((y, label, None, None))
        y += 60 if rich else 69
        for title, *notes in items:
            number += 1
            size = (
                40
                if rich
                else next(
                    (
                        s
                        for s in (41, 39, 37)
                        if font(s, True).getlength(title) <= COLUMN
                    ),
                    41,
                )
            )
            lines = _wrap(title, font(size, True))
            rows.append((y, number, lines, size))
            y += title_step * len(lines)
            for note in notes:
                source = note.startswith("来源 ")
                size = 32 if source else 35
                lines = _wrap(note, font(size))
                rows.append((y, None, lines, size))
                y += (size + 9) * len(lines)
            y += 20
        y += 4 if rich else 27
    if y > 4300:
        return None
    image = Image.new("RGB", (WIDTH, y + 167), PAPER)
    draw = ImageDraw.Draw(image)

    def text(x, mid, value, size, color=INK, bold=False, right=False):
        face = font(size, bold)
        if right:
            x -= face.getlength(value)
        face.draw(image, (x, mid - size // 2), value, color)

    draw.rounded_rectangle((62, 49, 108, 95), radius=12, fill=ACCENT)
    for j, h in enumerate((11, 27, 18)):
        draw.rounded_rectangle((73 + j * 10, 85 - h, 78 + j * 10, 85), 2, fill=PAPER)
    text(126, 72, "NBTCA", 33, bold=True)
    text(310, 72, "文字版请发 /早报 文字", 34, MUTED, True)
    weekday = "一二三四五六日"[date.fromisoformat(day).weekday()]
    text(1016, 72, day.replace("-", ".") + "   周" + weekday, 32, bold=True, right=True)
    draw.rectangle((62, 116, 1018, 118), fill=INK)
    _sunrise(image)
    text(60, 207, "AI 早报", 103, bold=True)
    text(64, 307, f"橘鸦精选   /   {count:02d} 条", 38, ACCENT, True)

    for top, key, lines, size in rows:
        if lines is None:
            draw.rounded_rectangle((62, top + 1, 74, top + 40), 3, fill=ACCENT)
            text(90, top + 21, key, 40, ACCENT, True)
            draw.rectangle(
                (117 + font(40, True).getlength(key), top + 19, 1018, top + 21),
                fill=RULE,
            )
        elif key is None:
            for j, line in enumerate(lines):
                text(135, top + 20 + j * (size + 9), line, size, MUTED)
        else:
            text(62, top + 21, f"{key:02d}", 36, MUTED, True)
            for j, line in enumerate(lines):
                text(135, top + 21 + j * title_step, line, size, bold=True)
    draw.rectangle((62, y, 1018, y + 2), fill=INK)
    text(62, y + 55, "来源  橘鸦 Juya", 30, bold=True)
    text(1018, y + 55, f"daily.juya.uk/issues/{day}/", 28, ACCENT, True, True)
    text(62, y + 107, "据当期 RSS 整理，未经独立核实。", 28, MUTED)
    text(1018, y + 107, f"原刊 {total} 条", 28, MUTED, right=True)
    directory.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=directory, delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        image.save(tmp_path, format="PNG")
        tmp_path.replace(path)
    finally:
        tmp_path.unlink(missing_ok=True)
    return str(path)
