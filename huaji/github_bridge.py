"""GitHubBridge event selection, push summaries, cards and authenticated short links."""

import asyncio
import hashlib
import io
import json
import os
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from itertools import islice
from math import isclose
from urllib.parse import urlsplit

import aiohttp
import emoji
from PIL import Image, ImageChops, ImageDraw, ImageOps

from .card_assets import CardAssets, CardFont, save_png, units
from .octicons import draw_icon
from .shared_io import SharedTasks, finish_write, read_limited

MERGE_COMMIT = re.compile(
    r"^Merge pull request #(?P<number>\d+) from \S+[ \t]*(?:\n[ \t]*\n(?P<title>[^\n]+))?"
)
VERBS = {"opened": "打开了", "closed": "关闭了", "reopened": "重新打开了"}
LANGUAGE_COLORS = {
    "C#": "#178600",
    "Python": "#3572a5",
    "TypeScript": "#3178c6",
    "JavaScript": "#f1e05a",
    "Java": "#b07219",
    "Go": "#00add8",
    "Rust": "#dea584",
    "C++": "#f34b7d",
    "C": "#555555",
}


def should_broadcast(kind, body):
    if not isinstance(body, dict):
        raise ValueError("GitHub event body must be an object")
    if kind not in {"push", "issues", "issue_comment"}:
        return False
    repo, sender = body.get("repository"), body.get("sender")
    if not isinstance(repo, dict) or not isinstance(sender, dict):
        raise ValueError("GitHub repository and sender are required")
    if not isinstance(repo.get("full_name"), str) or not isinstance(
        sender.get("login"), str
    ):
        raise ValueError("Invalid GitHub repository or sender")
    if sender.get("type") == "Bot" or sender["login"].endswith("[bot]"):
        return False
    if kind == "push":
        commits = body.get("commits")
        if not isinstance(commits, list):
            raise ValueError("GitHub commits must be a list")
        if (
            not repo.get("default_branch")
            or body.get("ref") != "refs/heads/" + repo["default_branch"]
        ):
            return False
        paths = []
        for commit in commits:
            if not isinstance(commit, dict):
                raise ValueError("Invalid GitHub commit")
            for field in ("added", "modified", "removed"):
                values = commit.get(field, [])
                if not isinstance(values, list) or any(
                    not isinstance(p, str) for p in values
                ):
                    raise ValueError("Invalid GitHub file paths")
                paths.extend(values)
        # Dot-prefixed application directories such as .vitepress contain source.
        # Keep root dotfiles and GitHub automation metadata quiet.
        return any(
            not path.startswith(".")
            or ("/" in path and not path.startswith(".github/"))
            for path in paths
        )
    if not isinstance(body.get("issue"), dict):
        raise ValueError("GitHub issue is required")
    if kind == "issues":
        return body.get("action") in VERBS
    if not isinstance(body.get("comment"), dict):
        raise ValueError("GitHub comment is required")
    return body.get("action") == "created"


def push_summary(commits):
    number, title, subjects = None, None, []
    for commit in commits:
        message = (
            str(commit.get("message") or "").replace("\r\n", "\n").replace("\r", "\n")
        )
        match = MERGE_COMMIT.match(message)
        if match:
            number = int(match["number"])
            title = (match["title"] or "Pull request").strip()
        else:
            subjects.append(
                (str(commit.get("id", ""))[:7], message.split("\n")[0].strip())
            )
    return number, title, subjects[:5], max(0, len(subjects) - 5)


@dataclass(frozen=True)
class GitHubPost:
    kind: str
    repository: str
    title: str
    lines: tuple[str, ...]
    footer: str
    url: str
    color: str = "#58a6ff"
    language: str = ""
    avatar_url: str = ""
    icon: str = ""
    # Card-only fields; text() does not use them.
    number: str = ""
    heading: str = ""
    commits: tuple[tuple[str, str], ...] = ()
    changes: tuple[int, int, int] | None = None
    repo_stats: tuple[tuple[str, str], ...] = ()

    def text(self, link=None):
        parts = [f"[{self.repository}] {self.title}", *self.lines, self.footer]
        if self.url:
            parts.append(link or self.url)
        return "\n".join(parts)


