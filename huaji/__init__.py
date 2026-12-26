"""HuaJiBot.Py: AstrBot business-plugin port."""

import re
from pathlib import Path

REVISION = "local"
VERSION = re.search(
    r"^version:\s*v?(\S+)",
    (Path(__file__).parents[1] / "metadata.yaml").read_text(encoding="utf-8"),
    re.M,
)[1]
