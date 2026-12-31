"""Cached GitHub avatars and color emoji assets for the Pillow card renderer."""

import asyncio
import hashlib
import io
import time
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import emoji
from PIL import Image, ImageDraw, ImageFont

from .shared_io import SharedTasks, finish_write, read_limited

TWEMOJI_VERSION = "17.0.0"
_ASSET_CONCURRENCY = 6


def units(text):
    """Yield complete emoji sequences and individual non-emoji characters."""
    if len(text) == 1 or text.isascii():
        yield from text
        return
    position = 0
    for match in emoji.emoji_list(text):
        yield from text[position : match["match_start"]]
        yield match["emoji"]
        position = match["match_end"]
    yield from text[position:]


def emoji_key(value):
    if "\u200d" not in value:
        value = value.replace("\ufe0f", "")
    return "-".join(f"{ord(character):x}" for character in value)


def _emoji_keys(text):
    values = dict.fromkeys(match["emoji"] for match in emoji.emoji_list(text))
    return {value: emoji_key(value) for value in values}


def image_bytes(raw, size_limit):
    with Image.open(io.BytesIO(raw)) as image:
        if image.width * image.height > 4_000_000:
            raise ValueError("Card asset dimensions too large")
        image = image.convert("RGBA")
        image.thumbnail((size_limit, size_limit))
        output = io.BytesIO()
        image.save(output, format="PNG")
        return output.getvalue()


@lru_cache(maxsize=128)
def _cached_png(path, size, mtime_ns, length):
    # Keep only validated thumbnails. A change on disk invalidates the entry.
    return image_bytes(path.read_bytes(), size)


def _read_asset(path, size, limit):
    try:
        stat = path.stat()
        if stat.st_size <= limit:
            data = _cached_png(path, size, stat.st_mtime_ns, stat.st_size)
            return data, time.time() - stat.st_mtime < 7 * 86400
    except (OSError, ValueError, Image.DecompressionBombError):
        pass
    return None, False


