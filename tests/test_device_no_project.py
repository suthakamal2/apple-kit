"""``apple device`` verbs outside a project are blocked receipts (exit 2), not tracebacks.

``device.repo_root()`` used to raise ``BlockedError`` before the first receipt stage in
``device deploy``, so `apple device deploy --app hello-wrist` in a directory with no
``apple.toml`` printed a traceback and exited 1. Project resolution now happens inside the
stage, so the CLI prints one parseable JSON receipt and exits 2.
"""

from __future__ import annotations

import json

import pytest

from apple_kit import cli, project, receipt

VERBS = [
    ["device", "deploy", "--app", "hello-wrist", "--device", "iphone"],
    ["device", "launch", "--app", "hello-wrist", "--device", "iphone"],
    ["device", "logs", "--app", "hello-wrist", "--device", "iphone"],
]


@pytest.fixture
def no_project(monkeypatch, tmp_path):
    """Run from an empty directory with no apple.toml anywhere above it that pytest owns."""
    monkeypatch.setattr(receipt, "EVIDENCE_ROOT", tmp_path / "evidence")
    monkeypatch.delenv(project.PROJECT_ENV, raising=False)
    work = tmp_path / "empty"
    work.mkdir()
    monkeypatch.chdir(work)
    return work


@pytest.mark.parametrize("argv", VERBS, ids=lambda a: a[1])
def test_device_verb_without_project_is_blocked(no_project, capsys, argv):
    rc = cli.main([*argv, "--json"])
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["exit_code"] == 2 and payload["ok"] is False
    assert payload["stages"] and payload["stages"][0]["name"] == "resolve"
    assert payload["stages"][0]["status"] == "blocked"
    assert "no apple.toml found" in payload["stages"][0]["detail"]
