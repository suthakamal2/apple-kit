"""Forward ``python -m apple_kit`` from a non-Darwin host (remote host, cloud containers) to the Mac.

By default, verbs invoked on Linux (including portable commands) run on
the Mac. Arguments are quoted with ``shlex`` so they reach the Mac byte-for-byte. Stdlib only.

Transport: ssh, wherever an ``ssh`` binary exists. A missing binary is one clean error line (exit 2).

Forwarder-only flags (stripped before forwarding): ``--mac-host H``, ``--mac-repo P``, ``--pull DIR``,
``--mac-info``. Environment: ``KIT_APPLE_REMOTE=0`` disables forwarding, ``KIT_APPLE_SSH_HOST``,
``KIT_APPLE_REPO`` and ``KIT_APPLE_PYTHON`` override the defaults.
"""

from __future__ import annotations

import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping

DEFAULT_HOST = "mac"
DEFAULT_REPO = "~/example/repo-main"
DEFAULT_PYTHON = "/opt/homebrew/bin/python3"
MAX_UPLOAD_BYTES = 5 * 1024 * 1024

_HOST_RE = re.compile(r"^[A-Za-z0-9_.@:-]+$")
_PULL_RE = re.compile(r"^/Users/[^/]+/Library/(Logs|Caches)/apple-kit/")
_SAFE_REMOTE_RE = re.compile(r"^[A-Za-z0-9_./@+=,:~-]+$")
_VALUE_FLAGS = (
    "--sdk",
    "--target",
    "--swift-version",
    "--developer-dir",
    "--cwd",
    "--app",
    "--scheme",
    "--platform",
    "--build-config",
    "--overlay",
    "--timeout",
)
_LIST_FLAGS = ("--files", "--extra-args")