def build_post(kind, body):
    repo, sender = body["repository"], body["sender"]
    actor = sender["login"]
    common = {
        "kind": kind,
        "repository": repo["full_name"],
        "language": str(repo.get("language") or ""),
        "avatar_url": str(sender.get("avatar_url") or ""),
    }
    if kind == "push":
        commits = body["commits"]
        number, pr_title, subjects, hidden = push_summary(commits)
        branch = body["ref"].removeprefix("refs/heads/")
        title = (
            f"合并 #{number} · {pr_title}"
            if number
            else f"向 {branch} 推送了 {len(commits)} 个提交"
        )
        lines = [f"{sha}  {subject}" for sha, subject in subjects]
        if hidden:
            lines.append(f"…还有 {hidden} 个提交")
        counts = tuple(
            sum(len(commit.get(field, [])) for commit in commits)
            for field in ("added", "removed", "modified")
        )
        repo_stats = [
            ("star", str(repo.get("stargazers_count", 0))),
            ("repo-forked", str(repo.get("forks_count", 0))),
            ("issue-opened", str(repo.get("open_issues_count", 0))),
        ]
        if license_id := (repo.get("license") or {}).get("spdx_id", ""):
            repo_stats.append(("law", license_id))
        if number:
            icon, color = "git-merge", "#a371f7"
        elif len(commits) == 1:
            icon, color = "git-commit", "#8b949e"
        else:
            icon, color = "repo-push", "#58a6ff"
        return GitHubPost(
            **common,
            title=title,
            lines=tuple(lines),
            footer=f"@{actor} {'merged' if number else 'pushed'} · {branch}",
            url=str(body.get("compare") or repo.get("html_url") or ""),
            icon=icon,
            color=color,
            number=f"#{number}" if number else "",
            heading=pr_title if number else "",
            commits=tuple(subjects)
            + ((("", f"…还有 {hidden} 个提交"),) if hidden else ()),
            changes=counts,
            repo_stats=tuple(repo_stats),
        )
    issue = body["issue"]
    comment = kind == "issue_comment"
    content = body["comment"] if comment else issue
    verb = "评论了" if comment else VERBS[body["action"]]
    title = f"#{issue.get('number', '?')} {issue.get('title', '')}"
    if comment:
        icon, color = "comment", "#8b949e"
    elif body["action"] == "reopened":
        icon, color = "issue-reopened", "#3fb950"
    elif body["action"] == "closed":
        if issue.get("state_reason") == "not_planned":
            icon, color = "skip", "#8b949e"
        else:
            icon, color = "issue-closed", "#a371f7"
    else:
        icon, color = "issue-opened", "#3fb950"
    return GitHubPost(
        **common,
        title=title,
        lines=(str(content.get("body") or "（无正文）")[:12000],),
        footer=f"@{actor} {verb} #{issue.get('number', '?')}",
        url=str(content.get("html_url") or issue.get("html_url") or ""),
        icon=icon,
        color=color,
        number=f"#{issue.get('number', '?')}",
        heading=str(issue.get("title", "")),
    )


