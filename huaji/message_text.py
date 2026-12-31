"""Split outgoing text while preserving the original characters and separators."""

import re
import unicodedata

import emoji

_LINK = re.compile(r'https?://[^\s<>"`，。！？；、）】》」』”’]+', re.I)
_SENTENCE = re.compile(r"[。！？；]|[.!?;](?=\s)")


def _links(text, limit):
    for match in _LINK.finditer(text):
        start, end = match.span()
        if text[end - 1] in ".,!":
            end -= 1
        if start and text[start - 1] == "(" and text[end - 1] == ")":
            end -= 1
        if end - start <= limit:
            yield start, end


def _preferred_end(text, start, stop, limit):
    earliest = min(start + limit * 65 // 100, len(text) - limit)
    while start < stop and text[start].isspace():
        start += 1
    paragraph = max(
        (
            i + len(s)
            for s in ("\n\n", "\r\n\r\n")
            if (i := text.rfind(s, start, stop)) != -1
        ),
        default=0,
    )
    if paragraph and paragraph >= earliest:
        return paragraph
    line = text.rfind("\n", start, stop) + 1
    if line and (line >= earliest or text.find("\n", line, line + limit) != -1):
        return line
    start = max(start, earliest - 1)
    # Include one lookahead character for sentence punctuation in Latin text.
    end = 0
    for match in _SENTENCE.finditer(text, start, stop + 1):
        if match.end() <= stop:
            end = match.end()
    return (
        end
        or max(text.rfind(" ", start, stop), text.rfind("\t", start, stop)) + 1
        or stop
    )


def _unit_start(text, start, cut, limit):
    if text[cut - 1] == "\r" and text[cut] == "\n":
        return cut - 1
    if not text[cut].isascii() and not text[cut].isalnum():
        for match in emoji.emoji_list(text[start : cut + limit]):
            if match["match_start"] < cut - start < match["match_end"]:
                cut = start + match["match_start"]
                break
    while cut > start and (
        unicodedata.category(text[cut]).startswith("M")
        or "\U0001f3fb" <= text[cut] <= "\U0001f3ff"
        or text[cut] == "\u200d"
        or text[cut - 1] == "\u200d"
    ):
        cut -= 1
    return cut


def message_parts(text: str, limit: int, *, prefer_breaks: bool = True) -> list[str]:
    """Return lossless parts of at most limit characters, optionally favoring natural breaks.

    Both modes keep links and display units intact when they fit. The limit must be positive.
    """
    if limit < 1:
        raise ValueError("Message length limit must be positive")
    if len(text) <= limit:
        return [text] if text else []
    parts = []
    links = _links(text, limit)
    link = next(links, None)
    start = 0
    while start + limit < len(text):
        stop = start + limit
        while link and link[1] <= stop:
            link = next(links, None)
        if link and start < link[0] < stop:
            stop = link[0]
        cut = _preferred_end(text, start, stop, limit) if prefer_breaks else stop
        end = _unit_start(text, start, cut, limit)
        if end <= start:
            end = stop
        parts.append(text[start:end])
        start = end
    parts.append(text[start:])
    return parts
