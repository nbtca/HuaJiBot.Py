import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "backup.py"
PLUGIN = Path("data/plugins/astrbot_plugin_huaji")
DB = Path("data/plugin_data/astrbot_plugin_huaji/huaji.db")
CONFIG = Path("data/config/astrbot_plugin_huaji_config.json")


@pytest.fixture
def source(tmp_path):
    for name in (
        "compose.yaml",
        "Dockerfile",
        "requirements.txt",
        "cloudflare_compat.py",
        "data/logs/traces.db",
        "data/logs/astrbot.log",
        PLUGIN / "metadata.yaml",
        PLUGIN / "assets/file.txt",
        PLUGIN / "__pycache__/main.pyc",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("sample")
    (tmp_path / PLUGIN / "main.py").write_text("VERSION = 1")
    (tmp_path / CONFIG).parent.mkdir()
    (tmp_path / CONFIG).write_text('{"extensions_json":"{}"}')
    (tmp_path / "data/cmd_config.json").write_text('{"key":"private"}')
    (tmp_path / DB).parent.mkdir(parents=True)
    with closing(sqlite3.connect(tmp_path / DB)) as db:
        db.execute("CREATE TABLE queue (id TEXT)")
    with closing(sqlite3.connect(tmp_path / "data/data_v4.db")) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE active (id TEXT)")
        db.execute("INSERT INTO active VALUES ('live')")
        db.commit()
        yield tmp_path


def run(source):
    return subprocess.run(
        [sys.executable, "-B", TOOL, source, source / "backups"],
        text=True,
        capture_output=True,
    )


def test_backup_restores_live_wal_and_keeps_previous_snapshot(source):
    first = run(source)
    assert first.returncode == 0, first.stderr
    assert "private" not in first.stdout
    (backup,) = (source / "backups").iterdir()
    assert backup.name in first.stdout
    assert (backup / PLUGIN / "assets/file.txt").read_text() == "sample"
    assert not (backup / PLUGIN / "__pycache__").exists()
    assert not (backup / "data/logs").exists()
    assert (backup / CONFIG).read_bytes() == (source / CONFIG).read_bytes()
    assert (backup / DB).is_file()
    with closing(sqlite3.connect(backup / "data/data_v4.db")) as restored:
        assert restored.execute("SELECT id FROM active").fetchone() == ("live",)
    (source / "compose.yaml").write_text("changed")
    assert run(source).returncode == 0
    assert len(list((source / "backups").iterdir())) == 2
    assert (backup / "compose.yaml").read_text() == "sample"


@pytest.mark.parametrize("path", [CONFIG, PLUGIN / "main.py", DB])
def test_invalid_input_leaves_no_published_backup(source, path):
    (source / path).write_text("broken private input!")
    result = run(source)
    assert result.returncode != 0
    assert "private" not in result.stdout + result.stderr
    assert not list((source / "backups").iterdir())
