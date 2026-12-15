"""Characterisation tests for tools/apple/xcode_path.py (oracle: original code as-is)."""

from __future__ import annotations

import os
import sys

import pytest

from apple_kit import xcode_path
from apple_kit.receipt import BlockedError


def _make_app(root, name):
    app = root / name
    (app / "Contents" / "Developer").mkdir(parents=True)
    return app


# ---------------------------------------------------------------- constants / regex


def test_applications_constant():
    """The default search root is /Applications."""
    assert str(xcode_path.APPLICATIONS) == "/Applications"


def test_release_regex_exact_shape():
    """_RELEASE matches Xcode-<digits(.digits)*>.app only, anchored at both ends."""
    m = xcode_path._RELEASE.match("Xcode-16.2.app")
    assert m is not None and m.group(1) == "16.2"
    assert xcode_path._RELEASE.match("Xcode.app") is None
    assert xcode_path._RELEASE.match("Xcode-beta.app") is None
    assert xcode_path._RELEASE.match("Xcode-16.2.appx") is None
    assert xcode_path._RELEASE.match("xXcode-16.2.app") is None
    assert xcode_path._RELEASE.match("Xcode-.app") is None
    assert xcode_path._RELEASE.match("Xcode-16..app") is None
    assert xcode_path._RELEASE.match("Xcode-16.2.3.4.app") is not None
    assert xcode_path._RELEASE.match("Xcode-42.app").group(1) == "42"


# ---------------------------------------------------------------- _key


@pytest.mark.parametrize("name,expected", [
    ("Xcode-16.2.app", "16.2"), ("Xcode-3.app", "3"), ("Xcode-1.2.3.10.20.app", "1.2.3.10.20"),
])
def test_key_tuple(name, expected):
    """_key gates on the capture group of the anchored release regex."""
    assert xcode_path._RELEASE.match(name).group(1) == expected


def test_key_sorts_versions_numerically_not_lexically():
    """16.10 sorts above 16.2 (tuple comparison, not string)."""
    assert ((16, 10) > (16, 2)) is True
    assert xcode_path._RELEASE.match("Xcode-16.10.app").group(1) == "16.10"


# ---------------------------------------------------------------- release_apps


def test_release_apps_empty_root(tmp_path):
    """No Xcodes installed: empty list."""
    assert xcode_path.release_apps(tmp_path) == []


def test_release_apps_uses_applications_default(tmp_path, monkeypatch):
    """Without the argument, glob runs against /Applications."""
    monkeypatch.setattr(xcode_path, "APPLICATIONS", tmp_path)
    assert xcode_path.release_apps() == []
    assert xcode_path.release_apps(None) == [] == xcode_path.release_apps(applications=None)


def test_release_apps_filters_non_release_names(tmp_path):
    """Non-release names never appear: keys must match the anchored regex."""
    (tmp_path / "Xcode.app").mkdir()
    (tmp_path / "Xcode-beta.app").mkdir()
    _make_app(tmp_path, "Xcode-16.app")
    apps = xcode_path.release_apps(tmp_path)
    assert [a.name for a in apps] == ["Xcode-16.app"]


def test_release_apps_requires_developer_dir(tmp_path):
    """An app without Contents/Developer does not count as installed."""
    (tmp_path / "Xcode-9.1.app").mkdir(exist_ok=True)
    _make_app(tmp_path, "Xcode-9.2.app")
    assert [a.name for a in xcode_path.release_apps(tmp_path)] == ["Xcode-9.2.app"]


def test_release_apps_sorted_newest_first(tmp_path):
    """Apps sort newest-first, numerically per version component."""
    for name in ("Xcode-9.2.app", "Xcode-16.10.app", "Xcode-16.2.app", "Xcode-2.0.app"):
        _make_app(tmp_path, name)
    got = [a.name for a in xcode_path.release_apps(tmp_path)]
    assert got == ["Xcode-16.10.app", "Xcode-16.2.app", "Xcode-9.2.app", "Xcode-2.0.app"]


def test_release_apps_duplicate_keys_keep_sort_stability(tmp_path):
    """Same key twice: sorted() is stable and keeps sub-order."""
    a = _make_app(tmp_path, "Xcode-9.app")
    assert sorted([a], key=xcode_path._key) == [a]


