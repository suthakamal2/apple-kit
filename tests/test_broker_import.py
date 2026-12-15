"""Defect 1 regression tests: importing ``apple_kit.broker`` must not spawn launchctl.

``broker`` used to run ``subprocess.run(["launchctl", "managername"])`` at import time
(``DOMAIN = _domain()``). The domain probe is lazy now; these tests pin that.
"""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
import types
from pathlib import Path

from apple_kit import broker


def test_import_does_not_call_subprocess(monkeypatch):
    """Re-importing broker with subprocess.run recorded must make zero calls at import time."""
    calls = []

    def recorder(cmd, *args, **kwargs):
        calls.append(list(map(str, cmd)))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", recorder)
    reloaded = importlib.reload(broker)
    assert calls == []
    # The first current_domain() probes launchctl exactly once, then the cache holds.
    try:
        first = reloaded.current_domain()
        second = reloaded.current_domain()
        assert calls == [["launchctl", "managername"]]
        assert first == second == ""
    finally:
        reloaded._domain_cache = None  # keep the shared module hermetic for later tests


def test_import_in_fresh_interpreter_spawns_nothing(tmp_path):
    """A pristine ``python -I`` interpreter imports apple_kit.broker without invoking launchctl."""
    probe = tmp_path / "probe.py"
    probe.write_text("\n".join([
        "import json, subprocess, sys, types",
        "calls = []",
        "def recorder(cmd, *args, **kwargs):",
        "    calls.append(list(map(str, cmd)))",
        "    return types.SimpleNamespace(returncode=0, stdout='', stderr='')",
        "subprocess.run = recorder",
        "sys.path.insert(0, sys.argv[1])",
        "import apple_kit.broker",
        "json.dump(calls, sys.stdout)",
    ]))
    src = str(Path(broker.__file__).resolve().parents[1])
    r = subprocess.run([sys.executable, "-I", str(probe), src], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == []
