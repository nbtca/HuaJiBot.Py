"""Snapshot a live HuaJiBot.Py deployment and verify a separate restore."""

import json
import os
import shutil
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

DATABASES = ("data/plugin_data/astrbot_plugin_huaji/huaji.db", "data/data_v4.db")
CONFIGS = ("data/cmd_config.json", "data/config/astrbot_plugin_huaji_config.json")
DEPLOYMENT = ("compose.yaml", "Dockerfile", "requirements.txt", "cloudflare_compat.py")
PLUGIN = Path("data/plugins/astrbot_plugin_huaji")


def plugin_files(directory):
    for path in directory.iterdir():
        if path.name in {"__pycache__", ".pytest_cache", ".ruff_cache", "logs"}:
            continue
        if path.is_symlink():
            raise ValueError("Unexpected plugin symlink")
        if path.is_dir():
            yield from plugin_files(path)
        elif path.suffix not in {".pyc", ".pyo", ".log", ".db", ".db-wal", ".db-shm"}:
            yield path


def read_only(path):
    return closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True))


def verify(source, restored, files):
    for name in DATABASES:
        with read_only(restored / name) as db:
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("SQLite integrity check failed")
            if not db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table'"
            ).fetchone():
                raise ValueError("Empty database")
    for name in files:
        if (source / name).read_bytes() != (restored / name).read_bytes():
            raise ValueError("Restored file differs from source")
    for name in CONFIGS:
        config = json.loads((restored / name).read_bytes())
        if not isinstance(config, dict):
            raise ValueError("Expected a configuration object")
        if not isinstance(json.loads(config.get("extensions_json") or "{}"), dict):
            raise ValueError("Invalid plugin configuration")
    if not (restored / PLUGIN / "metadata.yaml").stat().st_size:
        raise ValueError("Missing plugin metadata")
    compile((restored / PLUGIN / "main.py").read_bytes(), "main.py", "exec")


def backup(source, destination):
    if destination.is_relative_to(source / PLUGIN):
        raise ValueError("Backup directory inside plugin")
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = datetime.now(UTC).strftime("huaji-%Y%m%dT%H%M%S.%fZ")
    files = [*DEPLOYMENT, *CONFIGS]
    files.extend(path.relative_to(source) for path in plugin_files(source / PLUGIN))
    with TemporaryDirectory(dir=destination) as temp:
        snapshot = Path(temp) / name
        snapshot.mkdir(mode=0o700)
        for path in files:
            (snapshot / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / path, snapshot / path)
        for path in DATABASES:
            (snapshot / path).parent.mkdir(parents=True, exist_ok=True)
            with (
                read_only(source / path) as live,
                closing(sqlite3.connect(snapshot / path)) as saved,
            ):
                live.backup(saved)
        restored = shutil.copytree(snapshot, Path(temp) / "restore")
        verify(source, restored, files)
        snapshot.rename(destination / name)
    print(f"Verified {name} ({len(files)} files, {len(DATABASES)} databases)")


if __name__ == "__main__":
    os.umask(0o077)
    if len(sys.argv) != 3:
        sys.exit("Usage: python -B tools/backup.py SOURCE_ROOT DEST_ROOT")
    try:
        backup(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
    except (OSError, sqlite3.Error, ValueError, TypeError, SyntaxError) as error:
        sys.exit(f"Backup failed ({type(error).__name__})")
