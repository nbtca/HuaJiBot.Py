"""Append one command to the existing QQ group panel from inside AstrBot."""

import argparse
import asyncio
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import aiohttp
from botpy.http import Token

DATA = Path("data")


def read(path):
    return json.loads((DATA / path).read_text(encoding="utf-8-sig"))


async def update(args):
    (bot,) = [
        p for p in read("cmd_config.json")["platform"] if p["type"] == "qq_official"
    ]
    settings = read("config/astrbot_plugin_huaji_config.json")
    groups = {
        s.split(":")[-1] for s in settings["allowed_sessions"] if ":GroupMessage:" in s
    }
    pid = Path(args.panel_file).read_text().strip()
    if not groups or not re.fullmatch(r"p_[A-Za-z0-9_-]+", pid):
        raise ValueError("Check panel ID and allowed groups")
    appid = str(bot["appid"])
    token = Token(appid, bot["secret"])
    await token.check_token()
    headers = {"Authorization": token.get_string(), "X-Union-Appid": appid}
    async with aiohttp.ClientSession(
        headers=headers, timeout=aiohttp.ClientTimeout(total=15)
    ) as http:

        async def call(method="GET", **kwargs):
            url = f"https://api.sgroup.qq.com/v2/panels/{pid}"
            async with http.request(
                method, url, allow_redirects=False, **kwargs
            ) as resp:
                data = await resp.json(content_type=None) if resp.status != 204 else {}
                if resp.status not in (200, 204) or data.get("code"):
                    raise RuntimeError(
                        f"QQ HTTP {resp.status}, code {data.get('code')}"
                    )
                return data

        def check(data):
            if (
                data["panel_id"] != pid
                or data["scope"] != "group"
                or data["target_type"] != "specific"
                or set(data["group_openids"]) != groups
            ):
                raise RuntimeError("Unexpected panel or group scope")
            print(
                "version",
                data["version"],
                "groups",
                len(groups),
                "commands",
                [i["name"] for i in data["panel"]["items"]],
            )

        current = await call()
        check(current)
        items = current["panel"]["items"]
        entry = {"name": args.name, "desc": args.description, "type": "command"}
        for item in items:
            if item["name"] == args.name:
                if any(item.get(k) != v for k, v in entry.items()):
                    raise RuntimeError("Command already exists with different settings")
                print("Already configured")
                return
        print("Append", entry)
        if args.apply_version is None:
            return
        if str(current["version"]) != args.apply_version:
            raise RuntimeError("Version changed, inspect again")
        panel = {**current["panel"], "items": [*items, entry]}
        os.umask(0o077)
        folder = (
            DATA
            / "huaji-backups"
            / datetime.now(timezone.utc).strftime("qq-panel-%Y%m%d-%H%M%S")
        )
        folder.mkdir()
        (folder / "before.json").write_text(
            json.dumps(current, ensure_ascii=False), encoding="utf8"
        )
        print("Backup", folder)
        if await call() != current:
            raise RuntimeError("Panel changed, inspect again")
        await call("PUT", json={"panel": panel})
        after = await call()
        check(after)
        if after["panel"] != panel:
            raise RuntimeError("Panel readback mismatch")
        print("Verified panel and unchanged group scope")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name")
    parser.add_argument("description")
    parser.add_argument(
        "--panel-file", default="data/huaji-backups/qq-slash-20261202-000258/panel-id"
    )
    parser.add_argument("--apply-version")
    asyncio.run(update(parser.parse_args()))
