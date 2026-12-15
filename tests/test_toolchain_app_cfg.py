"""Defect 3 regression tests: a missing/invalid ``apple.toml`` must block, not traceback.

``toolchain._app_cfg`` used to call ``project.load_project()`` outside its ``try``, so the
``ProjectError`` escaped instead of becoming ``BlockedError`` (which the receipt contract
turns into a blocked stage).
"""

from __future__ import annotations

import json

import pytest

from apple_kit import cli, project, receipt
from apple_kit import toolchain as tc
from apple_kit.receipt import BlockedError


@pytest.fixture
def no_project(tmp_path, monkeypatch):
    """A cwd with no apple.toml and no APPLE_KIT_PROJECT override."""
    monkeypatch.delenv(project.PROJECT_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_app_cfg_without_project_raises_blocked_error(no_project):
    with pytest.raises(BlockedError):
        tc._app_cfg("x")


def test_app_cfg_with_invalid_project_raises_blocked_error(no_project, tmp_path):
    (tmp_path / project.PROJECT_FILE).write_text("not = a = valid = toml = table\n")
    with pytest.raises(BlockedError):
        tc._app_cfg("x")


def test_typecheck_app_missing_project_is_blocked_receipt(no_project, monkeypatch, capsys):
    """Through the real CLI entry, the typecheck verb exits 2 with a blocked resolve stage."""
    monkeypatch.setattr(receipt, "EVIDENCE_ROOT", no_project)
    rc = cli.main(["--json", "toolchain", "typecheck", "--app", "x"])
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "toolchain typecheck" and payload["exit_code"] == 2
    st = payload["stages"][0]
    assert st["name"] == "resolve" and st["status"] == "blocked"
    assert "apple.toml" in st["detail"] or "ProjectError" not in st["status"]


def test_typecheck_app_invalid_project_is_blocked_receipt(no_project, tmp_path, monkeypatch, capsys):
    (tmp_path / project.PROJECT_FILE).write_text("no toml table here\n")
    monkeypatch.setattr(receipt, "EVIDENCE_ROOT", tmp_path)
    rc = cli.main(["--json", "toolchain", "typecheck", "--app", "x"])
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    st = payload["stages"][0]
    assert st["name"] == "resolve" and st["status"] == "blocked"
