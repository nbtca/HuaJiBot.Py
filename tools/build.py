"""Build an installable plugin ZIP from an explicit allowlist (never package local config)."""

import json
import re
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
FILES = [
    "__init__.py",
    "huaji/__init__.py",
    "main.py",
    "huaji/news.py",
    "huaji/news_card.py",
    "huaji/news_selection.py",
    "docs/news.md",
    "huaji/routing.py",
    "huaji/services.py",
    "huaji/state.py",
    "huaji/health.py",
    "huaji/business.py",
    "huaji/github_bridge.py",
    "huaji/octicons.py",
    "huaji/card_assets.py",
    "huaji/ticket_card.py",
    "huaji/push_rules.py",
    "huaji/qq_delivery.py",
    "views/push-rules/index.html",
    "views/push-rules/app.js",
    "views/push-rules/style.css",
    ".astrbot-plugin/i18n/zh-CN.json",
    "huaji/transports.py",
    "huaji/runtime.py",
    "huaji/summaries.py",
    "huaji/configuration.py",
    "metadata.yaml",
    "requirements.txt",
    "_conf_schema.json",
    "README.md",
    "docs/configuration.md",
    "docs/development.md",
    "docs/github.md",
    "docs/migration.md",
    "docs/minecraft.md",
    "docs/reliability.md",
    "docs/images/card-push.webp",
    "docs/images/card-issue.webp",
    "LICENSE",
    "NOTICE",
    "assets/octicons/LICENSE",
    "assets/octicons/SOURCE.json",
    "assets/fonts/SOURCE.json",
    "assets/fonts/OFL-ComicNeue.txt",
    "assets/fonts/OFL-MaoKenTangYuan.txt",
    "assets/fonts/ComicNeue-Regular.woff2",
    "assets/fonts/ComicNeue-Bold.woff2",
    "assets/fonts/MaoKenTangYuan-Regular.woff2",
    "assets/fonts/MaoKenTangYuan-Bold.woff2",
]
for icon in json.loads(
    (ROOT / "assets/octicons/SOURCE.json").read_text(encoding="utf-8")
)["source_paths"]:
    FILES.extend([f"assets/octicons/{icon}.svg", f"assets/octicons/{icon}.png"])


def build():
    version = re.search(
        r"^version:\s*v?(\S+)",
        (ROOT / "metadata.yaml").read_text(encoding="utf-8"),
        re.M,
    )[1]
    target = ROOT / f"dist/astrbot_plugin_huaji-v{version}.zip"
    target.parent.mkdir(exist_ok=True)
    with ZipFile(target, "w", ZIP_DEFLATED) as archive:
        for name in FILES:
            archive.write(ROOT / name, name)
    print(target)
    return target


if __name__ == "__main__":
    build()