class GitHubPresentation:
    def __init__(self, http, config, directory, log, short_link_timeout=6.0):
        self.http, self.config, self.directory, self.log = http, config, directory, log
        self.short_link_timeout = short_link_timeout
        self.cache = OrderedDict()
        self._links = SharedTasks()
        self._link_slots = asyncio.Semaphore(4)
        self._cards = SharedTasks()
        self._card_slots = asyncio.Semaphore(2)
        self._cache_lock = threading.Lock()
        self.assets = CardAssets(http, directory.parent / "github-assets", log)

    async def _request_short_link(self, cfg, url, headers):
        async with asyncio.timeout(self.short_link_timeout):
            async with self.http.post(
                cfg["api"],
                json={"url": url},
                headers=headers,
                allow_redirects=False,
            ) as response:
                if response.status == 429 or response.status >= 500:
                    raise aiohttp.ClientResponseError(
                        response.request_info,
                        response.history,
                        status=response.status,
                        message="Transient short-link error",
                    )
                if not 200 <= response.status < 300:
                    raise ValueError(f"Short-link request rejected ({response.status})")
                raw = await read_limited(
                    response, 65536, "GitHub presentation response too large"
                )
        link = json.loads(raw).get("url")
        if (
            not isinstance(link, str)
            or urlsplit(link).scheme not in {"http", "https"}
            or not urlsplit(link).netloc
        ):
            raise ValueError("Invalid short-link result")
        return link

    async def shorten(self, url):
        cfg = self.config.get("short_link", {})
        if not url or not cfg.get("enabled"):
            return url
        if url in self.cache:
            self.cache.move_to_end(url)
            return self.cache[url]
        return await self._links.run(url, self._shorten, url, cfg)

    async def _shorten(self, url, cfg):
        headers = {"Authorization": "Bearer " + cfg.get("token", "")}
        if cfg.get("access_client_id"):
            headers.update(
                {
                    "CF-Access-Client-Id": cfg["access_client_id"],
                    "CF-Access-Client-Secret": cfg.get("access_client_secret", ""),
                }
            )
        async with self._link_slots:
            for attempt in range(2):
                try:
                    link = await self._request_short_link(cfg, url, headers)
                    self.cache[url] = link
                    if len(self.cache) > 256:
                        self.cache.popitem(last=False)
                    return link
                except asyncio.CancelledError:
                    raise
                except (TimeoutError, aiohttp.ClientError) as exc:
                    if attempt == 0:
                        continue
                    detail = f": {exc}" if str(exc) else ""
                    self.log(
                        f"GitHub short-link fallback: {type(exc).__name__}{detail}"
                    )
                    return url
                except Exception as exc:
                    detail = f": {exc}" if str(exc) else ""
                    self.log(
                        f"GitHub short-link fallback: {type(exc).__name__}{detail}"
                    )
                    return url

    async def card(self, post):
        if not self.config.get("cards_enabled", True):
            return None
        try:
            return await self._cards.run(post, self._card, post)
        except Exception as exc:
            self.log(f"GitHub card fallback: {type(exc).__name__}")
            return None

    async def _card(self, post):
        async with self._card_slots:
            fonts, rows = await asyncio.to_thread(
                _prepare_card, post, self.config.get("font_path", "")
            )
            # Fetch only the text remaining after Markdown, wrapping and clipping.
            visible = "\n".join(
                [
                    post.repository,
                    post.language,
                    *(value for _, value in post.repo_stats),
                    *(text for row in rows for text, _, _ in row),
                    post.footer,
                ]
            )
            async with asyncio.TaskGroup() as group:
                avatar = group.create_task(self.assets.avatar(post.avatar_url))
                emojis = group.create_task(self.assets.emojis(visible))
            return await finish_write(
                self._render_cached,
                post,
                fonts,
                rows,
                avatar.result(),
                emojis.result(),
            )

    def _render_cached(self, post, fonts, rows, avatar, emoji_images):
        digest = hashlib.sha256(
            b"card-assets-v7" + repr(post).encode() + (avatar or b"")
        )
        for value, data in sorted(emoji_images.items()):
            digest.update(value.encode() + data)
        path = self.directory / f"{digest.hexdigest()}.png"
        # A cached file may be older than the cleanup cutoff. Protect it while
        # the caller is still waiting for the short URL before enqueueing.
        with self._cache_lock:
            if path.exists():
                os.utime(path, None)
                return str(path)
        _draw_card(post, path, fonts, rows, avatar, emoji_images)
        return str(path)

    def prune(self, referenced):
        cutoff = time.time() - 7 * 86400
        for path in self.directory.glob("*.png"):
            if str(path) in referenced:
                continue
            with self._cache_lock:
                try:
                    if path.stat().st_mtime < cutoff:
                        path.unlink()
                except FileNotFoundError:
                    continue


def plain_markdown(text):
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "[图片]", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"(?m)^\s{0,3}#{1,6}\s+", "", text)
    text = re.sub(r"(?m)^\s*[-*]\s+\[[xX]\]\s*", "☑ ", text)
    text = re.sub(r"(?m)^\s*[-*]\s+\[ \]\s*", "□ ", text)
    text = re.sub(r"(?m)^\s*[-*]\s+", "• ", text)
    text = text.replace("```", "").replace("**", "").replace("`", "").expandtabs(4)
    return emoji.emojize(text, language="alias")


def words(text):
    """Split text into ASCII words, whitespace runs, and single other units."""
    word = ""
    for value in units(text):
        if "!" <= value <= "~" or (value.isspace() and word.isspace()):
            if word.isspace() != value.isspace():
                yield word
                word = ""
            word += value
            continue
        if word:
            yield word
            word = ""
        if value.isspace():
            word = value
        else:
            yield value
    if word:
        yield word


