"""Translate the local HTTP API and ServerlessMQ envelopes into plugin calls."""

import hashlib
import hmac
import json

from aiohttp import web

from .state import QueueFull


def github_envelope(value):
    if value.get("type") != "webhook":
        return None
    wrapped = value.get("data")
    if not isinstance(wrapped, dict) or not isinstance(
        wrapped.get("headers", {}), dict
    ):
        raise ValueError("Invalid GitHub MQ envelope")
    headers = {str(k).lower(): v for k, v in wrapped.get("headers", {}).items()}

    def header(name):
        item = headers.get(name, "")
        if isinstance(item, list):
            item = item[0] if item else ""
        if not isinstance(item, str):
            raise ValueError("Invalid GitHub MQ header")
        return item

    body = wrapped.get("body")
    if isinstance(body, str):
        body = json.loads(body)
    if not isinstance(body, dict):
        raise ValueError("Invalid GitHub MQ body")
    return header("x-github-event"), body, header("x-github-delivery")


def push_app(cfg, enqueue, github_event, health):
    token = cfg.get("token", "")
    if cfg.get("enabled") and len(token) < 24:
        raise ValueError("推送接口 token 至少 24 字符")
    authorization = ("Bearer " + token).encode()
    secret = cfg.get("github_secret", "")

    async def push(request):
        if not hmac.compare_digest(
            request.headers.get("Authorization", "").encode(), authorization
        ):
            raise web.HTTPUnauthorized()
        try:
            data = await request.json()
            key, origin, text = data["id"], data["session"], data["text"]
            if (
                not all(isinstance(x, str) for x in (key, origin, text))
                or not 1 <= len(key) <= 128
            ):
                raise ValueError("Invalid payload")
            if not enqueue(f"push:{origin}:{key}", origin, text):
                raise web.HTTPForbidden()
        except QueueFull:
            raise web.HTTPServiceUnavailable(headers={"Retry-After": "30"}) from None
        except (KeyError, ValueError, TypeError):
            raise web.HTTPBadRequest() from None
        return web.json_response({"status": "queued"}, status=202)

    async def github(request):
        if len(secret) < 24:
            raise web.HTTPNotFound()
        raw = await request.read()
        expected = (
            "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        )
        if not hmac.compare_digest(
            expected.encode(), request.headers.get("X-Hub-Signature-256", "").encode()
        ):
            raise web.HTTPUnauthorized()
        try:
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError("Invalid GitHub body")
            await github_event(
                request.headers.get("X-GitHub-Event", ""),
                body,
                request.headers.get("X-GitHub-Delivery", ""),
            )
        except QueueFull:
            raise web.HTTPServiceUnavailable(headers={"Retry-After": "30"}) from None
        except (ValueError, KeyError, TypeError):
            raise web.HTTPBadRequest() from None
        return web.json_response({"status": "accepted"}, status=202)

    app = web.Application(client_max_size=1_000_000)
    if cfg.get("enabled"):
        app.router.add_post("/push", push)
        app.router.add_post("/github", github)
    if cfg.get("health_enabled"):
        app.router.add_get("/healthz", health)
    return app
