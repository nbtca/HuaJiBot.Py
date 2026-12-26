from zipfile import ZipFile

import pytest

from tools import build


def test_build_identifies_the_source_without_editing_the_checkout(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(build, "ROOT", tmp_path)
    monkeypatch.setattr(build, "FILES", ["huaji/__init__.py", "metadata.yaml"])
    (tmp_path / "metadata.yaml").write_text("version: v0.6.0")
    target = tmp_path / "huaji/__init__.py"
    target.parent.mkdir()
    target.write_text('REVISION = "local"\n')
    commit = "b" * 40
    monkeypatch.setenv("GITHUB_SHA", commit)
    with ZipFile(build.build()) as package:
        assert commit in package.read("huaji/__init__.py").decode()
    assert target.read_text() == 'REVISION = "local"\n'
    monkeypatch.setenv("GITHUB_SHA", "invalid")
    with pytest.raises(ValueError):
        build.build()