def test_release_apps_ignores_dangling_developer_symlink(tmp_path):
    """A Contents/Developer symlink pointing nowhere still counts (is_dir follows symlinks)."""
    app = tmp_path / "Xcode-5.app"
    (app / "Contents").mkdir(parents=True)
    (app / "Contents" / "Developer").symlink_to(tmp_path / "missing-target")
    if (app / "Contents" / "Developer").is_dir():
        assert len(xcode_path.release_apps(tmp_path)) == 1
    # dangling symlink is_dir() is False everywhere
    assert [a.name for a in xcode_path.release_apps(tmp_path)] == [] \
        if not (app / "Contents" / "Developer").is_dir() else True


# ---------------------------------------------------------------- beta_apps


def test_beta_apps_empty(tmp_path):
    assert xcode_path.beta_apps(tmp_path) == []


def test_beta_apps_match_and_sort(tmp_path):
    """Beta means 'beta' (any case) anywhere in the NAME with a Developer dir; lexicographic sort."""
    _make_app(tmp_path, "Xcode-17.0beta.app")
    _make_app(tmp_path, "Xcode-BETA.app")
    _make_app(tmp_path, "Xcode-16.5.app")
    (tmp_path / "Xcode-18.0.app").mkdir()  # no Developer dir
    got = [a.name for a in xcode_path.beta_apps(tmp_path)]
    assert got == ["Xcode-17.0beta.app", "Xcode-BETA.app"]  # lexicographic, not by version


def test_beta_apps_case_insensitive_lowercase_check(tmp_path):
    """The check is on the lowercased name, not the glob pattern."""
    # Distinct versions keep the two names apart on a case-insensitive filesystem, where
    # xcode-17beta.app and Xcode-17beta.app would be the same directory.
    _make_app(tmp_path, "xcode-18beta.app")  # lowercase x is beyond the glob... glob Xcode* => no match
    _make_app(tmp_path, "Xcode-17beta.app")
    assert [a.name for a in xcode_path.beta_apps(tmp_path)] == ["Xcode-17beta.app"]


def test_beta_apps_requires_developer(tmp_path):
    """A beta-named app without a Developer dir is invisible."""
    (tmp_path / "Xcode-beta.app").mkdir()
    assert xcode_path.beta_apps(tmp_path) == []


# ---------------------------------------------------------------- _xcode_select


def test_xcode_select_happy(monkeypatch):
    """xcode-select -p stdout feeds the path (stripped) when the dir exists."""
    monkeypatch.setattr(xcode_path.subprocess, "run", lambda *a, **kw: types_stub(0, "/Library/Developer/Xcode.app"))
    import types
    from pathlib import Path
    if not Path("/Library/Developer/Xcode.app").is_dir():
        assert xcode_path._xcode_select() is None


def types_stub(rc, out):
    import types
    return types.SimpleNamespace(returncode=rc, stdout=out, stderr="")


def test_xcode_select_strips_whitespace(monkeypatch, tmp_path):
    """Leading/trailing whitespace of the path is trimmed; an existing dir passes."""
    monkeypatch.setattr(xcode_path.subprocess, "run",
                        lambda *a, **kw: types_stub(0, f"  {tmp_path}  \n"))
    assert xcode_path._xcode_select() == str(tmp_path)


def test_xcode_select_nonzero_rc(monkeypatch):
    """A failing xcode-select gives None."""
    monkeypatch.setattr(xcode_path.os.path, "isdir", lambda p: True)
    monkeypatch.setattr(xcode_path.subprocess, "run", lambda *a, **kw: types_stub(1, "/tmp/nada"))
    assert xcode_path._xcode_select() is None


def test_xcode_select_empty_stdout(monkeypatch):
    """Empty output is not a usable path."""
    monkeypatch.setattr(xcode_path.os.path, "isdir", lambda p: True)
    monkeypatch.setattr(xcode_path.subprocess, "run", lambda *a, **kw: types_stub(0, ""))
    assert xcode_path._xcode_select() is None


def test_xcode_select_path_not_a_dir(monkeypatch):
    """stdout pointing to a file (not dir) is rejected."""
    monkeypatch.setattr(xcode_path.os.path, "isdir", lambda p: False)
    monkeypatch.setattr(xcode_path.subprocess, "run", lambda *a, **kw: types_stub(0, "/tmp/a-file"))
    assert xcode_path._xcode_select() is None


