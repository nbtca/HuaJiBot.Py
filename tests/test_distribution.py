import importlib.util
from pathlib import Path
from zipfile import ZipFile

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_archive_includes_license_and_only_declared_source(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "plugin_build", ROOT / "tools/build.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in module.FILES:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes((ROOT / name).read_bytes())
    (tmp_path / "private.local.json").write_text('{"secret":"must-not-ship"}')
    monkeypatch.setattr(module, "ROOT", tmp_path)
    archive = module.build()
    with ZipFile(archive) as package:
        assert package.testzip() is None
        assert len(package.namelist()) == len(set(module.FILES))
        assert set(package.namelist()) == set(module.FILES)
        assert {
            path.relative_to(ROOT).as_posix() for path in (ROOT / "huaji").glob("*.py")
        } <= set(package.namelist())
        assert "GNU AFFERO GENERAL PUBLIC LICENSE" in package.read("LICENSE").decode()
        assert b"nbtca/HuaJiBot.NET" in package.read("NOTICE")

    original = archive.read_bytes()
    (tmp_path / "main.py").unlink()
    with pytest.raises(FileNotFoundError):
        module.build()
    assert archive.read_bytes() == original
    assert list(archive.parent.iterdir()) == [archive]
