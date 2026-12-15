"""Security regressions for ``apple_kit.broker`` request validation."""

from __future__ import annotations

import pytest

from apple_kit import broker


@pytest.fixture(autouse=True)
def no_domain_probe(monkeypatch):
    """Never shell out to launchctl from these tests."""
    monkeypatch.setattr(broker, "current_domain", lambda: "test-domain")


@pytest.mark.parametrize("cwd", ["rel/dir", ".", "../x", "/nonexistent/dead/dir", ""])
def test_allow_default_cwd_does_not_excuse_a_supplied_cwd(cwd):
    """A supplied cwd is validated even when allow_default_cwd is set."""
    err = broker.validate_request({"allow_default_cwd": True, "cwd": cwd})
    assert err is not None
    assert err["rc"] == 64 and err["exit_code"] == 64
    assert "existing absolute cwd" in err["error"]


def test_allow_default_cwd_alone_is_accepted():
    """No cwd at all is what allow_default_cwd is for."""
    assert broker.validate_request({"allow_default_cwd": True}) is None


def test_allow_default_cwd_with_explicit_none_cwd_is_accepted():
    """An explicit null cwd is the same as none."""
    assert broker.validate_request({"allow_default_cwd": True, "cwd": None}) is None


def test_allow_default_cwd_still_accepts_a_valid_absolute_cwd(tmp_path):
    """A real absolute directory is accepted with the flag present."""
    assert broker.validate_request({"allow_default_cwd": True, "cwd": str(tmp_path)}) is None


def test_supplied_cwd_without_the_flag_is_still_validated():
    """Without the flag the pre-existing refusal is unchanged."""
    err = broker.validate_request({"cwd": "rel/dir"})
    assert err is not None and err["rc"] == 64
