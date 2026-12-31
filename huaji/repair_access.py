"""Bind a short-lived Saturday grant to the QQ group member who started sign-in."""

import asyncio
import base64
import hashlib
import json
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlencode

import aiohttp
from aiohttp import web

from . import saturday
from .shared_io import read_limited

ISSUER = "https://auth.app.nbtca.space/oidc"
TOKEN_URL = ISSUER + "/token"
RESOURCE = "https://api.nbtca.space"
_COOKIE = "__Host-huaji-"
_PAGE = Path(__file__).resolve().parents[1] / "views/saturday/confirm.html"
_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
}
PREFIX = "【维修查询】"
_LOGIN = "请发送 /维修 绑定，用自己的 NBTCA 账号登录。"
_INVALID = "这次登录没有生效。请回到原群，重新发送 /维修 绑定。"
_PRIVATE = re.compile(r"【维修查询】|[/／]维修|/saturday/(?:login|callback)\b", re.I)


def contains_repair(text):
    return bool(_PRIVATE.search(text))


@dataclass(eq=False)
class SignIn:
    expires: float
    link: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    browsers: dict[str, str] = field(default_factory=dict, repr=False)
    confirmation: str = ""
    token: str = field(default="", repr=False)
    token_expiry: float = 0


def _challenge(verifier):
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def _message(text, status=400):
    return web.Response(status=status, text=text, headers=_HEADERS)


def _confirmation_page(template, confirmation):
    nonce = secrets.token_urlsafe(24)
    headers = dict(_HEADERS)
    headers["Content-Security-Policy"] += (
        f"; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; base-uri 'none'"
    )
    return web.Response(
        content_type="text/html",
        text=template.replace("{{nonce}}", nonce).replace(
            "{{confirmation}}", confirmation
        ),
        headers=headers,
    )