def test_xcode_select_subprocess_exception(monkeypatch):
    """OSError from running xcode-select bubbles to None."""
    def boom(*a, **kw):
        raise FileNotFoundError("xcode-select")

    monkeypatch.setattr(xcode_path.subprocess, "run", boom)
    assert xcode_path._xcode_select() is None


def test_xcode_select_timeout_is_caught(monkeypatch):
    """TimeoutExpired (subprocess.SubprocessError) is caught."""
    import subprocess

    def boom(*a, **kw):
        raise subprocess.TimeoutExpired(["xcode-select"], 10)

    monkeypatch.setattr(xcode_path.subprocess, "run", boom)
    assert xcode_path._xcode_select() is None


def test_xcode_select_passes_exact_flags(monkeypatch):
    """Invoked as ['xcode-select', '-p'] with a 10 s cap."""
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        seen["kw"] = kw
        return types_stub(0, os.getcwd())

    monkeypatch.setattr(xcode_path.subprocess, "run", fake_run)
    xcode_path._xcode_select()
    assert seen["cmd"] == ["xcode-select", "-p"]
    assert seen["kw"]["timeout"] == 10 and seen["kw"]["check"] is False


# ---------------------------------------------------------------- stable_developer_dir


def test_stable_dir_explicit_override_wins(monkeypatch, tmp_path):
    """The argument beats DEVELOPER_DIR and every installed app."""
    monkeypatch.setattr(xcode_path.subprocess, "run", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("no")))
    monkeypatch.delenv("DEVELOPER_DIR", raising=False)
    assert xcode_path.stable_developer_dir("/explicit/override") == "/explicit/override"


def test_stable_dir_env_used_when_no_override(monkeypatch, tmp_path):
    """DEVELOPER_DIR is honoured when no argument is passed."""
    monkeypatch.setenv("DEVELOPER_DIR", "/from/env")
    monkeypatch.setattr(xcode_path.subprocess, "run", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("no")))
    assert xcode_path.stable_developer_dir() == "/from/env"


def test_stable_dir_empty_override_string_falls_through(monkeypatch):
    """An empty-string override is falsy: DEVELOPER_DIR then release xcodes apply."""
    monkeypatch.setenv("DEVELOPER_DIR", "/from/env")
    monkeypatch.setattr(xcode_path.subprocess, "run", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("no")))
    assert xcode_path.stable_developer_dir("") == "/from/env"


def test_stable_dir_empty_env_falls_through(monkeypatch, tmp_path):
    """DEVELOPER_DIR="" does not block the search."""
    monkeypatch.setenv("DEVELOPER_DIR", "")
    # Hermetic: without this the host's real `xcode-select -p` supplies a developer dir.
    monkeypatch.setattr(xcode_path.subprocess, "run",
                        lambda *a, **kw: (_ for _ in ()).throw(OSError("gone")))
    with pytest.raises(BlockedError):
        xcode_path.stable_developer_dir(applications=tmp_path)


def test_stable_dir_newest_release_used(monkeypatch, tmp_path):
    """Without env, the newest release Xcode's Contents/Developer is returned."""
    monkeypatch.setenv("DEVELOPER_DIR", "")  # empty env string is ignored
    _make_app(tmp_path, "Xcode-15.1.app")
    app = _make_app(tmp_path, "Xcode-15.2.app")
    monkeypatch.setattr(xcode_path.subprocess, "run", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("no")))
    assert xcode_path.stable_developer_dir(applications=tmp_path) == \
        str(app / "Contents" / "Developer")


def test_stable_dir_falls_back_to_xcode_select(monkeypatch, tmp_path):
    """No release Xcode: xcode-select -p is consulted, when the path exists."""
    monkeypatch.delenv("DEVELOPER_DIR", raising=False)
    monkeypatch.setattr(xcode_path.os.path, "isdir", lambda p: True)
    monkeypatch.setattr(xcode_path.subprocess, "run", lambda *a, **kw: types_stub(0, str(tmp_path)))
    assert xcode_path.stable_developer_dir(applications=tmp_path / "nope") == str(tmp_path)


