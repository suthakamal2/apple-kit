"""First-run contracts exercised by agents, including concurrent and blocked runs."""

from __future__ import annotations

import json
import shlex
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from apple_kit import __main__, aqua, receipt, remote, sim, toolchain


@pytest.fixture(autouse=True)
def local(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KIT_APPLE_REMOTE", "0")
    monkeypatch.setattr(receipt, "EVIDENCE_ROOT", tmp_path / "logs")


def invoke(capsys, code, *argv):
    assert __main__.main(["--json", *argv]) == code
    payload = json.loads(capsys.readouterr().out)
    assert payload["exit_code"] == code
    return payload


def test_readme_is_not_disposable(capsys):
    app = Path("apps/demo")
    app.mkdir(parents=True)
    readme = app / "README.md"
    readme.write_text("existing work")
    invoke(capsys, 1, "init", "demo")
    assert readme.read_text() == "existing work"
    assert not (app / "Core").exists()
    invoke(capsys, 0, "init", "demo", "--force")
    assert "existing work" not in readme.read_text()


@pytest.mark.parametrize("name,platforms", [("7-day", "ios"), ("demo", "ios,iOS")])
def test_invalid_project_is_rejected_before_writing(capsys, name, platforms):
    invoke(capsys, 1, "init", name, "--platforms", platforms)
    assert not Path("apps").exists()


def test_same_second_runs_keep_independent_evidence(capsys, monkeypatch):
    now = receipt.datetime.now()
    monkeypatch.setattr(receipt, "datetime", SimpleNamespace(now=lambda: now))
    runs = [invoke(capsys, code, "init", "demo") for code in (0, 1)]
    assert runs[0]["evidence_dir"] != runs[1]["evidence_dir"]
    for run in runs:
        path = Path(run["evidence_dir"]) / "receipt.json"
        assert json.loads(path.read_text()) == run
        assert path.parent.stat().st_mode & 0o077 == 0


def test_child_json_is_not_a_cli_flag(monkeypatch, capsys):
    seen = []

    def capture(ns):
        seen.extend(ns.cmd)
        result = receipt.Receipt("exec")
        result.add("run", "passed")
        return result

    monkeypatch.setattr(aqua, "_cli", capture)
    assert __main__.main(["exec", "--", "child", "--json"]) == 0
    assert seen == ["child", "--json"]
    assert capsys.readouterr().out.startswith("OK")


@pytest.mark.parametrize("child_flags", [[], ["--json"]])
def test_pull_requests_its_own_receipt_before_separator(tmp_path, capsys, child_flags):
    def runner(argv, **kwargs):
        parts = shlex.split(argv[-1])
        assert "--json" in parts[:parts.index("--")]
        assert parts[parts.index("--"):] == ["--", "child", *child_flags]
        return SimpleNamespace(returncode=0, stdout='{"command":"exec","ok":true,"stages":[],"exit_code":0}')

    remote.forward(["--pull", str(tmp_path), "exec", "--", "child", *child_flags], env={}, runner=runner)
    assert capsys.readouterr().out.startswith("OK")


@pytest.mark.parametrize("args", [["build-run", "--app", "demo"], ["pair"], ["pair", "--list"]])
def test_no_xcode_always_gives_a_receipt(args, monkeypatch, capsys):
    def missing(*args, **kwargs):
        raise receipt.BlockedError("missing Xcode")

    monkeypatch.setattr(sim, "_developer_dir", missing)
    result = invoke(capsys, 2, "sim", *args)
    assert result["stages"][0]["detail"] == "missing Xcode"


def test_missing_role_does_not_mutate_fleet(monkeypatch):
    monkeypatch.setattr(sim, "_devices", lambda *_: [])
    monkeypatch.setattr(toolchain, "ensure_fleet", lambda: pytest.fail("implicit fleet setup"))
    with pytest.raises(receipt.BlockedError, match="kit-iphone"):
        sim.resolve("iphone")


def test_duplicate_names_never_authorise_deletion(monkeypatch):
    devices = [{"name": "kit-iphone", "udid": key} for key in ("A", "B")]
    monkeypatch.setattr(toolchain, "_hold", lambda *_: nullcontext())
    monkeypatch.setattr(toolchain, "_fleet_plan", lambda *_: {"iphone": None})
    monkeypatch.setattr(toolchain, "_devices", lambda *_: devices)
    monkeypatch.setattr(toolchain, "_pairs", lambda *_: {})
    monkeypatch.setattr(toolchain, "_keepers", lambda *_: {"kit-iphone": devices[0]})
    monkeypatch.setattr(toolchain, "_simctl", lambda *args: pytest.fail(str(args)))
    with pytest.raises(receipt.BlockedError, match="kit-iphone"):
        toolchain._ensure_fleet(None, [])


def test_force_refuses_linked_targets_before_writing(capsys, tmp_path):
    app = Path("apps/demo")
    app.mkdir(parents=True)
    original = tmp_path / "existing"
    original.write_text("original")
    (app / "README.md").symlink_to(original)
    invoke(capsys, 1, "init", "demo", "--force")
    assert original.read_text() == "original"
    assert not (app / "Core").exists()