def _advance(line, length, word, font, width):
    """Measure up to the first overflow, using CardFont's additive advances."""
    measure = getattr(font, "width", None)
    if measure and word not in {"\ufe0f", "\u200d"}:
        for value in units(word):
            length += measure(value)
            if length > width and not isclose(length, width):
                return length
        if length == width or not isclose(length, width):
            return length
    # Keep the original measurement for exact fits (fractional emoji widths),
    # standalone selectors/joiners, and fonts with kerning.
    return font.getlength(line + word)


def _wrapped_lines(text, font, width):
    for paragraph in plain_markdown(text).splitlines() or [""]:
        line, length = "", 0
        for word in words(paragraph):
            total = _advance(line, length, word, font, width)
            if total <= width:
                line += word
                length = total
            elif word.isspace():
                yield line
                line, length = "", 0
            elif (word_width := _advance("", 0, word, font, width)) <= width:
                yield line.rstrip()
                line, length = word, word_width
            else:
                for value in units(word):
                    total = _advance(line, length, value, font, width)
                    if line and total > width:
                        yield line
                        line = ""
                        total = font.getlength(value)
                    line += value
                    length = total
        yield line


def wrap_text(text, font, width, max_lines):
    lines = list(islice(_wrapped_lines(text, font, width), max_lines + 1))
    if len(lines) > max_lines:
        lines.pop()
        lines[-1] = fit(lines[-1] + "…", font, width)
    return lines


def fit(text, font, width):
    """Truncate text with an ellipsis so it fits on one line."""
    line, length = "", 0
    for value in units(text):
        length = _advance(line, length, value, font, width)
        if length > width:
            break
        line += value
    else:
        return text
    values = list(units(line))
    while values and font.getlength("".join(values) + "…") > width:
        values.pop()
    return "".join(values).rstrip() + "…"


def paste_avatar(image, raw, xy, size):
    """Paste raw image bytes as a round avatar; return False if they are unusable."""
    if not raw:
        return False
    try:
        with Image.open(io.BytesIO(raw)) as original:
            if original.width * original.height > 4_000_000:
                return False
            thumb = ImageOps.fit(original.convert("RGBA"), (size, size))
    except (OSError, ValueError, Image.DecompressionBombError):
        return False
    mask = Image.new("L", (size * 4,) * 2)
    ImageDraw.Draw(mask).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
    mask = mask.resize((size, size), Image.Resampling.LANCZOS)
    image.paste(thumb, xy, ImageChops.multiply(mask, thumb.getchannel("A")))
    return True


# Layout follows HuaJiBot.NET's CardBuilder: 500 logical px wide, drawn at 2x.
SCALE = 2
WIDTH = 500
GUTTER = 60
CONTENT_WIDTH = WIDTH - GUTTER - 20
FOOTER = 52
MIN_HEIGHT, MAX_HEIGHT = 200, 600
WHITE, MUTED, FAINT = "#ffffff", "#8b949e", "#a7a9b5"
CHANGE_COLORS = ("#2cbe4e", "#eb2431", "#ffc000")


def card_fonts(configured="", emoji_images=None):
    def font(size, bold=False, comic=False):
        return CardFont(size * SCALE, bold, emoji_images, configured, comic)

    return {
        "title": font(20),
        "subtitle": font(19, comic=True),
        "heading": font(20, True),
        "body": font(16),
        "sha": font(15),
        "footer": font(20),
    }


def card_rows(post, fonts):
    """Return content rows; each row is a list of (text, color, font) runs."""
    width = CONTENT_WIDTH * SCALE
    heading_font, body, sha = fonts["heading"], fonts["body"], fonts["sha"]
    rows = []
    heading = post.heading or post.title
    if post.number:
        prefix = post.number + " "
        lines = wrap_text(prefix + heading, heading_font, width, 3)
        first = lines[0].removeprefix(prefix)
        rows.append([(prefix, post.color, heading_font), (first, WHITE, heading_font)])
        rows += [[(line, WHITE, heading_font)] for line in lines[1:]]
    elif post.kind == "push":
        for line in wrap_text(heading, heading_font, width, 3):
            rows.append([(line, WHITE, heading_font)])
    for commit, subject in post.commits:
        if not commit:
            rows.append([(subject, FAINT, sha)])
            continue
        label = commit + "  "
        room = width - sha.getlength(label)
        rows.append([(label, FAINT, sha), (fit(subject, body, room), "#c9d1d9", body)])
    if post.kind != "push":
        for line in wrap_text("\n".join(post.lines), body, width, 14):
            rows.append([(line, "#e6edf3", body)])
    return rows


