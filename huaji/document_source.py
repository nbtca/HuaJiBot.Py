import asyncio
import hashlib
import json
import re
from time import monotonic, time

import aiohttp

from .shared_io import read_limited

_URL = "https://docs.nbtca.space/docs-api/bundle.json"


def _validated_files(data):
    bundle = json.loads(data)
    files = bundle.get("files") if isinstance(bundle, dict) else None
    if not isinstance(files, list) or not files:
        raise ValueError("Expected a nonempty document bundle")
    paths = set()
    for item in files:
        if not isinstance(item, dict):
            raise ValueError("Invalid document entry")
        path, text = item.get("path"), item.get("content")
        if (
            not isinstance(path, str)
            or not re.fullmatch(r"(?:[\w-]+/)*[\w-]+\.md", path)
            or path in paths
            or not isinstance(text, str)
        ):
            raise ValueError("Invalid document path or content")
        paths.add(path)
        raw = text.encode()
        blob = f"blob {len(raw)}\0".encode() + raw
        if hashlib.sha1(blob, usedforsecurity=False).hexdigest() != item.get("sha"):
            raise ValueError("Document does not match its Git blob ID")
    return files


class DocumentSource:
    def __init__(self, http, log):
        self._http = http
        self._log = log
        self._lock = asyncio.Lock()
        self._files = []
        self._etag = None
        self._next = 0
        self.last_success = self.last_failure = self.last_change = None

    @property
    def stale(self):
        return (
            bool(self._files)
            and self.last_failure is not None
            and self.last_failure > self.last_success
        )

    def report(self):
        return {
            "files": len(self._files),
            "last_success": self.last_success,
            "last_failure": self.last_failure,
            "last_change": self.last_change,
            "stale": self.stale,
        }

    async def load(self, *, revalidate=False) -> list[dict]:
        """Return the shared snapshot, or an empty list until a download succeeds.

        Treat the list and its entries as read-only. Its identity changes on updates.
        """
        if self._lock.locked() and (self._files or revalidate):
            return self._files
        async with self._lock:
            now = monotonic()
            check = revalidate and self._etag and not self.stale
            if self._http is None or (now < self._next and not check):
                return self._files
            try:
                files, etag = await self._download()
            except (aiohttp.ClientError, OSError, ValueError, RecursionError) as exc:
                self._log("Document refresh failed: " + type(exc).__name__)
                self.last_failure = time()
                self._next = now + 60
            else:
                self.last_success = time()
                if files != self._files:
                    self._files = files
                    self.last_change = self.last_success
                self._etag = etag
                self._next = now + 900
            return self._files

    async def _download(self):
        headers = {"If-None-Match": self._etag} if self._etag else {}
        async with self._http.get(
            _URL, headers=headers, allow_redirects=False, timeout=12
        ) as response:
            if response.status == 304 and self._etag:
                return self._files, self._etag
            if response.status != 200:
                raise ValueError("Unexpected document response status")
            data = await read_limited(response, 4_000_000)
            etag = response.headers.get("ETag")
        return await asyncio.to_thread(_validated_files, data), etag