class RepairAccess:
    def __init__(self, config, http):
        self.config = config
        self.http = http
        self.pending = {}
        self.sessions = {}
        self.closed = False

    @property
    def enabled(self):
        return not self.closed and bool(
            self.config.get("saturday", {}).get("client_id")
        )

    def tickets_allowed(self, origin):
        return (
            self.config.get("tickets_enabled", False)
            and origin in self.config.get("allowed_sessions", ())
            and origin in self.config["repair"]["reminder_sessions"]
        )

    def allowed(self, origin):
        return self.enabled and self.tickets_allowed(origin)

    def unavailable(self, origin):
        if self.tickets_allowed(origin):
            return "个人维修查询尚未开启。发 /工单 可以查看进行中的工单。"
        return "本群未开启工单查询。需要报修或查看自己的记录，请到 https://nbtca.space/repair"

    def register(self, app):
        app.router.add_get("/saturday/login", self.start, allow_head=False)
        app.router.add_get("/saturday/callback", self.callback, allow_head=False)

    def close(self):
        self.closed = True
        self.sessions.clear()
        self.pending.clear()

    def prune(self):
        now = time.monotonic()
        for cache in (self.pending, self.sessions):
            for key, record in list(cache.items()):
                if not self.allowed(key[0]) or record.expires <= now:
                    del cache[key]

    def _current(self, key, record):
        return (
            self.allowed(key[0])
            and self.pending.get(key) is record
            and record.expires > time.monotonic()
        )

    async def start(self, request):
        self.prune()
        link = request.query.get("request")
        record = next(
            (r for r in self.pending.values() if r.link == link and link), None
        )
        if not record:
            return _message(_INVALID)
        cfg = self.config["saturday"]
        # QQ can fetch a link preview before the user's browser opens it.
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        if len(record.browsers) >= 8:
            del record.browsers[next(iter(record.browsers))]
        record.browsers[state] = verifier
        params = urlencode(
            {
                "client_id": cfg["client_id"],
                "redirect_uri": cfg["origin"] + "/saturday/callback",
                "response_type": "code",
                "resource": RESOURCE,
                "scope": "events:read",
                "code_challenge": _challenge(verifier),
                "code_challenge_method": "S256",
                "state": state,
            }
        )
        redirect = web.HTTPFound(ISSUER + "/auth?" + params, headers=_HEADERS)
        redirect.set_cookie(
            _COOKIE + state,
            verifier,
            httponly=True,
            secure=True,
            samesite="Lax",
            path="/",
            max_age=300,
        )
        raise redirect

    async def _exchange(self, code, verifier):
        cfg = self.config["saturday"]
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "client_id": cfg["client_id"],
            "redirect_uri": cfg["origin"] + "/saturday/callback",
            "resource": RESOURCE,
        }
        async with self.http.post(
            TOKEN_URL, data=data, allow_redirects=False, timeout=8
        ) as reply:
            if reply.status != 200 or reply.content_type != "application/json":
                raise saturday.Reauthorize
            grant = json.loads(await read_limited(reply, 32768))
        if (
            not isinstance(grant, dict)
            or grant.get("token_type") not in ("Bearer", "bearer")
            or grant.get("scope", "events:read") != "events:read"
            or type(grant.get("expires_in")) is not int
            or grant["expires_in"] <= 0
            or not isinstance(grant.get("access_token"), str)
            or not grant["access_token"]
        ):
            raise saturday.Reauthorize
        return grant["access_token"], min(grant["expires_in"], 3600)

    async def callback(self, request):
        self.prune()
        params = request.query
        state = params.get("state")
        verifier = request.cookies.get(_COOKIE + (state or ""), "")
        if (
            not state
            or not verifier
            or not verifier.isascii()
            or params.get("iss", ISSUER) != ISSUER
        ):
            return _message(_INVALID)
        match = next(
            ((key, r) for key, r in self.pending.items() if state in r.browsers), None
        )
        if not match or not secrets.compare_digest(match[1].browsers[state], verifier):
            return _message(_INVALID)
        key, record = match
        del record.browsers[state]
        if "error" in params or not params.get("code"):
            return _message(_INVALID)
        now = time.monotonic()
        try:
            token, lifetime = await self._exchange(params["code"], verifier)
            if not self._current(key, record):
                return _message(_INVALID)
            await saturday.profile_id(self.http, token)
            template = await asyncio.to_thread(_PAGE.read_text, encoding="utf-8")
        except (
            saturday.SaturdayError,
            aiohttp.ClientError,
            OSError,
            ValueError,
            RecursionError,
        ):
            return _message(_INVALID)
        if (
            not self._current(key, record)
            or record.token
            or now + lifetime <= time.monotonic()
        ):
            return _message(_INVALID)
        record.link = ""
        record.browsers.clear()
        record.token = token
        record.token_expiry = now + lifetime
        record.expires = min(record.expires, record.token_expiry)
        record.confirmation = secrets.token_hex(6)
        response = _confirmation_page(template, record.confirmation)
        response.del_cookie(_COOKIE + state, path="/", secure=True, httponly=True)
        return response

    def discard_exposed(self, text, origin=None, sender=None):
        """Drop a grant if someone else posted its code or it appeared outside sign-in."""
        if not self.pending or "确认" not in text:
            return
        codes = set(re.findall(r"确认\s*([0-9a-f]{12})", text.lower()))
        if codes:
            for key, record in list(self.pending.items()):
                if key != (origin, sender) and record.confirmation in codes:
                    del self.pending[key]

    async def command(self, origin, sender, argument):
        self.prune()
        self.discard_exposed(argument, origin, sender)
        if not self.allowed(origin):
            return self.unavailable(origin)
        if not sender or sender in {"0", "None", "unknown"}:
            return "无法确认你的 QQ 身份，请用本人账号重新发送命令。"
        key = origin, sender
        if argument in {"登录", "绑定"}:
            if key not in self.pending and len(self.pending) >= 256:
                return "登录请求较多，请稍后再试。"
            record = self.pending[key] = SignIn(time.monotonic() + 300)
            return (
                "请在 5 分钟内用本人账号登录，再按页面提示回到本群确认。不要转发链接或替别人确认。\n"
                + self.config["saturday"]["origin"]
                + "/saturday/login?request="
                + record.link
            )
        if argument in {"退出", "解绑"}:
            self.pending.pop(key, None)
            self.sessions.pop(key, None)
            return "已解绑。机器人已停止使用你在本群的授权。"
        if argument.startswith("确认"):
            record = self.pending.get(key)
            if (
                not record
                or not record.confirmation
                or argument != "确认 " + record.confirmation
            ):
                return (
                    "这次确认没有生效。请在原群重新发送 /维修 绑定，并用本人账号登录。"
                )
            del self.pending[key]
            record.confirmation = ""
            record.expires = record.token_expiry
            self.sessions[key] = record
            return "绑定成功，本群授权最长有效 1 小时。发 /维修 队列 查看进度，发 /维修 42 查询 42 号工单，发 /维修 解绑 退出。"
        if argument != "队列" and not (
            re.fullmatch("[1-9][0-9]{0,18}", argument) and int(argument) < 2**63
        ):
            return (
                "群里只能查询队列和单号状态。发送 /维修 绑定、/维修 队列、/维修 42 或 /维修 解绑。\n"
                "个人工单请到 https://nbtca.space/repair 查看。"
            )
        session = self.sessions.get(key)
        if not session:
            return _LOGIN
        try:
            async with asyncio.timeout(max(0, session.expires - time.monotonic())):
                answer = await saturday.query(
                    self.http,
                    session.token,
                    int(argument) if argument != "队列" else None,
                )
        except (saturday.Reauthorize, TimeoutError):
            if self.sessions.get(key) is session:
                del self.sessions[key]
            return _LOGIN
        except saturday.SaturdayError:
            answer = (
                "这次没查全，暂时无法统计。"
                if argument == "队列"
                else "当前无法查看这张工单。"
            )
        self.prune()
        return answer if self.sessions.get(key) is session else None
