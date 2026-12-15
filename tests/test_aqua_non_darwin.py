"""Defect 2 regression tests: ``exec`` verbs stay receipt-shaped on hosts without launchctl.

On a non-darwin host (or wherever ``launchctl`` is absent) the exec verbs used to raise
``FileNotFoundError`` out of ``gui_available()``. Per the receipt contract they must return a
blocked receipt (exit code 2) instead, and ``gui_available()`` itself must return ``False``.
"""

from __future__ import annotations

import json
import sys
import types

import pytest

from apple_kit import aqua, cli, receipt


@pytest.fixture
def isolated_receipt(monkeypatch, tmp_path):
    """Keep receipt evidence inside tmp_path."""
    monkeypatch.setattr(receipt, "EVIDENCE_ROOT", tmp_path)
    return tmp_path


@pytest.fixture
def no_launchctl(monkeypatch):
    """Simulate a host where launchctl cannot be found or run."""
    monkeypatch.setattr(aqua.shutil, "which", lambda name, **kwargs: None if name == "launchctl" else "/usr/bin/" + name)
    monkeypatch.setattr(sys, "platform", "linux")


def test_gui_available_returns_false_not_raises(monkeypatch):
    """gui_available() maps a missing launchctl binary to False instead of raising."""
    def missing(cmd, *args, **kwargs):
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr(aqua.subprocess, "run", missing)
    assert aqua.gui_available() is False


def test_gui_available_still_true_when_launchctl_works(monkeypatch):
    """The happy path is unchanged: launchctl print rc=0 maps to True."""
    seen = []

    def fake_run(cmd, *args, **kwargs):
        seen.append(list(cmd))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(aqua.subprocess, "run", fake_run)
    assert aqua.gui_available() is True
    assert seen == [["launchctl", "print", aqua.GUI]]


def test_exec_status_exit_2_json_receipt_on_linux(monkeypatch, capsys, isolated_receipt, no_launchctl):
    """`apple --json exec --status` on a non-darwin host exits 2 with a blocked JSON receipt."""
    rc = cli.main(["--json", "exec", "--status"])
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "exec" and payload["exit_code"] == 2
    blocked = [s for s in payload["stages"] if s["status"] == "blocked"]
    assert blocked and "Aqua/launchctl is macOS-only" in blocked[0]["detail"]


def test_exec_status_blocked_when_launchctl_missing_even_on_darwin(monkeypatch, capsys, isolated_receipt, no_launchctl):
    monkeypatch.setattr(sys, "platform", "darwin")  # launchctl missing is enough on its own
    rc = cli.main(["--json", "exec", "--status"])
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["exit_code"] == 2
    blocked = [s for s in payload["stages"] if s["status"] == "blocked"]
    assert blocked and "Aqua/launchctl is macOS-only" in blocked[0]["detail"]


def test_exec_verb_blocked_not_traceback(monkeypatch, capsys, isolated_receipt, no_launchctl):
    """A plain exec command also gets a blocked receipt, never a FileNotFoundError traceback."""
    def missing(cmd, *args, **kwargs):
        raise FileNotFoundError("launchctl")

    monkeypatch.setattr(aqua.subprocess, "run", missing)
    rc = cli.main(["--json", "exec", "echo", "hi"])
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["exit_code"] == 2
    blocked = [s for s in payload["stages"] if s["status"] == "blocked"]
    assert blocked and "Aqua/launchctl is macOS-only" in blocked[0]["detail"]
