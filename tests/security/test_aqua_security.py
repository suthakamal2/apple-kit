"""Security regressions for ``apple_kit.aqua`` one-shot cleanup.

A hung or failing ``launchctl bootout`` used to abort the ``finally`` block before the 0600
request file (which can carry environment values) was unlinked.
"""

from __future__ import annotations

import subprocess
import types

import pytest

from apple_kit import aqua


class _FakeUuid:
    hex = "a1b2c3d4e5f6ab"


def _fake_run(bootout_error):
    def run(cmd, *args, **kwargs):
        argv = [str(c) for c in cmd]
        if "bootout" in argv:
            raise bootout_error
        if "bootstrap" in argv:
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    return run


def _expire_deadline(monkeypatch):
    """Make the response wait exit on the first loop check instead of sleeping 30 s."""
    ticks = iter(range(0, 10_000, 1_000))
    monkeypatch.setattr(aqua.time, "monotonic", lambda: float(next(ticks)))
    monkeypatch.setattr(aqua.time, "sleep", lambda _s: None)


@pytest.mark.parametrize("error", [
    subprocess.TimeoutExpired(cmd="launchctl bootout", timeout=30),
    FileNotFoundError("launchctl"),
    OSError("boom"),
])
def test_oneshot_unlinks_request_file_when_bootout_fails(monkeypatch, tmp_path, error):
    """A bootout timeout/OSError must not strand the 0600 request file."""
    oneshot_dir = tmp_path / "one"
    monkeypatch.setattr(aqua, "ONESHOT_DIR", oneshot_dir)
    monkeypatch.setattr(aqua.uuid, "uuid4", lambda: _FakeUuid())
    monkeypatch.setattr(aqua.subprocess, "run", _fake_run(error))
    _expire_deadline(monkeypatch)

    resp = aqua._oneshot({"cmd": ["/bin/echo", "hi"], "cwd": "/tmp", "env": {"TOKEN": "s3cret"}}, 5)

    assert resp["rc"] == 124 and resp["timed_out"] is True
    assert list(oneshot_dir.glob("*.req.json")) == []
    assert list(oneshot_dir.glob("*.plist")) == []


def test_uninstall_broker_survives_a_bootout_timeout(monkeypatch, tmp_path):
    """uninstall still removes the plist when bootout times out."""
    plist = tmp_path / "broker.plist"
    plist.write_text("plist")
    monkeypatch.setattr(aqua, "BROKER_PLIST", plist)
    monkeypatch.setattr(aqua.subprocess, "run",
                        _fake_run(subprocess.TimeoutExpired(cmd="launchctl bootout", timeout=30)))

    aqua.uninstall_broker()

    assert not plist.exists()


def test_install_broker_reports_bootstrap_result_despite_bootout_timeout(monkeypatch, tmp_path):
    """install_broker continues past a bootout timeout to the bootstrap attempt."""
    monkeypatch.setattr(aqua, "BROKER_HOME", tmp_path / "home")
    monkeypatch.setattr(aqua, "BROKER_PLIST", tmp_path / "LaunchAgents" / "broker.plist")
    monkeypatch.setattr(aqua, "broker_status", lambda: None)
    monkeypatch.setattr(aqua.time, "sleep", lambda _s: None)
    seen = []

    def run(cmd, *args, **kwargs):
        argv = [str(c) for c in cmd]
        seen.append(argv)
        if "bootout" in argv:
            raise subprocess.TimeoutExpired(cmd=argv, timeout=30)
        return types.SimpleNamespace(returncode=1, stdout="", stderr="bootstrap failed")

    monkeypatch.setattr(aqua.subprocess, "run", run)

    out = aqua.install_broker()

    assert out["installed"] is False and out["bootstrap_rc"] == 1
    assert any("bootout" in a for a in seen) and any("bootstrap" in a for a in seen)
