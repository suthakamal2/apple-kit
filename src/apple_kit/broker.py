#!/usr/bin/env python3
"""Persistent GUI-domain command broker (LaunchAgent ``dev.applekit.broker``).

Runs in ``gui/<uid>`` (Aqua) and executes commands on behalf of Background-domain callers (Claude
bridge sessions, Codex lanes, SSH from remote-host) over a 0600 unix socket inside a 0700 directory.
Self-contained and stdlib-only: ``aqua.install_broker()`` copies this file out of the checkout so
worktree reaping cannot break it.

Protocol: client sends one JSON line ``{"cmd": [...], "cwd": str|null, "env": {..}, "timeout": s,
"log_path": str|null}``; broker replies with one JSON line ``{"rc", "stdout", "stderr", "duration_s",
"domain", "timed_out"}`` and closes. ``{"ping": true}`` returns ``{"pong": true, "domain": ...}``.
"""

from __future__ import annotations

import json
import os
import signal
import socketserver
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SOCK_DIR = Path("~/Library/Caches/apple-kit").expanduser()
SOCK_PATH = SOCK_DIR / "broker.sock"
MAX_OUT = 8 * 1024 * 1024
VERSION = 1


def _domain() -> str:
    try:
        return subprocess.run(["launchctl", "managername"], capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:  # noqa: BLE001
        return "unknown"


_domain_cache: str | None = None


def current_domain() -> str:
    """The launchd domain of this session, probed once and cached.

    ``_domain()`` shells out to ``launchctl``, so the probe is deferred until the first
    caller needs a domain: importing this module spawns no processes.
    """
    global _domain_cache
    if _domain_cache is None:
        _domain_cache = _domain()
    return _domain_cache


def validate_request(req: dict) -> dict | None:
    # ``allow_default_cwd`` accepts the broker's own working directory; it never
    # excuses a *supplied* cwd from validation.
    if req.get("allow_default_cwd") is True and req.get("cwd") is None:
        return None
    cwd = req.get("cwd")
    if not (isinstance(cwd, str) and cwd and os.path.isabs(cwd) and os.path.isdir(cwd)):
        err = f"broker requires an existing absolute cwd (got {cwd!r}) to prevent stale checkout execution"
        return {
            "ok": False,
            "exit_code": 64,
            "rc": 64,
            "error": err,
            "stdout": "",
            "stderr": err,
            "duration_s": 0.0,
            "domain": current_domain(),
            "timed_out": False,
        }
    return None


def execute(req: dict) -> dict:
    err_resp = validate_request(req)
    if err_resp is not None:
        return err_resp
    cmd = req["cmd"]
    env = os.environ.copy()
    env.update({k: str(v) for k, v in (req.get("env") or {}).items()})
    timeout = float(req.get("timeout") or 900)
    t0 = time.monotonic()
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            p = subprocess.Popen(cmd, cwd=req.get("cwd") or None, env=env, stdout=out, stderr=err,
                                 stdin=subprocess.DEVNULL, start_new_session=True)
        except OSError as e:
            return {"ok": False, "exit_code": 127, "rc": 127, "stdout": "", "stderr": f"spawn failed: {e}", "duration_s": 0.0,
                    "domain": current_domain(), "timed_out": False}
        timed_out = False
        try:
            rc = p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(p.pid, sig)
                except ProcessLookupError:
                    break
                try:
                    p.wait(timeout=5)
                    break
                except subprocess.TimeoutExpired:
                    continue
            rc = 124
        out.seek(0)
        err.seek(0)
        so = out.read().decode(errors="replace")
        se = err.read().decode(errors="replace")
    if req.get("log_path"):
        try:
            Path(req["log_path"]).parent.mkdir(parents=True, exist_ok=True)
            Path(req["log_path"]).write_text(f"$ {' '.join(map(str, cmd))}\n{so}\n--- stderr ---\n{se}")
        except OSError:
            pass
    return {"ok": rc == 0, "exit_code": rc, "rc": rc, "stdout": so[-MAX_OUT:], "stderr": se[-MAX_OUT:],
            "duration_s": round(time.monotonic() - t0, 3), "domain": current_domain(), "timed_out": timed_out}


_handle_request = execute


class Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        try:
            req = json.loads(self.rfile.readline(4 * 1024 * 1024) or b"{}")
            if req.get("ping"):
                resp = {"pong": True, "domain": current_domain(), "pid": os.getpid(), "version": VERSION}
            else:
                resp = _handle_request(req)
        except Exception as e:  # noqa: BLE001
            resp = {"ok": False, "exit_code": 125, "rc": 125, "stdout": "", "stderr": f"broker error: {type(e).__name__}: {e}",
                    "duration_s": 0.0, "domain": current_domain(), "timed_out": False}
        self.wfile.write((json.dumps(resp) + "\n").encode())


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def oneshot(req_path: str, resp_path: str) -> int:
    """Fallback mode: one launchd job per command. Response is written atomically."""
    resp = execute(json.loads(Path(req_path).read_text()))
    tmp = Path(resp_path + ".tmp")
    tmp.write_text(json.dumps(resp))
    tmp.rename(resp_path)
    return 0


def main() -> int:
    if len(sys.argv) == 4 and sys.argv[1] == "--oneshot":
        return oneshot(sys.argv[2], sys.argv[3])
    SOCK_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(SOCK_DIR, 0o700)
    if SOCK_PATH.exists():
        SOCK_PATH.unlink()
    old = os.umask(0o177)
    try:
        srv = Server(str(SOCK_PATH), Handler)
    finally:
        os.umask(old)
    os.chmod(SOCK_PATH, 0o600)
    print(f"kit apple-broker v{VERSION} domain={current_domain()} sock={SOCK_PATH}", flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
