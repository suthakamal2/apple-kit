"""``apple exec`` without an Aqua session is BLOCKED (exit 2), never failed (exit 1).

Observed on a Mac over a non-GUI SSH login (launchd Background domain): every GUI-routing verb
exited 1 because ``launchctl bootstrap gui/<uid>`` returned 5/125. A missing GUI is a
precondition: the receipt must block. ``--via direct`` keeps working without a GUI.
"""

from __future__ import annotations

import json
import sys

import pytest

from apple_kit import aqua, cli, receipt


@pytest.fixture
def mac_without_gui(monkeypatch, tmp_path):
    """A macOS-shaped host whose uid has no Aqua session; never calls real launchctl."""
    monkeypatch.setattr(receipt, "EVIDENCE_ROOT", tmp_path / "evidence")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(aqua.shutil, "which", lambda name, **kwargs: "/usr/bin/" + name)
    monkeypatch.setattr(aqua, "gui_available", lambda: False)
    return tmp_path


def _payload(capsys) -> dict:
    return json.loads(capsys.readouterr().out)


def _forbid_run(*args, **kwargs):
    raise AssertionError("aqua.run must not be attempted without an Aqua session")


def test_exec_command_without_gui_blocks(mac_without_gui, monkeypatch, capsys):
    """`apple exec -- <cmd>` is a blocked receipt (exit 2) when there is no GUI session."""
    monkeypatch.setattr(aqua, "run", _forbid_run)
    rc = cli.main(["--json", "exec", "--", "echo", "hi"])
    assert rc == 2
    payload = _payload(capsys)
    assert payload["command"] == "exec" and payload["exit_code"] == 2
    run_stage = payload["stages"][-1]
    assert run_stage["name"] == "run" and run_stage["status"] == "blocked"
    assert f"no GUI (Aqua) session for uid {aqua.UID}" in run_stage["detail"]


def test_exec_install_broker_without_gui_blocks(mac_without_gui, monkeypatch, capsys):
    """--install-broker blocks without touching launchctl or install_broker()."""
    monkeypatch.setattr(aqua, "install_broker", _forbid_run)
    rc = cli.main(["--json", "exec", "--install-broker"])
    assert rc == 2
    payload = _payload(capsys)
    stage = next(s for s in payload["stages"] if s["name"] == "install-broker")
    assert stage["status"] == "blocked"
    assert f"no GUI (Aqua) session for uid {aqua.UID}" in stage["detail"]


def test_exec_selftest_without_gui_blocks(mac_without_gui, monkeypatch, capsys):
    """--selftest blocks at the first Aqua check instead of running failing probes."""
    monkeypatch.setattr(aqua, "run", _forbid_run)
    rc = cli.main(["--json", "exec", "--selftest"])
    assert rc == 2
    payload = _payload(capsys)
    assert [s["name"] for s in payload["stages"]] == ["aqua-oneshot"]
    assert payload["stages"][0]["status"] == "blocked"


def test_exec_direct_without_gui_still_runs(mac_without_gui, monkeypatch, capsys):
    """--via direct is the documented escape hatch: no GUI needed, exit 0 on success."""
    monkeypatch.setattr(aqua, "run", lambda *a, **kw: aqua.Result(
        rc=0, stdout="hi\n", stderr="", duration_s=0.01, domain="Background", timed_out=False, via="direct"))
    rc = cli.main(["--json", "exec", "--via", "direct", "--", "echo", "hi"])
    assert rc == 0
    payload = _payload(capsys)
    stage = payload["stages"][-1]
    assert stage["name"] == "run" and stage["status"] == "passed"
    assert stage["data"]["via"] == "direct"


def test_exec_bootstrap_failure_blocks_even_when_probe_passed(mac_without_gui, monkeypatch, capsys):
    """A launchctl bootstrap failure (rc 125) inside the one-shot path is blocked, not failed."""
    monkeypatch.setattr(aqua, "gui_available", lambda: True)
    monkeypatch.setattr(aqua, "run", lambda *a, **kw: aqua.Result(
        rc=125, stdout="", duration_s=0.0, domain="none", timed_out=False, via="oneshot",
        stderr="launchctl bootstrap gui/0 failed: Domain does not support specified action",
        blocked=True))
    rc = cli.main(["--json", "exec", "--", "echo", "hi"])
    assert rc == 2
    payload = _payload(capsys)
    stage = payload["stages"][-1]
    assert stage["status"] == "blocked"
    assert "no GUI (Aqua) session" in stage["detail"]