def draw_row(image, position, row):
    x, y = position
    size = max(font.size for _, _, font in row)
    for text, color, font in row:
        x = font.draw(image, (x, y + round((size - font.size) * 0.75)), text, color)


def _prepare_card(post, configured_font):
    fonts = card_fonts(configured_font)
    return fonts, card_rows(post, fonts)


def render_card(post, path, configured_font="", avatar=None, emoji_images=None):
    fonts, rows = _prepare_card(post, configured_font)
    _draw_card(post, path, fonts, rows, avatar, emoji_images)


def _draw_card(post, path, fonts, rows, avatar, emoji_images):
    for font in fonts.values():
        font.assets = emoji_images or {}
    line_heights = [round(max(f.size for _, _, f in row) * 1.3) for row in rows]
    top = 76 * SCALE
    height = min(
        MAX_HEIGHT * SCALE,
        max(MIN_HEIGHT * SCALE, top + sum(line_heights) + (FOOTER + 8) * SCALE),
    )
    image = Image.new("RGB", (WIDTH * SCALE, height), "#000000")
    draw = ImageDraw.Draw(image)
    left = GUTTER * SCALE

    icon = post.icon or {
        "push": "git-commit",
        "issues": "issue-opened",
        "issue_comment": "comment",
    }.get(post.kind, "git-commit")
    draw_icon(image, icon, post.color, (15 * SCALE, 15 * SCALE), 30 * SCALE)

    changes = []
    if post.changes:
        changes = [
            (f" {sign}{count}", color)
            for sign, count, color in zip(
                "+-~", post.changes, CHANGE_COLORS, strict=True
            )
            if count
        ]
    change_width = sum(fonts["title"].getlength(text) for text, _ in changes)
    x = WIDTH * SCALE - 12 * SCALE - change_width
    for text, color in changes:
        x = fonts["title"].draw(image, (x, 8 * SCALE), text, color)
    title_room = WIDTH * SCALE - left - 10 * SCALE - change_width - 8 * SCALE
    fonts["title"].draw(
        image,
        (left, 8 * SCALE),
        fit(post.repository.replace("/", " / "), fonts["title"], title_room),
        "#a7a9b5",
    )

    x, y = left, 36 * SCALE
    sub = fonts["subtitle"]
    if post.language:
        dot = 7 * SCALE
        cy = y + sub.size // 2 + 2 * SCALE
        draw.ellipse(
            (x, cy - dot, x + 2 * dot, cy + dot),
            fill=LANGUAGE_COLORS.get(post.language, MUTED),
        )
        x = sub.draw(image, (x + 2 * dot + 6 * SCALE, y), post.language, MUTED)
    icon_size = 16 * SCALE
    for name, value in post.repo_stats:
        x += 14 * SCALE
        if x + icon_size + sub.getlength(value) > WIDTH * SCALE - 10 * SCALE:
            break
        draw_icon(image, name, MUTED, (round(x), y + 4 * SCALE), icon_size)
        x = sub.draw(image, (x + icon_size + 5 * SCALE, y), value, MUTED)

    y = top
    bottom = height - FOOTER * SCALE
    for row, line_height in zip(rows, line_heights, strict=True):
        if y + line_height > bottom:
            break
        draw_row(image, (left, y), row)
        y += line_height
    if sum(line_heights) > bottom - top:
        fade = 36 * SCALE
        gradient = Image.linear_gradient("L").resize((WIDTH * SCALE, fade))
        black = Image.new("RGB", (WIDTH * SCALE, fade), "#000000")
        image.paste(black, (0, bottom - fade), gradient)
        draw.rectangle((0, bottom, WIDTH * SCALE, height), fill="#000000")

    footer_x = left
    avatar_size = 24 * SCALE
    avatar_y = height - 38 * SCALE
    if paste_avatar(image, avatar, (footer_x, avatar_y), avatar_size):
        footer_x += avatar_size + 8 * SCALE
    fonts["footer"].draw(
        image,
        (footer_x, height - 37 * SCALE),
        fit(post.footer, fonts["footer"], WIDTH * SCALE - footer_x - 10 * SCALE),
        "#a7a9b5",
    )

    save_png(path, image)