def save_png(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    # A cancelled caller can retry while the first worker is finishing its write.
    temporary = path.with_suffix(f".{uuid4().hex}.tmp")
    try:
        if isinstance(data, Image.Image):
            data.save(temporary, format="PNG")
        else:
            temporary.write_bytes(data)
        temporary.replace(path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


class CardAssets:
    def __init__(self, http, directory, log):
        self.http, self.directory, self.log = http, directory, log
        self.pending = SharedTasks()
        self.semaphore = asyncio.Semaphore(_ASSET_CONCURRENCY)
        self._reads = asyncio.Semaphore(_ASSET_CONCURRENCY)

    async def get(self, key, urls, limit, size):
        return await self.pending.run(key, self.load, key, urls, limit, size)

    async def load(self, key, urls, limit, size):
        path = self.directory / (hashlib.sha256(key.encode()).hexdigest() + ".png")
        async with self._reads:
            cached, fresh = await asyncio.to_thread(_read_asset, path, size, limit)
        if fresh:
            return cached
        try:
            async with self.semaphore, asyncio.timeout(5):
                for url in urls:
                    try:
                        async with asyncio.timeout(4):
                            result = await self._download(url, limit, size)
                        await finish_write(save_png, path, result)
                        return result
                    except Exception:
                        continue
        except TimeoutError:
            pass
        self.log("Card asset download unavailable; using cached or local fallback.")
        return cached

    async def _download(self, url, limit, size):
        async with self.http.get(url, allow_redirects=False) as response:
            if response.status != 200:
                raise ValueError("Card asset unavailable")
            raw = await read_limited(response, limit, "Card asset response too large")
        return await asyncio.to_thread(image_bytes, raw, size)

    async def avatar(self, url):
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.hostname != "avatars.githubusercontent.com":
            return None
        query = dict(parse_qsl(parts.query))
        query["s"] = "96"
        sized = urlunsplit(
            (parts.scheme, parts.netloc, parts.path, urlencode(query), "")
        )
        return await self.get("avatar:" + sized, [sized], 524288, 96)

    async def emojis(self, text):
        if text.isascii():
            return {}
        keys = await asyncio.to_thread(_emoji_keys, text)
        if not keys:
            return {}
        # Multiple spellings (e.g. with and without VS16) can use one PNG.
        unique = dict.fromkeys(keys.values())
        queue = iter(unique)
        images = {}

        async def worker():
            for key in queue:
                urls = [
                    f"https://cdn.jsdelivr.net/gh/jdecked/twemoji@{TWEMOJI_VERSION}/assets/72x72/{key}.png",
                    f"https://raw.githubusercontent.com/jdecked/twemoji/v{TWEMOJI_VERSION}/assets/72x72/{key}.png",
                ]
                try:
                    data = await self.get(
                        "twemoji:" + TWEMOJI_VERSION + ":" + key, urls, 65536, 72
                    )
                except Exception:
                    continue
                if data:
                    images[key] = data

        try:
            async with asyncio.timeout(5.5), asyncio.TaskGroup() as group:
                for _ in range(min(_ASSET_CONCURRENCY, len(unique))):
                    group.create_task(worker())
        except TimeoutError:
            pass
        return {value: images[key] for value, key in keys.items() if key in images}


@lru_cache(maxsize=128)
def _emoji_tile(raw, size):
    with Image.open(io.BytesIO(raw)) as asset:
        return asset.convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)


FONT_DIRECTORY = Path(__file__).resolve().parents[1] / "assets/fonts"
LATIN = ("ComicNeue-Regular.woff2", "ComicNeue-Bold.woff2")
CJK = ("MaoKenTangYuan-Regular.woff2", "MaoKenTangYuan-Bold.woff2")


@lru_cache(maxsize=64)
def _face(path, size):
    return ImageFont.truetype(str(path), size)


@lru_cache(maxsize=4096)
def _covers(path, character):
    face = _face(path, 20)
    mask, missing = face.getmask(character), face.getmask("\U0010ffff")
    return mask.size != missing.size or bytes(mask) != bytes(missing)


class CardFont:
    """Draw text with MaoKen TangYuan, Comic Neue, and emoji images.

    `comic` puts Comic Neue first for Latin text. `extra` is an optional
    user font tried after the packaged ones.
    """

    def __init__(self, size, bold=False, assets=None, extra="", comic=False):
        self.size = size
        self.assets = assets or {}
        index = 1 if bold else 0
        self.paths = [FONT_DIRECTORY / CJK[index], FONT_DIRECTORY / LATIN[index]]
        if comic:
            self.paths.reverse()
        if extra and Path(extra).is_file():
            self.paths.append(Path(extra))
        self.widths = {}
        self._labels = {}

    def face(self, character):
        for path in self.paths[:-1]:
            if _covers(path, character[0]):
                return _face(path, self.size)
        return _face(self.paths[-1], self.size)

    def width(self, value):
        if value not in self.widths:
            self.widths[value] = (
                self.size * 1.1
                if emoji.is_emoji(value)
                else self.face(value).getlength(value)
            )
        return self.widths[value]

    def getlength(self, text):
        return sum(self.width(value) for value in units(text))

    def draw(self, image, position, text, fill):
        draw = ImageDraw.Draw(image)
        x, y = position
        ascent = _face(self.paths[0], self.size).getmetrics()[0]
        for value in units(text):
            if not emoji.is_emoji(value):
                face = self.face(value)
                # Align baselines across faces with different ascents.
                draw.text(
                    (x, y + ascent - face.getmetrics()[0]), value, font=face, fill=fill
                )
            elif raw := self.assets.get(value):
                rendered = _emoji_tile(bytes(raw), self.size)
                image.paste(
                    rendered,
                    (round(x), round(y + ascent - self.size * 0.9)),
                    rendered,
                )
            elif value in ("☑", "☑️"):
                side = self.size - 1
                left, top = round(x), round(y)
                stroke = max(1, self.size // 10)
                draw.rounded_rectangle(
                    (left, top, left + side, top + side),
                    radius=stroke,
                    outline=fill,
                    width=stroke,
                )
                draw.line(
                    [
                        (left + side * 0.22, top + side * 0.5),
                        (left + side * 0.43, top + side * 0.72),
                        (left + side * 0.8, top + side * 0.3),
                    ],
                    fill=fill,
                    width=stroke + 1,
                )
            else:
                # Preserve meaning without drawing a missing-glyph box offline.
                if value not in self._labels:
                    name = emoji.demojize(value, language="alias").strip(":")
                    self._labels[value] = name[:4]
                small = _face(self.paths[0], max(8, self.size // 3))
                draw.text(
                    (x, y + ascent - small.getmetrics()[0]),
                    self._labels[value],
                    font=small,
                    fill=fill,
                )
            x += self.width(value)
        return x