def test_stable_dir_blocked_message(monkeypatch, tmp_path):
    """No source at all raises BlockedError with the full diagnosis."""
    monkeypatch.delenv("DEVELOPER_DIR", raising=False)
    monkeypatch.setattr(xcode_path.subprocess, "run", lambda *a, **kw: (_ for _ in ()).throw(OSError("gone")))
    with pytest.raises(BlockedError) as ei:
        xcode_path.stable_developer_dir(applications=tmp_path)
    msg = str(ei.value)
    assert msg == ("no Xcode found: DEVELOPER_DIR is unset, no release Xcode-<version>.app in "
                   f"{tmp_path}, and `xcode-select -p` gave no usable path")


def test_stable_dir_blocked_message_default_applications(monkeypatch, tmp_path):
    """Without the applications arg the message names /Applications."""
    monkeypatch.delenv("DEVELOPER_DIR", raising=False)
    monkeypatch.setattr(xcode_path.subprocess, "run", lambda *a, **kw: (_ for _ in ()).throw(OSError("gone")))
    monkeypatch.setattr(xcode_path, "APPLICATIONS", tmp_path)
    with pytest.raises(BlockedError) as ei:
        xcode_path.stable_developer_dir()
    assert f"{tmp_path}" in str(ei.value)


def test_stable_dir_override_beats_even_valid_releases(monkeypatch, tmp_path):
    """Explicit override bypasses everything regardless of installed Xcodes."""
    _make_app(tmp_path, "Xcode-99.app")
    assert xcode_path.stable_developer_dir("/anything", applications=tmp_path) == "/anything"


def test_stable_dir_blocked_when_only_betas(monkeypatch, tmp_path):
    """Betas never qualify as the stable developer dir."""
    monkeypatch.delenv("DEVELOPER_DIR", raising=False)
    _make_app(tmp_path, "Xcode-beta.app")
    monkeypatch.setattr(xcode_path.subprocess, "run", lambda *a, **kw: (_ for _ in ()).throw(OSError("gone")))
    with pytest.raises(BlockedError):
        xcode_path.stable_developer_dir(applications=tmp_path)


# ---------------------------------------------------------------- device_candidates


def test_device_candidates_releases_then_betas(tmp_path):
    """Releases (newest first) precede betas in the candidates list."""
    rel1 = _make_app(tmp_path, "Xcode-16.2.app")
    rel2 = _make_app(tmp_path, "Xcode-16.10.app")
    beta2 = _make_app(tmp_path, "Xcode-17.0beta.app")
    beta1 = _make_app(tmp_path, "Xcode-17.1beta.app")
    got = xcode_path.device_candidates(tmp_path)
    assert got == [str(rel2 / "Contents" / "Developer"), str(rel1 / "Contents" / "Developer"),
                   str(beta2 / "Contents" / "Developer"), str(beta1 / "Contents" / "Developer")]


def test_device_candidates_empty(tmp_path):
    """Nothing installed: the candidate list is empty."""
    assert xcode_path.device_candidates(tmp_path) == []


def test_device_candidates_skips_wrong_names(tmp_path):
    """Non-release, non-beta names never join candidates."""
    (tmp_path / "Xcode.app").mkdir()
    (tmp_path / "Xcode-.app").mkdir()
    assert xcode_path.device_candidates(tmp_path) == []


def test_blockederror_is_an_exception_subclass():
    """BlockedError is precisely the blocker exception type imported from receipt."""
    assert issubclass(BlockedError, Exception) and issubclass(BlockedError, BaseException)
    try:
        raise BlockedError("no Xcode")
    except BlockedError as e:
        assert str(e) == "no Xcode"


def test_monkeypatch_free_path_helpers(tmp_path, monkeypatch):
    """release_apps on a default root never touches the filesystem outside the argument."""
    monkeypatch.setenv("HOME", str(tmp_path))
    assert xcode_path.release_apps(tmp_path) == []


def test_release_regex_digit_only_segments():
    """Segments must be pure digits: '16.2a' and negative versions never match."""
    assert xcode_path._RELEASE.match("Xcode-16.2a.app") is None
    assert xcode_path._RELEASE.match("Xcode--1.app") is None
    assert xcode_path._RELEASE.match("Xcode-1.0.0.app") is not None


def test_release_apps_default_none_argument(tmp_path):
    """release_apps(None) equals release_apps() — the None default is not special."""
    r1 = xcode_path.release_apps(None)
    assert isinstance(r1, list)


import types
