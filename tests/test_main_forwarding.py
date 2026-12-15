"""``python -m apple_kit``: forward to the Mac only when the argv and host say so."""

from __future__ import annotations

import os

import pytest

import apple_kit.__main__ as entry
from apple_kit import cli, remote


@pytest.fixture
def calls(monkeypatch):
    """Record where each argv went, with the platform pinned so the test host's OS cannot decide."""
    state = {"platform": "linux", "forwarded": [], "local": []}
    real_should_forward = remote.should_forward

    def should_forward(argv):
        return real_should_forward(argv, platform=state["platform"], env=os.environ)

    def forward(argv):
        state["forwarded"].append(list(argv))
        return 2

    def local_main(argv):
        state["local"].append(list(argv))
        return 0

    monkeypatch.delenv("KIT_APPLE_REMOTE", raising=False)
    monkeypatch.setattr(remote, "should_forward", should_forward)
    monkeypatch.setattr(remote, "forward", forward)
    monkeypatch.setattr(cli, "main", local_main)
    return state


def test_forwards_a_verb_on_a_non_darwin_host(calls):
    """A plain verb argv is handed to the forwarder, which owns the exit code."""
    assert entry.main(["sim", "boot"]) == 2
    assert calls["forwarded"] == [["sim", "boot"]]
    assert calls["local"] == []


def test_help_never_forwards(calls):
    """``--help`` is answered locally without touching the Mac."""
    assert entry.main(["--help"]) == 0
    assert calls["forwarded"] == []
    assert calls["local"] == [["--help"]]


def test_version_never_forwards(calls):
    """``--version`` is answered locally too."""
    assert entry.main(["--version"]) == 0
    assert calls["forwarded"] == []
    assert calls["local"] == [["--version"]]


def test_remote_env_switch_disables_forwarding(calls, monkeypatch):
    """``KIT_APPLE_REMOTE=0`` keeps even a verb argv on this host."""
    monkeypatch.setenv("KIT_APPLE_REMOTE", "0")
    assert entry.main(["sim", "boot"]) == 0
    assert calls["forwarded"] == []
    assert calls["local"] == [["sim", "boot"]]


def test_darwin_never_forwards(calls):
    """On the Mac there is nothing to forward to."""
    calls["platform"] = "darwin"
    assert entry.main(["sim", "boot"]) == 0
    assert calls["forwarded"] == []
    assert calls["local"] == [["sim", "boot"]]
