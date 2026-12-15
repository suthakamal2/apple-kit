"""Run commands in the logged-in GUI (Aqua) launchd domain from any session.

Claude bridge sessions and Codex lanes live in launchd's ``Background`` domain, where
``xcodebuild build`` hangs (it cannot spawn XCBBuildService). ``run()`` routes through:

1. direct ``subprocess`` when already in Aqua;
2. the persistent broker LaunchAgent (``dev.applekit.broker``, unix socket) when it is up;
3. a one-shot ``launchctl bootstrap gui/<uid>`` job otherwise (no sudo needed; ~1 s overhead).
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import time
import uuid
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from apple_kit import broker as _broker, governor
from apple_kit.receipt import BlockedError

UID = os.getuid()
GUI = f"gui/{UID}"
BROKER_LABEL = "dev.applekit.broker"
BROKER_HOME = Path("~/Library/Application Support/apple-kit").expanduser()
BROKER_PLIST = Path(f"~/Library/LaunchAgents/{BROKER_LABEL}.plist").expanduser()
ONESHOT_DIR = Path("~/Library/Caches/apple-kit/oneshot").expanduser()
EXTRA_PATH = [str(Path("~/.local/bin").expanduser()), "/opt/homebrew/bin", "/opt/anaconda3/bin", "/usr/local/bin",
              "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
PASS_ENV = ("HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR", "DEVELOPER_DIR")
WORKSPACE_TOOLS = frozenset({"xcodebuild", "xcodegen", "swift", "swiftc", "git", "agvtool"})
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
DEFAULT_LOG_TAIL = 40


@dataclass
class Result:
    rc: int
    stdout: str
    stderr: str
    duration_s: float
    domain: str
    timed_out: bool
    via: str = "direct"
    blocked: bool = False

    @property
    def ok(self) -> bool:
        return self.rc == 0

    def tail(self, n: int = 4000) -> str:
        return (self.stdout[-n:] + ("\n" + self.stderr[-n:] if self.stderr.strip() else "")).strip()


def current_domain() -> str:
    return _broker.current_domain()


def gui_available() -> bool:
    """True iff this uid has a GUI (Aqua) session that launchd can bootstrap jobs into."""
    try:
        r = subprocess.run(["launchctl", "print", GUI], capture_output=True, text=True, timeout=10)
    except FileNotFoundError:  # non-darwin hosts have no launchctl
        return False
    return r.returncode == 0


def no_gui_detail(uid: int = UID) -> str:
    """The blocked-stage wording for a session with no Aqua domain to bootstrap into."""
    return f"no GUI (Aqua) session for uid {uid}; log in at the console or use --via direct"


def _env(env: dict | None, developer_dir: str | None) -> dict:
    e = {k: os.environ[k] for k in PASS_ENV if k in os.environ}
    caller_path = os.environ.get("PATH", "").split(":")
    e["PATH"] = ":".join(dict.fromkeys([p for p in EXTRA_PATH + caller_path if p]))
    e.setdefault("LANG", "en_US.UTF-8")
    e.setdefault("LC_ALL", "en_US.UTF-8")
    if developer_dir:
        e["DEVELOPER_DIR"] = developer_dir
    e.update({k: str(v) for k, v in (env or {}).items()})
    return e


def _broker_call(req: dict, timeout: float) -> dict | None:
    if not _broker.SOCK_PATH.exists():
        return None
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(_broker.SOCK_PATH))
    except OSError:
        s.close()
        return None
    try:
        s.sendall((json.dumps(req) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(1 << 20)
            if not chunk:
                break
            buf += chunk
        return json.loads(buf) if buf else None
    finally:
        s.close()


def broker_status() -> dict | None:
    try:
        return _broker_call({"ping": True}, timeout=3)
    except (OSError, json.JSONDecodeError, TimeoutError):
        return None


def _oneshot(req: dict, timeout: float) -> dict:
    ONESHOT_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(ONESHOT_DIR, 0o700)
    tag = uuid.uuid4().hex[:12]
    label = f"dev.applekit.oneshot.{tag}"
    req_p, resp_p, plist_p = (ONESHOT_DIR / f"{tag}.{x}" for x in ("req.json", "resp.json", "plist"))
    old = os.umask(0o077)
    try:
        req_p.write_text(json.dumps(req))
        with open(plist_p, "wb") as f:
            plistlib.dump({
                "Label": label,
                "ProgramArguments": [sys.executable, str(Path(_broker.__file__).resolve()), "--oneshot",
                                     str(req_p), str(resp_p)],
                "RunAtLoad": True,
                "ProcessType": "Interactive",
                "StandardOutPath": str(ONESHOT_DIR / f"{tag}.launchd.log"),
                "StandardErrorPath": str(ONESHOT_DIR / f"{tag}.launchd.log"),
            }, f)
    finally:
        os.umask(old)
    try:
        b = subprocess.run(["launchctl", "bootstrap", GUI, str(plist_p)], capture_output=True, text=True, timeout=30)
        if b.returncode != 0:
            return {"rc": 125, "stdout": "", "stderr": f"launchctl bootstrap {GUI} failed: {b.stderr.strip()}"
                    " (no GUI session for this user?)", "duration_s": 0.0, "domain": "none", "timed_out": False,
                    "blocked": True}
        deadline = time.monotonic() + timeout + 30
        while time.monotonic() < deadline:
            if resp_p.exists():
                return json.loads(resp_p.read_text())
            time.sleep(0.2)
        return {"rc": 124, "stdout": "", "stderr": "one-shot job produced no response before deadline",
                "duration_s": timeout, "domain": "Aqua?", "timed_out": True}
    finally:
        try:
            subprocess.run(["launchctl", "bootout", f"{GUI}/{label}"], capture_output=True, timeout=30)
        except (subprocess.TimeoutExpired, OSError):
            pass  # cleanup below must run even when bootout hangs or launchctl is missing
        for p in (req_p, resp_p, plist_p, ONESHOT_DIR / f"{tag}.launchd.log"):
            p.unlink(missing_ok=True)


def _skip_nice_args(tokens: list[str], i: int, n: int) -> int:
    i += 1
    if i < n and (tokens[i] == "-n" or tokens[i].startswith("-n")):
        return i + 2 if tokens[i] == "-n" else i + 1
    elif i < n and tokens[i].lstrip("+-").isdigit():
        return i + 1
    return i


def _skip_taskpolicy_args(tokens: list[str], i: int, n: int) -> int:
    i += 1
    while i < n and tokens[i].startswith("-"):
        opt = tokens[i]
        i += 2 if opt in ("-c", "-p", "-t", "-d") else 1
    return i


def _skip_env_args(tokens: list[str], i: int, n: int) -> int:
    i += 1
    while i < n and (tokens[i].startswith("-") or ("=" in tokens[i] and not tokens[i].startswith("="))):
        opt = tokens[i]
        i += 2 if opt in ("-u", "-C") else 1
    return i


def _skip_xcrun_args(tokens: list[str], i: int, n: int) -> int:
    i += 1
    while i < n and tokens[i].startswith("-"):
        opt = tokens[i]
        i += 2 if opt in ("-sdk", "--sdk", "-toolchain", "--toolchain", "-r", "--run") else 1
    return i


def _unwrap_command_token(tokens: list[str]) -> str:
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        base = os.path.basename(tok)
        if base == "nice":
            i = _skip_nice_args(tokens, i, n)
        elif base == "taskpolicy":
            i = _skip_taskpolicy_args(tokens, i, n)
        elif base == "env":
            i = _skip_env_args(tokens, i, n)
        elif base == "xcrun":
            i = _skip_xcrun_args(tokens, i, n)
        elif tok in ("-b", "-n", "--") or tok.lstrip("+-").isdigit():
            i += 1
        else:
            return base
    return ""


def requires_explicit_cwd(cmd: list[str]) -> bool:
    if not cmd:
        return False
    str_cmd = [str(c) for c in cmd]
    if governor.is_build(str_cmd):
        return True
    tool = _unwrap_command_token(str_cmd)
    return tool in WORKSPACE_TOOLS


def run(cmd: list[str], *, cwd: str | os.PathLike | None = None, env: dict | None = None, timeout: float = 900,
        developer_dir: str | None = None, log_path: str | os.PathLike | None = None,
        prefer: str = "auto", allow_default_cwd: bool | None = None) -> Result:
    """Run ``cmd`` in the Aqua domain. ``prefer``: auto | direct | broker | oneshot (tests/diagnostics)."""
    if cwd is None:
        if allow_default_cwd is None:
            effective_allow_default = not requires_explicit_cwd([str(c) for c in cmd])
        else:
            effective_allow_default = bool(allow_default_cwd)
    else:
        effective_allow_default = False

    req = {"cmd": [str(c) for c in cmd], "cwd": str(cwd) if cwd else None, "env": _env(env, developer_dir),
           "timeout": timeout, "log_path": str(log_path) if log_path else None}
    if effective_allow_default:
        req["allow_default_cwd"] = True

    if prefer == "direct" or (prefer == "auto" and current_domain() == "Aqua"):
        resp, via = _broker.execute(req), "direct"
    else:
        resp, via = None, "broker"
        if prefer in ("auto", "broker"):
            try:
                resp = _broker_call(req, timeout=timeout + 30)
            except (OSError, json.JSONDecodeError, TimeoutError) as e:
                resp = None if prefer == "auto" else {"rc": 125, "stdout": "", "stderr": f"broker: {e}",
                                                      "duration_s": 0, "domain": "?", "timed_out": False}
        if resp is None:
            resp, via = _oneshot(req, timeout), "oneshot"
    return Result(rc=resp["rc"], stdout=resp["stdout"], stderr=resp["stderr"], duration_s=resp["duration_s"],
                  domain=resp["domain"], timed_out=resp["timed_out"], via=via,
                  blocked=bool(resp.get("blocked", False)))


def _bootout_broker() -> None:
    """Stop the broker LaunchAgent, tolerating a hung or absent launchctl."""
    try:
        subprocess.run(["launchctl", "bootout", f"{GUI}/{BROKER_LABEL}"], capture_output=True, timeout=30)
    except (subprocess.TimeoutExpired, OSError):
        pass


def install_broker() -> dict:
    """Copy broker.py out of the checkout and (re)load the LaunchAgent in gui/<uid>. Idempotent."""
    BROKER_HOME.mkdir(parents=True, exist_ok=True)
    dst = BROKER_HOME / "broker.py"
    shutil.copy2(Path(_broker.__file__).resolve(), dst)
    log = Path("~/Library/Logs/apple-kit/broker.log").expanduser()
    log.parent.mkdir(parents=True, exist_ok=True)
    plist = {
        "Label": BROKER_LABEL,
        "ProgramArguments": [sys.executable, str(dst)],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ProcessType": "Interactive",
        "LimitLoadToSessionType": "Aqua",
        "EnvironmentVariables": {"PATH": ":".join(EXTRA_PATH), "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"},
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    }
    BROKER_PLIST.parent.mkdir(parents=True, exist_ok=True)
    with open(BROKER_PLIST, "wb") as f:
        plistlib.dump(plist, f)
    _bootout_broker()
    time.sleep(0.5)
    b = subprocess.run(["launchctl", "bootstrap", GUI, str(BROKER_PLIST)], capture_output=True, text=True, timeout=30)
    for _ in range(50):
        st = broker_status()
        if st:
            return {"installed": True, **st}
        time.sleep(0.2)
    return {"installed": False, "bootstrap_rc": b.returncode, "stderr": b.stderr.strip()}


def uninstall_broker() -> None:
    _bootout_broker()
    BROKER_PLIST.unlink(missing_ok=True)


def _tail_count(text: str) -> int:
    n = int(text)
    if n < 0:
        raise argparse.ArgumentTypeError("--tail must be >= 0")
    return n


def _parse_env(items: list[str] | None) -> dict[str, str]:
    env: dict[str, str] = {}
    for item in items or []:
        key, sep, value = item.partition("=")
        if not sep or not ENV_KEY_RE.match(key):
            raise ValueError(f"bad --env item {key!r} (want KEY=VALUE, KEY matching [A-Za-z_][A-Za-z0-9_]*)")
        env[key] = value
    return env


def _run_extras(env: dict[str, str], log: Path | None) -> dict:
    """Keyword arguments for run() only when the caller asked for them, so plain exec calls are unchanged."""
    extras: dict = {}
    if env:
        extras["env"] = env
    if log:
        extras["log_path"] = log
    return extras


def _last_lines(text: str, n: int) -> str:
    return "\n".join(text.splitlines()[-n:]) if n > 0 else ""


def _set_output_context(r, res: Result, tail: int | None, log: Path | None) -> None:
    if tail is None and log is None:
        r.context["stdout"] = res.stdout[-20000:]
        r.context["stderr"] = res.stderr[-20000:]
        return
    n = DEFAULT_LOG_TAIL if tail is None else tail
    out = _last_lines(res.stdout, n)
    if res.stderr.strip():
        out += ("\n" if out else "") + "--- stderr ---\n" + _last_lines(res.stderr, n)
    r.context["stdout"] = out


def register(sub) -> None:
    p = sub.add_parser("exec", help="run a command in the GUI (Aqua) domain")
    p.add_argument("--timeout", type=float, default=900)
    p.add_argument("--developer-dir")
    p.add_argument("--via", choices=["auto", "direct", "broker", "oneshot"], default="auto")
    p.add_argument("--cwd", help="working directory for the command (defaults to caller cwd when running a command)")
    p.add_argument("--env", action="append", metavar="KEY=VALUE", help="environment variable for the command (repeatable)")
    p.add_argument("--log", metavar="PATH", help="write the command's full output to PATH (relative: inside the receipt's "
                   "evidence directory); prints only a short tail")
    p.add_argument("--tail", type=_tail_count, metavar="N", help="print only the last N lines of stdout (and stderr)")
    p.add_argument("--install-broker", action="store_true", help="install/reload the broker LaunchAgent")
    p.add_argument("--status", action="store_true", help="report domain + broker status")
    p.add_argument("--selftest", action="store_true", help="live checks: Aqua via oneshot+broker, timeout kill")
    p.add_argument("cmd", nargs="*")
    p.set_defaults(handler=_cli)


def _cli(args):
    from apple_kit.receipt import Receipt

    r = Receipt(command="exec")
    if sys.platform != "darwin" or shutil.which("launchctl") is None:
        with r.stage("domain"):
            raise BlockedError("Aqua/launchctl is macOS-only: exec needs a macOS host with launchctl")
        return r
    r.context.update(caller_domain=current_domain(), gui_session=gui_available())
    if args.install_broker:
        with r.stage("install-broker") as st:
            if not gui_available():
                # Background-domain SSH logins cannot bootstrap gui/<uid>; that is a precondition,
                # not a failure, so the receipt must block (exit 2).
                raise BlockedError(no_gui_detail())
            st.data = install_broker()
            if not st.data.get("installed"):
                raise BlockedError(no_gui_detail() + f" (launchctl bootstrap rc {st.data.get('bootstrap_rc')}: "
                                   f"{st.data.get('stderr') or 'no response from the broker'})")
    if args.selftest:
        _selftest(r)
    if args.status or (not args.cmd and not args.selftest):
        with r.stage("status") as st:
            st.data = {"broker": broker_status()}
            st.detail = "broker up" if st.data["broker"] else "broker down (one-shot fallback active)"
    if args.cmd:
        _exec_stage(r, args, args.cmd[1:] if args.cmd[0] == "--" else args.cmd)
    return r


def _exec_stage(r, args, cmd: list[str]) -> None:
    with r.stage("run", " ".join(cmd)[:120]) as st, ExitStack() as stack:
        env = _parse_env(args.env)  # a bad item fails the stage before anything runs
        log = Path(args.log).expanduser() if args.log else None
        if log is not None and not log.is_absolute():
            log = r.evidence_dir() / log  # under ~/Library/Logs/apple-kit, so --pull can fetch it
        if env:
            st.data["env_keys"] = sorted(env)  # keys only, never values
        if log:
            st.data["log"] = str(log)
            r.artefacts.append(str(log))
        if args.via != "direct" and not gui_available():
            # No Aqua domain to reach: blocked, never a failed run (and --via direct still works).
            raise BlockedError(no_gui_detail())
        if governor.is_build(cmd):  # builds share the host's admission, build slot and QoS clamp
            st.data["governor"] = stack.enter_context(governor.heavy("exec build"))
            cmd = governor.wrap(governor.xcodebuild(cmd))
        res = run(cmd, cwd=args.cwd or Path.cwd(), timeout=args.timeout, developer_dir=args.developer_dir,
                  prefer=args.via, **_run_extras(env, log))
        st.data.update(rc=res.rc, via=res.via, domain=res.domain, timed_out=res.timed_out)
        _set_output_context(r, res, args.tail, log)
        if res.blocked:
            raise BlockedError(no_gui_detail() + f"; {res.stderr.strip() or f'rc={res.rc}'}")
        if res.rc != 0:
            raise RuntimeError(f"rc={res.rc} via={res.via} domain={res.domain}"
                               + (" (timed out)" if res.timed_out else ""))
        st.detail = f"rc=0 via={res.via} domain={res.domain} {res.duration_s:.2f}s"


def _selftest(r) -> None:
    if not gui_available():
        # Nothing below can work without an Aqua domain; block instead of reporting failures.
        with r.stage("aqua-oneshot") as st:
            raise BlockedError(no_gui_detail())
        return
    for via in ("oneshot", "auto"):
        with r.stage(f"aqua-{via}") as st:
            res = run(["launchctl", "managername"], prefer=via, timeout=30)
            st.detail = f"rc={res.rc} via={res.via} out={res.stdout.strip()!r} {res.duration_s:.2f}s"
            if res.rc != 0 or res.stdout.strip() != "Aqua":
                raise RuntimeError(st.detail)
    with r.stage("timeout-kill") as st:
        res = run(["sh", "-c", "sleep 30"], timeout=1, prefer="oneshot")
        st.detail = f"rc={res.rc} timed_out={res.timed_out}"
        if not (res.timed_out and res.rc == 124):
            raise RuntimeError(st.detail)