_SSH_OPTS = [
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=10",
    "-o", "ServerAliveInterval=30",
    "-o", "ServerAliveCountMax=4",
]
_SCP_OPTS = ["-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]


class RemoteError(Exception):
    """A forwarder-side refusal; the message is printed as one stderr line and the exit code is 2."""


def _wants_help(argv: list[str]) -> bool:
    """``-h``/``--help`` before any ``--``: argparse answers it without touching the Mac, so answer locally."""
    head = argv[:argv.index("--")] if "--" in argv else argv
    return any(a in ("-h", "--help") for a in head)


def should_forward(argv: list[str], *, platform: str = sys.platform, env: Mapping[str, str] = os.environ) -> bool:
    head = argv[:argv.index("--")] if "--" in argv else argv
    if any(a in ("--mac-info", "--mac-host") or a.startswith("--mac-host=") for a in head):
        return True
    # --help and --version are answered from this host, so they never need the Mac.
    if _wants_help(argv) or any(a == "--version" for a in head):
        return False
    return platform != "darwin" and env.get("KIT_APPLE_REMOTE", "1") != "0"


def _warn_local_paths(forwarded: list[str], home: str) -> None:
    """Flag arguments the calling shell expanded to a path on this host (``~/x`` → ``/home/u/x``)."""
    if not home or home == "/" or home.startswith("/Users/"):
        return
    for tok in forwarded:
        value = tok.split("=", 1)[1] if tok.startswith("--") and "=" in tok else tok
        if value == home or value.startswith(home + "/"):
            print(f"apple: warning: {value} is a path on this host, not the Mac; quote '~/...' to mean "
                  "the Mac's home, or use a relative --log name", file=sys.stderr)


def _take_value(argv: list[str], i: int, flag: str) -> tuple[str, int]:
    """Value of ``flag`` at ``argv[i]``: ``--flag=value`` or the next token. Returns (value, next index)."""
    tok = argv[i]
    if tok.startswith(flag + "="):
        return tok[len(flag) + 1:], i + 1
    if i + 1 >= len(argv):
        raise RemoteError(f"apple: {flag} needs a value")
    return argv[i + 1], i + 2


def _split_flags(argv: list[str], env: Mapping[str, str]) -> tuple[dict[str, Any], list[str]]:
    """Separate forwarder-only flags from the argv that is forwarded verbatim (order preserved)."""
    opts: dict[str, Any] = {"host": None, "repo": None, "pull": None, "info": False}
    keys = {"--mac-host": "host", "--mac-repo": "repo", "--pull": "pull"}
    forwarded: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            forwarded.extend(argv[i:])
            break
        flag = tok.split("=", 1)[0]
        if tok == "--mac-info":
            opts["info"] = True
            i += 1
        elif flag in keys:
            opts[keys[flag]], i = _take_value(argv, i, flag)
        else:
            forwarded.append(tok)
            i += 1
    opts["host"] = opts["host"] or env.get("KIT_APPLE_SSH_HOST") or DEFAULT_HOST
    opts["repo"] = opts["repo"] or env.get("KIT_APPLE_REPO") or DEFAULT_REPO
    opts["python"] = env.get("KIT_APPLE_PYTHON") or DEFAULT_PYTHON
    if not _HOST_RE.match(opts["host"]) or opts["host"].startswith("-"):
        raise RemoteError(f"apple: invalid --mac-host {opts['host']!r}")
    return opts, forwarded


def _repo_expr(repo: str, *, tilde: str) -> str:
    """Shell expression for the repo path; a leading ``~/`` is left for the remote shell to expand."""
    if repo.startswith("~/"):
        return f"{tilde}{shlex.quote(repo[2:])}"
    return shlex.quote(repo)


def _remote_cmd(opts: dict[str, Any], forwarded: list[str]) -> str:
    repo = _repo_expr(opts["repo"], tilde="~/")
    return f"cd {repo} && exec {shlex.quote(opts['python'])} -m apple_kit {shlex.join(forwarded)}"


def _info_cmd(opts: dict[str, Any]) -> str:
    repo = _repo_expr(opts["repo"], tilde="~/")
    return (
        f"cd {repo} && printf '%s ' \"$(git rev-parse --short HEAD)\" "
        "\"$(git status --porcelain | wc -l | tr -d ' ')\" && "
        f"{shlex.quote(opts['python'])} -c 'import sys;print(sys.version.split()[0])'"
    )


def _ssh_argv(host: str, remote_cmd: str) -> list[str]:
    return ["ssh", *_SSH_OPTS, host, remote_cmd]


def _unreachable(host: str) -> int:
    print(
        f"apple: ssh to {host} failed (rc=255): Mac unreachable; check the ssh destination "
        "(--mac-host or KIT_APPLE_SSH_HOST)",
        file=sys.stderr,
    )
    return 2


def _typecheck_files(forwarded: list[str]) -> list[str] | None:
    """File arguments of ``toolchain typecheck``, or None when ``forwarded`` is not a typecheck call."""
    toks = [t for t in forwarded if t != "--json"]
    if toks[:2] != ["toolchain", "typecheck"]:
        return None
    files: list[str] = []
    i = 2
    while i < len(toks):
        tok = toks[i]
        if tok in _VALUE_FLAGS:
            i += 2
        elif tok.startswith("--files="):
            files.append(tok.split("=", 1)[1])
            i += 1
        elif tok in _LIST_FLAGS:
            i += 1
            while i < len(toks) and not toks[i].startswith("-"):
                if tok == "--files":
                    files.append(toks[i])
                i += 1
        elif tok.startswith("-"):
            i += 1
        else:
            files.append(tok)
            i += 1
    return files


def _check_upload(files: list[str]) -> list[Path]:
    """Validate typecheck file arguments (relative, no ``..``, regular, ≤ 5 MB total)."""
    paths: list[Path] = []
    total = 0
    for name in files:
        p = PurePosixPath(name)
        if p.is_absolute() or ".." in p.parts or not name:
            raise RemoteError(f"apple: typecheck file must be a relative path without '..': {name}")
        local = Path(name)
        if not local.is_file():
            raise RemoteError(f"apple: typecheck file not found or not a regular file: {name}")
        total += local.stat().st_size
        if total > MAX_UPLOAD_BYTES:
            raise RemoteError(f"apple: typecheck upload exceeds 5 MB at: {name}")
        paths.append(local)
    return paths


def _tar_bytes(paths: list[Path]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for p in paths:
            tar.add(str(p), arcname=p.as_posix(), recursive=False)
    return buf.getvalue()


def _is_cwd_option(tok: str) -> bool:
    """True for ``--cwd`` and the abbreviations argparse accepts for it (``--c``, ``--cw``)."""
    name = tok.split("=", 1)[0]
    return len(name) >= 3 and "--cwd".startswith(name)


def _typecheck_app_flag(forwarded: list[str]) -> str | None:
    """Value of ``--app`` on ``toolchain typecheck``, or None if not set."""
    split = forwarded.index("--") if "--" in forwarded else len(forwarded)
    head = [t for t in forwarded[:split] if t != "--json"]
    if head[:2] != ["toolchain", "typecheck"]:
        return None
    for idx, tok in enumerate(head[2:], start=2):
        if tok == "--app" and idx + 1 < len(head):
            return head[idx + 1]
        if tok.startswith("--app="):
            return tok.split("=", 1)[1]
    return None


def _typecheck_has_dirty(forwarded: list[str]) -> bool:
    split = forwarded.index("--") if "--" in forwarded else len(forwarded)
    return "--dirty" in forwarded[:split]


def _collect_dirty_swift_files() -> list[str]:
    """Return locally modified/untracked Swift or manifest files under apps/ or clients/."""
    proc = subprocess.run(
        ["git", "status", "--porcelain", "-z", "-uall", "--", "apps/", "clients/"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        return []
    raw_entries = proc.stdout.decode("utf-8", errors="replace").split("\0")
    found: list[str] = []
    idx = 0
    while idx < len(raw_entries):
        entry = raw_entries[idx]
        idx += 1
        if len(entry) < 4:
            continue
        status = entry[:2]
        path = entry[3:]
        if status[0] in ("R", "C") and idx < len(raw_entries):
            idx += 1  # consume rename/copy source path
        if "/Vendor/" in f"/{path}" or ".build/" in path:
            continue
        if not (path.endswith(".swift") or path.endswith(("/Package.swift", "/project.yml")) or path in ("Package.swift", "project.yml")):
            continue
        if Path(path).is_file() and path not in found:
            found.append(path)
    return found


def _typecheck_app_overlay_cmd(opts: dict[str, Any], forwarded: list[str]) -> str:
    repo = _repo_expr(opts["repo"], tilde='"$HOME"/')
    split = forwarded.index("--") if "--" in forwarded else len(forwarded)
    head: list[str] = []
    i = 0
    while i < split:
        tok = forwarded[i]
        if _is_cwd_option(tok) or tok == "--overlay" or tok.startswith("--overlay="):
            i += 1 if "=" in tok else 2
        else:
            head.append(tok)
            i += 1
    start = head.index("typecheck") + 1
    argv = shlex.join(head[:start]) + ' --overlay "$d" ' + shlex.join(head[start:] + forwarded[split:])
    return (
        'd=$(mktemp -d /tmp/apple-kit-tc.XXXXXX) && tar -xzf - -C "$d" && '
        f"cd {repo} && {shlex.quote(opts['python'])} -m apple_kit {argv}; "
        'rc=$?; rm -rf "$d"; exit $rc'
    )


def _typecheck_cmd(opts: dict[str, Any], forwarded: list[str]) -> str:
    repo = _repo_expr(opts["repo"], tilde='"$HOME"/')
    split = forwarded.index("--") if "--" in forwarded else len(forwarded)
    head = []
    i = 0
    while i < split:
        if _is_cwd_option(forwarded[i]):
            i += 1 if "=" in forwarded[i] else 2
        else:
            head.append(forwarded[i])
            i += 1
    # Keep options before positional files so argparse still accepts a later `--`.
    start = head.index("typecheck") + 1
    argv = shlex.join(head[:start]) + ' --cwd "$d" ' + shlex.join(head[start:] + forwarded[split:])
    return (
        'd=$(mktemp -d /tmp/apple-kit-tc.XXXXXX) && tar -xzf - -C "$d" && cd "$d" && '
        f"PYTHONPATH={repo} {shlex.quote(opts['python'])} -m apple_kit {argv}; "
        'rc=$?; rm -rf "$d"; exit $rc'
    )


def _mac_info(opts: dict[str, Any], runner: Callable[..., Any]) -> int:
    host = opts["host"]
    res = runner(_ssh_argv(host, _info_cmd(opts)), capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if res.returncode == 255:
        return _unreachable(host)
    parts = (res.stdout or "").split()
    if res.returncode != 0 or len(parts) < 3:
        print(f"apple: mac info failed on {host} (rc={res.returncode})", file=sys.stderr)
        return res.returncode or 1
    print(f"mac={host} repo={opts['repo']} head={parts[0]} dirty={parts[1]} python={parts[2]}")
    return 0


def _parse_receipt(stdout: str) -> dict | None:
    """Last JSON object in ``stdout`` that looks like a receipt."""
    dec = json.JSONDecoder()
    starts = [m.start() for m in re.finditer(r"(?m)^\{", stdout)]
    for pos in reversed(starts):
        try:
            obj, _ = dec.raw_decode(stdout[pos:])
        except ValueError:
            continue
        if isinstance(obj, dict) and "command" in obj:
            return obj
    return None


def _pullable(path: Any) -> bool:
    if not isinstance(path, str) or not _PULL_RE.match(path) or not _SAFE_REMOTE_RE.match(path):
        return False
    return ".." not in PurePosixPath(path).parts


def _local_name(dest: Path, base: str) -> Path:
    cand = dest / base
    n = 1
    while cand.exists():
        n += 1
        cand = dest / f"{n}-{base}"
    return cand


def _pull_wanted(receipt: dict) -> list[Any]:
    """Receipt artefacts and stage log paths, unfiltered (callers apply ``_pullable``)."""
    wanted = list(receipt.get("artefacts") or [])
    wanted += [s.get("log_path") for s in receipt.get("stages") or [] if isinstance(s, dict)]
    return wanted


# One round trip that fails unless the remote path is a regular file (not a symlink) and
# reports its real path, so the allow-list is applied to the resolved target too.
_PULL_PROBE = 'test -f "$1" && ! test -L "$1" && realpath "$1"'


def _remote_realpath(host: str, path: str, runner: Callable[..., Any]) -> str | None:
    """Real path of ``path`` on the Mac, or None unless it is a plain regular file."""
    remote_cmd = shlex.join(["sh", "-c", _PULL_PROBE, "_", path])
    res = runner(_ssh_argv(host, remote_cmd), capture_output=True, text=True,
                 stdin=subprocess.DEVNULL, check=False)
    if res.returncode != 0:
        return None
    real = (res.stdout or "").strip()
    return real or None


def _pull(host: str, receipt: dict, dest: Path, runner: Callable[..., Any]) -> dict[str, str]:
    """scp allow-listed artefacts and stage logs into ``dest``; returns {remote path: local path}."""
    wanted = _pull_wanted(receipt)
    dest.mkdir(parents=True, exist_ok=True)
    pulled: dict[str, str] = {}
    for path in wanted:
        if path in pulled or not _pullable(path):
            continue
        real = _remote_realpath(host, path, runner)
        if real is None or not _pullable(real):
            print(f"apple: not pulling {path}: not a regular file inside the allow-listed roots "
                  "(or a symlink)", file=sys.stderr)
            continue
        local = _local_name(dest, PurePosixPath(real).name)
        res = runner(["scp", *_SCP_OPTS, f"{host}:{real}", str(local)], check=False)
        if res.returncode == 0:
            pulled[path] = str(local)
        else:
            print(f"apple: scp of {path} failed (rc={res.returncode})", file=sys.stderr)
    return pulled


def _summary(receipt: dict, pulled: dict[str, str]) -> str:
    mark = {"passed": "✓", "failed": "✗", "blocked": "⊘", "skipped": "·"}
    lines = [f"{'OK' if receipt.get('ok') else 'FAIL'}  {receipt.get('command')}"]
    for s in receipt.get("stages") or []:
        lines.append(
            f"  {mark.get(s.get('status'), '?')} {str(s.get('name')):<14} "
            f"{float(s.get('duration_s') or 0):>7.1f}s  {s.get('detail', '')}"
        )
    lines += [f"  → {local}" for local in pulled.values()]
    return "\n".join(lines)


def _forward_pull(opts: dict[str, Any], forwarded: list[str], want_json: bool, runner: Callable[..., Any],
                  stdin_bytes_for: Callable[[list[Path]], bytes] | None = None) -> int:
    host = opts["host"]
    argv = forwarded if want_json else ["--json", *forwarded]
    cmd, kwargs = _prepare_forward(opts, argv, stdin_bytes_for)
    # Tar uploads must remain bytes; decode captured stdout afterwards in that case.
    res = runner(_ssh_argv(host, cmd), stdout=subprocess.PIPE, text="input" not in kwargs, **kwargs)
    if res.returncode == 255:
        return _unreachable(host)
    stdout = res.stdout or ""
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", "replace")
    receipt = _parse_receipt(stdout)
    if receipt is None:
        print(stdout, end="")
        return res.returncode
    pulled = _pull(host, receipt, Path(opts["pull"]), runner)
    return _report_pull(receipt, pulled, want_json, res.returncode)


def _report_pull(receipt: dict, pulled: dict[str, str], want_json: bool, fallback_rc: int) -> int:
    """Print the pulled receipt (JSON or summary) and return its exit code."""
    if want_json:
        print(json.dumps({**receipt, "pulled": pulled}, indent=2, default=str))
    else:
        print(_summary(receipt, pulled))
        out = (receipt.get("context") or {}).get("stdout")
        if isinstance(out, str) and out.strip():
            print(out.rstrip())
        err = (receipt.get("context") or {}).get("stderr")
        if isinstance(err, str) and err.strip():
            print(err.rstrip())
    code = receipt.get("exit_code")
    return code if isinstance(code, int) else fallback_rc


def _prepare_forward(opts: dict[str, Any], forwarded: list[str],
                     stdin_bytes_for: Callable[[list[Path]], bytes] | None) -> tuple[str, dict[str, Any]]:
    """Apply identical upload validation and transport setup to both output modes."""
    files = _typecheck_files(forwarded)
    kwargs: dict[str, Any] = {"check": False}
    if files is None:
        kwargs["stdin"] = subprocess.DEVNULL  # never swallow the caller's stdin (e.g. inside a `while read` loop)
        cmd = _remote_cmd(opts, forwarded)
    elif _typecheck_app_flag(forwarded) is not None:
        upload_files = list(files)
        if _typecheck_has_dirty(forwarded):
            for df in _collect_dirty_swift_files():
                if df not in upload_files:
                    upload_files.append(df)
        if upload_files:
            paths = _check_upload(upload_files)
            kwargs["input"] = (stdin_bytes_for or _tar_bytes)(paths)
            cmd = _typecheck_app_overlay_cmd(opts, forwarded)
        else:
            kwargs["stdin"] = subprocess.DEVNULL
            cmd = _remote_cmd(opts, forwarded)
    else:
        paths = _check_upload(files)
        kwargs["input"] = (stdin_bytes_for or _tar_bytes)(paths)
        cmd = _typecheck_cmd(opts, forwarded)
    return cmd, kwargs


def _forward_stream(opts: dict[str, Any], forwarded: list[str], runner: Callable[..., Any],
                    stdin_bytes_for: Callable[[list[Path]], bytes] | None) -> int:
    host = opts["host"]
    cmd, kwargs = _prepare_forward(opts, forwarded, stdin_bytes_for)
    res = runner(_ssh_argv(host, cmd), **kwargs)
    if res.returncode == 255:
        return _unreachable(host)
    return res.returncode


def _ssh_present(runner: Callable[..., Any], which: Callable[[str], str | None] | None) -> bool:
    """ssh is the only transport. An injected runner counts as ssh, so fakes never probe this host."""
    if which is not None:
        return bool(which("ssh"))
    return runner is not subprocess.run or bool(shutil.which("ssh"))


def forward(argv: list[str], *, env: Mapping[str, str] = os.environ, runner: Callable[..., Any] = subprocess.run,
            stdin_bytes_for: Callable[[list[Path]], bytes] | None = None,
            which: Callable[[str], str | None] | None = None) -> int:
    try:
        opts, forwarded = _split_flags(argv, env)
        _warn_local_paths(forwarded, os.path.expanduser("~"))
        if not _ssh_present(runner, which):
            return _ssh_missing()
        if opts["info"]:
            return _mac_info(opts, runner)
        if opts["pull"]:
            head = forwarded[:forwarded.index("--")] if "--" in forwarded else forwarded
            return _forward_pull(opts, forwarded, "--json" in head, runner, stdin_bytes_for)
        return _forward_stream(opts, forwarded, runner, stdin_bytes_for)
    except RemoteError as e:
        print(str(e), file=sys.stderr)
        return 2
    except FileNotFoundError:
        return _ssh_missing()


def _ssh_missing() -> int:
    """No ssh binary (e.g. cloud sessions): one clean error line."""
    print("apple: ssh binary not found on this host, so the Mac cannot be reached; "
          "run this from remote-host or the Mac", file=sys.stderr)
    return 2
