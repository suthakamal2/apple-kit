"""Check the documented example through the CLI without a Mac or a compiler."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from apple_kit import project, scenario

ROOT = Path(__file__).resolve().parents[1]
TICK = ROOT / "examples" / "tick"


def test_prepare_tick(tmp_path):
    command = tmp_path / "apple"
    command.write_text('#!/bin/sh\nexec "$PYTHON" -m apple_kit "$@"\n')
    command.chmod(0o700)
    env = {
        "HOME": str(tmp_path),
        "PATH": f"{tmp_path}{os.pathsep}{os.defpath}",
        "PYTHON": sys.executable,
        "PYTHONPATH": str(ROOT / "src"),
        "KIT_APPLE_REMOTE": "0",
    }

    def run(*args):
        return subprocess.run(args, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)

    prepare = ("sh", str(TICK / "prepare.sh"))
    result = run(*prepare)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "PASS" in result.stdout
    app = tmp_path / "apps" / "tick"
    cfg = project.load_project(app / "apple.toml").apps["tick"]
    _, spec = scenario.load(str(TICK / "scenario.json"))
    assert cfg.bundle == spec["app"] == "com.example.tick"
    assert cfg.scheme == "Tick"
    assert cfg.project == "Tick.xcodeproj"
    assert (app / cfg.dir / "project.yml").is_file()
    assert (app / cfg.dir / "Sources" / "TickApp.swift").is_file()
    assert run(*prepare).returncode == 1
    check = run("apple", "swift", "check", "apps/tick/Core", "--json")
    assert check.returncode == 0 and json.loads(check.stdout)["ok"]
