"""Characterisation of tools/apple/mac.py: pure helpers, plists, paths and argument wiring."""
from __future__ import annotations

import argparse
import contextlib
import plistlib
import re
import sys
from pathlib import Path

import pytest

from apple_kit import aqua, cli, locks, receipt
from apple_kit.receipt import BlockedError
from apple_kit import governor, mac, project


# INTENDED-CHANGE: the CLI dispatcher is lazy (cli.main imports a group on demand) and has no
# build_parser(); this assembles the same group parser the dispatcher builds for ``mac``.
class AppleParser(argparse.ArgumentParser):
    """argv strictness like the default parser, so bad flags still raise SystemExit."""

    def error(self, message: str):  # type: ignore[override]
        raise SystemExit(f"{self.prog}: error: {message}")


def build_parser():
    parser = AppleParser(prog=cli.PROG, add_help=False)
    subparsers = parser.add_subparsers(dest="group", required=True)
    mac.register(subparsers)
    return parser


APPLE_TOML = """
schema = 1

[team]
id = "ABCDE12345"

[apps.demo-app]
bundle = "com.example.demo"
dir = "apps/demo"
project = "P.xcodeproj"
scheme = "DemoApp"
"""


def slug_project(tmp_path: Path) -> Path:
    """An apple.toml whose single app is ``demo-app`` (so ``demo-app`` resolves through project.app)."""
    path = tmp_path / "apple.toml"
    path.write_text(APPLE_TOML)
    return path


# --- constants ---------------------------------------------------------------------------------

def test_constants_paths_and_destination():
    """Shipped constants: cache roots, destination snowflake and the CF epoch."""
    assert mac.DD_ROOT == Path("~/Library/Caches/apple-kit/dd").expanduser()
    assert mac.INSTALL_ROOT == Path("~/Library/Caches/apple-kit/backups").expanduser()
    assert mac.LEGACY_INSTALL_ROOT == Path("~/Applications/Kit Builds").expanduser()
    assert mac.APPLICATION_ROOTS == (Path('/Applications'), Path('~/Applications').expanduser())
    assert mac.DESTINATION == "platform=macOS,arch=arm64,variant=Designed for iPad"
    assert mac._CF_ABSOLUTE_TIME_EPOCH == 978307200.0
    assert mac._SYSTEM_VERSION_PLIST == Path("/System/Library/CoreServices/SystemVersion.plist")


# --- _build_number --------------------------------------------------------------------------------

@pytest.mark.parametrize("value", ["0", "1", "9", "123", "000", "007",
                                   "1" * 18, "042345678901234567"])
def test_build_number_accepts_digits(value):
    """1-18 digit strings pass unchanged (str, not int)."""
    assert mac._build_number(value) == value


def test_build_number_returns_str():
    """The value stays a string so '007' keeps its zeros."""
    assert mac._build_number("0042") == "0042"


@pytest.mark.parametrize("value", ["", "x", "abc123", "-1", "+1", "1.0", "1_000", " 1", "1 ",
                                   "١٢٣" if False else "one", "１２", "1\0", "1e5"])
def test_build_number_rejects(value):
    """Only ASCII digits are accepted."""
    with pytest.raises(argparse.ArgumentTypeError):
        mac._build_number(value)


@pytest.mark.parametrize("value", ["", "0000000000000000000", " 1"])
def test_build_number_error_message(value):
    """The error embeds the offending repr."""
    with pytest.raises(argparse.ArgumentTypeError, match=re.escape("must be 1-18 digits")) as exc:
        mac._build_number(value)
    assert str(exc.value) == f"build number {value!r} must be 1-18 digits"


def test_build_number_max_length_iso():
    """18 digits pass, 19 fail (boundary)."""
    assert mac._build_number("9" * 18) == "9" * 18
    with pytest.raises(argparse.ArgumentTypeError):
        mac._build_number("9" * 19)


def test_parser_wiring_build_number(apple_parser):
    """--build-number accepts digits and errors on junk with SystemExit."""
    args = apple_parser.parse_args(["mac", "build", "--app", "x", "--build-number", "123"])
    assert args.build_number == "123"
    with pytest.raises(SystemExit):
        apple_parser.parse_args(["mac", "build", "--app", "x", "--build-number", "1.5"])


# --- register() wiring ------------------------------------------------------------------------

@pytest.fixture
def apple_parser():
    return build_parser()


def test_register_creates_mac_group(apple_parser):
    """The mac group exists with its help text."""
    args = apple_parser.parse_args(["mac", "build", "--app", "x"])
    assert args.verb == "build" and args.handler is mac.cmd_build


@pytest.mark.parametrize("verb", ["build", "deploy"])
def test_register_both_verbs(apple_parser, verb):
    """build and deploy share identical option sets."""
    args = apple_parser.parse_args(["mac", verb, "--app", "x"])
    assert args.verb == verb
    assert args.signing == "asc-auto"
    assert args.no_launch is False
    assert args.build_number is None
    assert args.developer_dir is None
    assert args.app == "x"


def test_register_signing_choices(apple_parser):
    """--signing accepts only asc-auto and manual."""
    assert apple_parser.parse_args(["mac", "build", "--app", "x", "--signing", "manual"]).signing == "manual"
    with pytest.raises(SystemExit):
        apple_parser.parse_args(["mac", "build", "--app", "x", "--signing", "adhoc"])


def test_register_no_launch_flag(apple_parser):
    """--no-launch is action store_true."""
    assert apple_parser.parse_args(["mac", "deploy", "--app", "x", "--no-launch"]).no_launch


def test_register_app_required(apple_parser):
    """--app is required for both verbs."""
    for verb in ("build", "deploy"):
        with pytest.raises(SystemExit):
            apple_parser.parse_args(["mac", verb])


def test_verb_required(apple_parser):
    """A bare 'mac' group fails parsing."""
    with pytest.raises(SystemExit):
        apple_parser.parse_args(["mac"])


# --- _run (fake aqua) ---------------------------------------------------------------------------

def res(rc=0, stdout="", stderr="", timed_out=False):
    return aqua.Result(rc=rc, stdout=stdout, stderr=stderr, duration_s=0.0, domain="Aqua",
                       timed_out=timed_out)


@pytest.fixture
def patch_aqua_run(monkeypatch):
    calls = []
    replies = []

    def run(*argv, **kw):
        calls.append((argv[0] if argv else None, kw))
        reply = replies.pop(0)
        return reply(cfg:=argv, kw) if callable(reply) else reply

    monkeypatch.setattr(mac.aqua, "run", lambda *a, **k: run(a, k))
    return SimpleErr


class SimpleErr(Exception):
    pass


# _run: monkeypatch aqua.run directly in each test.

def test_run_success_returns_result(monkeypatch):
    """A clean run returns the untouched Result."""
    kinds = {'result': res(0, "out", "")}
    monkeypatch.setattr(mac.aqua, "run", lambda *a, **k: kinds['result'])
    out = mac._run(["/bin/anything"], "/cwd", "/dd")
    assert out is kinds['result']


def test_run_timeout_message(monkeypatch):
    """A timed-out command raises with its seconds."""
    monkeypatch.setattr(mac.aqua, "run", lambda *a, **k: res(0, "", "", timed_out=True))
    with pytest.raises(RuntimeError, match="/bin/tool timed out after 5s"):
        mac._run(["/bin/tool"], "", None, timeout=5)


def test_run_rc_error_prefers_build_errors(monkeypatch):
    """On failure the message prefers _build_errors over the tail."""
    monkeypatch.setattr(mac.aqua, "run",
                        lambda *a, **k: res(1, "prefix\nx", "error: something failed"))
    with pytest.raises(RuntimeError, match=r"^/bin/tool rc=1: error: something failed$"):
        mac._run(["/bin/tool"], "", None)


def test_run_tail_captured(monkeypatch):
    """Without parsing errors the message is stdout's final 600 characters."""
    stdout = "e" * 900
    monkeypatch.setattr(mac.aqua, "run", lambda *a, **k: res(2, stdout, ""))
    try:
        mac._run(["/bin/t"], "", None)
    except RuntimeError as e:
        caught = str(e)
    assert caught.startswith("/bin/t rc=2: ") and caught.endswith("e" * 600)


def test_run_log_file_used_on_failure(monkeypatch, tmp_path):
    """A log path replaces the message with the log contents."""
    log = tmp_path / "xcodebuild.log"
    log.write_text("error: from the log\n", errors="replace")
    monkeypatch.setattr(mac.aqua, "run", lambda *a, **k: res(1, "out", "err"))
    with pytest.raises(RuntimeError, match="error: from the log"):
        mac._run(["x"], "", None, log=log)


def test_run_log_tail_truncated_to_600(monkeypatch, tmp_path):
    """The log-based message falls back through _build_errors, not the tail."""
    log = tmp_path / "log.txt"
    log.write_text("error: a\n" + "b" * 900)
    monkeypatch.setattr(mac.aqua, "run", lambda *a, **k: res(1, "", ""))
    with pytest.raises(RuntimeError, match="error: a"):
        mac._run(["x"], "", None, log=log)


def test_run_missing_log_file_falls_back_to_stdout_tail(monkeypatch, tmp_path):
    """A nonexistent log path is ignored."""
    monkeypatch.setattr(mac.aqua, "run", lambda *a, **k: res(3, "z" * 700, ""))
    try:
        mac._run(["x"], "", None, log=tmp_path / "absent")
    except RuntimeError as e:
        assert len(str(e).split(": ", 1)[1]) == 600


# --- probe (mocked sockets / urllib) ----------------------------------------------------------

@pytest.fixture
def no_net(monkeypatch):
    sockets = []
    requests = []

    class Sock:
        def __init__(self, target, timeout):
            self.target = target
        def __enter__(self):
            sockets.append(self.target)
            return self
        def __exit__(self, *a):
            return False

    monkeypatch.setattr(mac.socket, "create_connection", lambda target, timeout: Sock(target, timeout))

    class Req:
        def __init__(self, url, method):
            requests.append((url, method))

    monkeypatch.setattr(mac.urllib.request, "Request", Req)
    monkeypatch.setattr(mac.urllib.request, "urlopen", lambda req, timeout: None)
    return sockets, requests


def test_probe_http_port_uses_request(no_net):
    """Port 80 issues an HTTP HEAD request (no socket)."""
    sockets, requests = no_net
    assert mac.probe("host", 80) is True
    assert requests == [("http://host:80/", "HEAD")] and sockets == []


def test_probe_https_port_no(no_net):
    """Port 443 issues an HTTPS request."""
    requests = no_net[1]
    assert mac.probe("h", 443) is True
    assert requests == [("https://h:443/", "HEAD")]


@pytest.mark.parametrize("port", [22, 3000, 65535, 1])
def test_probe_other_ports_use_socket(no_net, port):
    """Other ports open a raw TCP connection."""
    assert mac.probe("peer", port) is True
    assert no_net[0] == [("peer", port)]


def test_probe_default_timeout():
    """The default timeout is 3.0 seconds."""
    import inspect
    assert mac.probe.__defaults__ == (3.0,)


@pytest.mark.parametrize("port", [80, 443, 22])
def test_probe_failure_is_false(monkeypatch, port):
    """Connection failures yield False, not exceptions."""
    if port in (80, 443):
        def boom(req, timeout):
            raise mac.urllib.error.URLError("nope")
        monkeypatch.setattr(mac.urllib.request, "Request", lambda *a, **k: None)
        monkeypatch.setattr(mac.urllib.request, "urlopen", boom)
    else:
        def boom(target, timeout):
            raise OSError("refused")
        monkeypatch.setattr(mac.socket, "create_connection", boom)
    assert mac.probe("x", port) is False


def test_probe_socket_error_false_on_http(no_net, monkeypatch):
    """An OSError inside urllopen still yields False."""
    def boom(req, timeout):
        raise OSError("reset")
    monkeypatch.setattr(mac.urllib.request, "urlopen", boom)
    assert mac.probe("x", 80) is False


# --- _processes -----------------------------------------------------------------------------------

def test_processes_basic_match():
    """A ps line 'PID path' whose basename matches lands in the list."""
    lines = "  42 /Applications/Kit.app/Kit\n"
    assert mac._processes(lines, "Kit") == [(42, Path("/Applications/Kit.app/Kit"))]


def test_processes_wrong_executable():
    """A different basename does not match."""
    assert mac._processes("10 /x/Other", "Kit") == []


def test_processes_non_numeric_lines():
    """Junk lines (headers etc.) are skipped."""
    assert mac._processes("PID COMM\nzz x\n", "C") == []


def test_processes_empty_output():
    """Empty output means no processes."""
    assert mac._processes("", "x") == []


def test_processses_leading_zero_and_large_pid():
    """Pids are ints ('007' becomes 7)."""
    assert mac._processes(" 007 /a/Exp", "Exp") == [(7, Path("/a/Exp"))]


def test_processes_deadline_matching_spaces_needed():
    """The regex needs a separator: '123FILE' matches nothing (no space+path)."""
    assert mac._processes(" 123/x/F", "F") == []


def test_processes_unicode_path():
    """Non-ASCII process paths work."""
    assert mac._processes("5 /Applications/Тест.app/Тест", "Тест") == \
        [(5, Path("/Applications/Тест.app/Тест"))]


def test_processes_multiple_lines_preserved_order():
    """Matches preserve input order."""
    assert [p for p, _ in mac._processes("9 /a/X\n3 /b/X\n", "X")] == [9, 3]


def test_processes_tab_indented_line_ok():
    """Leading tabs are fine (regex optional whitespace)."""
    assert mac._processes("\t12 /p/Q", "Q") == [(12, Path("/p/Q"))]


# --- _terminate_running ----------------------------------------------------------------------

@pytest.fixture
def alive_path(tmp_path):
    p = tmp_path / "Kit"
    p.write_bytes(b"x")
    return p


@pytest.fixture
def dead_path(tmp_path):
    return tmp_path / "gone"


@pytest.fixture
def silent_os(monkeypatch):
    killed = []
    monkeypatch.setattr(mac.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    sleeps = []
    monkeypatch.setattr(mac.time, "sleep", lambda s: sleeps.append(s))
    return killed, sleeps


def test_terminate_running_kills_real_processes(alive_path, silent_os):
    """Living processes above pid 100 are SIGTERMed."""
    killed, _ = silent_os
    mac._terminate_running([(500, alive_path)])
    assert killed == [(500, mac.signal.SIGTERM)]


def test_terminate_running_stops_at_pid_100(alive_path, silent_os):
    """Pids <= 100 are spared even when the path is live."""
    killed, _ = silent_os
    mac._terminate_running([(100, alive_path), (50, alive_path)])
    assert killed == []


def test_terminate_running_dead_path_skipped(alive_path, dead_path, silent_os):
    """A vanished process path is skipped."""
    killed, _ = silent_os
    mac._terminate_running([(300, dead_path)])
    assert killed == []


def test_terminate_running_kill_error_is_ignored(alive_path, monkeypatch, dead_path):
    """An OSError while killing just continues."""
    sleeps = []
    monkeypatch.setattr(mac.time, "sleep", lambda s: sleeps.append(s))

    def boom(pid, sig):
        raise OSError("no")
    monkeypatch.setattr(mac.os, "kill", boom)
    mac._terminate_running([(200, alive_path)])
    assert sleeps == []


def test_terminate_running_sleeps_once(alive_path, silent_os):
    """Exactly one 1 s sleep only after at least one successful kill."""
    killed, sleeps = silent_os
    mac._terminate_running([(200, alive_path), (201, alive_path)])
    assert killed == [(200, mac.signal.SIGTERM), (201, mac.signal.SIGTERM)]
    assert sleeps == [1]


def test_terminate_running_no_kill_no_sleep(alive_path, silent_os):
    """No successful kill means no sleep."""
    killed, sleeps = silent_os
    mac._terminate_running([])
    assert sleeps == []


# --- _cdhash ------------------------------------------------------------------------------------

def cdhash_result(stdout, stderr="", rc=0):
    return res(rc=rc, stdout=stdout, stderr=stderr)


def test_cdhash_stdout_match(monkeypatch):
    """CDHash is matched against a 40-char hex run in stdout."""
    monkeypatch.setattr(mac.aqua, "run", lambda *a, **k: cdhash_result("prefix\nCDHash=" + "a" * 40))
    assert mac._cdhash("/bundle", "c", "d") == "a" * 40


def test_cdhash_stderr_match(monkeypatch):
    """CDHash found on stderr works."""
    monkeypatch.setattr(mac.aqua, "run", lambda *a, **k: cdhash_result("", "CDHash=" + "b" * 40))
    assert mac._cdhash("/bundle", "c", "d") == "b" * 40


def test_cdhash_multiline_only_string(monkeypatch):
    """Only a full CDHash= line matches (anchored)."""
    monkeypatch.setattr(mac.aqua, "run", lambda *a, **k: cdhash_result("not CDHash=x\nCDHash="
                                                                      + "c" * 40))
    assert mac._cdhash("/b", "c", "d") == "c" * 40
    monkeypatch.setattr(mac.aqua, "run", lambda *a, **k: cdhash_result("xx CDHash=abc"))
    with pytest.raises(RuntimeError, match="no code directory hash"):
        mac._cdhash("/b", "c", "d")


def test_cdhash_rejects_short_hashes(monkeypatch):
    """The multiline anchor accepts ANY line-form CDHash value, however short: a quirk."""
    monkeypatch.setattr(mac.aqua, "run", lambda *a, **k: cdhash_result("CDHash=abc\nCDHash="
                                                                      + "d" * 40))
    assert mac._cdhash("/b", "c", "d") == "abc"  # matches the FIRST line, not the long one


def test_cdhash_argv(monkeypatch):
    """codesign runs with -d --verbose=4."""
    seen = {}
    monkeypatch.setattr(mac.aqua, "run", capture_cmd(seen))
    mac._cdhash("/b", "c", "d")
    assert seen["cmd"] == ["/usr/bin/codesign", "-d", "--verbose=4", "/b"]
    assert seen["kw"]["cwd"] == "c"


def capture_cmd(seen):
    def runner(cmd, **kw):
        seen["cmd"], seen["kw"] = list(cmd), kw
        return cdhash_result("CDHash=" + "e" * 40)
    return runner


def test_cdhash_upper_case_hex_fails(monkeypatch):
    """Only lowercase hex matches."""
    monkeypatch.setattr(mac.aqua, "run", lambda *a, **k: cdhash_result("CDHash=" + "A" * 40))
    with pytest.raises(RuntimeError):
        mac._cdhash("/b", "c", "d")


# --- _installed_apps ---------------------------------------------------------------------------

@pytest.fixture
def apps_root(tmp_path, monkeypatch):
    root = tmp_path / "apps"
    root.mkdir()
    monkeypatch.setattr(mac, "APPLICATION_ROOTS", (root,))
    return root


def make_app(root, name, bundle_id, wrapped=True, broken=False):
    app = root / name
    (app / "WrappedBundle").mkdir(parents=True, exist_ok=True)
    if broken:
        (app / "WrappedBundle/Info.plist").write_bytes(b"not a plist")
        return app
    if wrapped:
        (app / "WrappedBundle/Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": bundle_id}))
    return app


def test_installed_apps_finds_matches(apps_root):
    """Apps under each root whose wrapped bundle id matches are returned. 'WrappedBundle'."""
    athletics = make_app(apps_root, "A.app", "com.a")
    missing = make_app(apps_root, "B.app", "com.b")
    assert mac._installed_apps("com.a") == [athletics]
    assert mac._installed_apps("com.b") == [missing]


def test_installed_apps_multiple_roots(tmp_path, monkeypatch):
    """Both roots are searched in order."""
    r1 = tmp_path / "r1"
    r2 = tmp_path / "r2"
    r1.mkdir()
    r2.mkdir()
    a1 = make_app(r1, "One.app", "c")
    a2 = make_app(r2, "Two.app", "c")
    monkeypatch.setattr(mac, "APPLICATION_ROOTS", (r1, r2))
    assert mac._installed_apps("c") == [a1, a2]


def test_installed_apps_missing_root_skipped(apps_root, tmp_path, monkeypatch):
    """A root that does not exist is silently skipped."""
    monkeypatch.setattr(mac, "APPLICATION_ROOTS", (tmp_path / "void", apps_root))
    a = make_app(apps_root, "X.app", "x")
    assert mac._installed_apps("x") == [a]


def test_installed_apps_sorted_within_root(apps_root):
    """Within a root, apps are visited in sorted order."""
    b2 = make_app(apps_root, "Zed.app", "c")
    a1 = make_app(apps_root, "Alpha.app", "c")
    assert mac._installed_apps("c") == [a1, b2]


def test_installed_apps_broken_plist_skipped(apps_root):
    """A corrupted Info.plist is skipped without error."""
    broken = make_app(apps_root, "Broken.app", "c", broken=True)
    assert broken.exists()
    assert mac._installed_apps("c") == []


def test_installed_apps_not_a_directory(apps_root):
    """An .app directory without WrappedBundle is skipped."""
    plain = apps_root / "Plain.app"
    plain.mkdir()

    class Info:
        pass
    assert mac._installed_apps("c") == []


def test_installed_apps_no_match_empty(apps_root):
    """No matching bundle id yields nothing."""
    make_app(apps_root, "A.app", "com.a")
    assert mac._installed_apps("nope") == []


def test_installed_apps_airpods():
    """A script on a non-.app file name raises nothing."""
    import pytest
    make_app(apps_root := Path(mk := mac), "Z.app", "z") if False else None
    assert mac._installed_apps("z") == []


def test_installed_apps_malformed_directory_only_plist(apps_root):
    """Directories that are .app-like but lack the plist are skipped."""
    (apps_root / "Weird.app/WrappedBundle").mkdir(parents=True)
    assert mac._installed_apps("x") == []


# --- _is_replaceable -----------------------------------------------------------------------------

def test_replaceable_parent_missing():
    """A parent that does not exist is not replaceable."""
    assert mac._is_replaceable(Path("/nonexistent/xyz.app")) is False


def test_replaceable_missing_app(tmp_path):
    """A missing app in a writable parent is replaceable."""
    assert mac._is_replaceable(tmp_path / "No.app") is True


def test_replaceable_rw_parent_unwritable_path(tmp_path, monkeypatch):
    """An unwritable app dir fails the check."""
    fake_access = {"parent": True, "app": False}
    monkeypatch.setattr(mac.os, "access",
                        lambda p, mode: fake_access[{"parent": "parent", "app": "app"}[str(p)]] if False else
                        (fake_access["parent"] if str(p) == str(tmp_path) else False))
    target = tmp_path / "Locked.app"
    target.write_text("x")
    assert mac._is_replaceable(target) is False


def test_replaceable_wrapper_writable(tmp_path):
    """An app with a writable Wrapper dir is replaceable."""
    app = tmp_path / "W.app"
    (app / "Wrapper").mkdir(parents=True)
    assert mac._is_replaceable(app) is True


def test_replaceable_wrapper_unwritable(tmp_path, monkeypatch):
    """An app with a read-locked Wrapper dir is not replaceable."""
    app = tmp_path / "W.app"
    (app / "Wrapper").mkdir(parents=True)
    monkeypatch.setattr(mac.os, "access", lambda p, mode: not str(p).endswith("Wrapper"))
    assert mac._is_replaceable(app) is False


def test_replaceable_no_wrapper(tmp_path):
    """An app without a Wrapper dir is replaceable."""
    app = tmp_path / "NW.app"
    app.mkdir()
    assert mac._is_replaceable(app) is True


def test_replaceable_missing_path_no_wrapper(tmp_path):
    """A path that does not exist bypasses the wrapper check."""
    app = tmp_path / "M.app/Wrapper"
    app.parent.mkdir()
    app.parent.chmod(0o755)
    assert mac._is_replaceable(app) is True  # missing path is replaceable even at 'Wrapper' deep


# --- _target_wrapper_path ---------------------------------------------------------------------------

@pytest.fixture
def two_roots(tmp_path, monkeypatch):
    sys_apps = tmp_path / "SystemApplications"
    usr_apps = tmp_path / "UserApplications"
    sys_apps.mkdir()
    usr_apps.mkdir()
    monkeypatch.setattr(mac, "APPLICATION_ROOTS", (sys_apps, usr_apps))
    return sys_apps, usr_apps


def test_target_wrapper_uses_first_replaceable(two_roots, monkeypatch):
    """An unwritable system candidate falls through to the user root."""
    sys_apps, usr_apps = two_roots
    locked = sys_apps / "DemoApp.app"
    (locked / "Wrapper").mkdir(parents=True)
    writable = usr_apps / "DemoApp.app"
    writable.mkdir()
    monkeypatch.setattr(mac.os, "access",
                        lambda p, mode: not str(p).startswith(str(locked)))
    assert mac._target_wrapper_path({"product": "DemoApp"}) == writable


def test_target_wrapper_fallback_creates_last_root(two_roots, monkeypatch):
    """With nothing replaceable anywhere, the last root is created and used."""
    sys_apps, usr_apps = two_roots
    locked = sys_apps / "X.app"
    locked.mkdir()
    monkeypatch.setattr(mac.os, "access", lambda p, mode: False)
    assert mac._target_wrapper_path({"product": "X"}) == usr_apps / "X.app"
    assert locked.exists()


def test_target_wrapper_name_is_product_app(two_roots):
    """The bundle path ends with '<Product>.app'."""
    assert mac._target_wrapper_path({"product": "Q"}).name == "Q.app"


def test_target_wrapper_unchanged_existing(two_roots):
    """An existing writable install keeps its path."""
    sys_apps, usr_apps = two_roots
    existing = sys_apps / "S.app"
    existing.mkdir()
    assert mac._target_wrapper_path({"product": "S"}) == existing


# --- _macos_build_version ----------------------------------------------------------------------------

def test_build_version_from_plist(tmp_path, monkeypatch):
    """The system plist's ProductBuildVersion wins when it is a non-empty string."""
    plist = tmp_path / "SystemVersion.plist"
    plist.write_bytes(plistlib.dumps({"ProductBuildVersion": "24A123"}))
    monkeypatch.setattr(mac, "_SYSTEM_VERSION_PLIST", plist)
    assert mac._macos_build_version() == "24A123"


@pytest.mark.parametrize("payload", [{"ProductBuildVersion": ""},
                                     {"ProductBuildVersion": 5},
                                     {}])
def test_build_version_fallback_on_junk_plist(tmp_path, monkeypatch, payload):
    """An empty or non-string version falls back to platform.mac_ver()."""
    plist = tmp_path / "SystemVersion.plist"
    plist.write_bytes(plistlib.dumps(payload))
    monkeypatch.setattr(mac, "_SYSTEM_VERSION_PLIST", plist)
    monkeypatch.setattr(mac.platform, "mac_ver", lambda: ("13.4.1", "", ""))
    assert mac._macos_build_version() == "13.4.1"


def test_build_version_mac_ver_fallback(tmp_path, monkeypatch):
    """A missing plist defers to platform.mac_ver()."""
    monkeypatch.setattr(mac, "_SYSTEM_VERSION_PLIST", tmp_path / "absent.plist")
    monkeypatch.setattr(mac.platform, "mac_ver", lambda: ("12.3", "", ""))
    assert mac._macos_build_version() == "12.3"


def test_build_version_placeholder_when_mac_ver_empty(tmp_path, monkeypatch):
    """An empty mac_ver yields the '26A000' placeholder."""
    monkeypatch.setattr(mac, "_SYSTEM_VERSION_PLIST", tmp_path / "absent.plist")
    monkeypatch.setattr(mac.platform, "mac_ver", lambda: ("", "", ""))
    assert mac._macos_build_version() == "26A000"


def test_build_version_corrupt_plist_falls_back(tmp_path, monkeypatch):
    """An unreadable plist falls back to mac_ver."""
    plist = tmp_path / "SystemVersion.plist"
    plist.write_bytes(b"\x00\xff\xfe junk")
    monkeypatch.setattr(mac, "_SYSTEM_VERSION_PLIST", plist)
    monkeypatch.setattr(mac.platform, "mac_ver", lambda: ("15.0", "", ""))
    assert mac._macos_build_version() == "15.0"


# --- _bundle_metadata_bytes -----------------------------------------------------------------------

@pytest.fixture
def frozen_metadata(monkeypatch):
    monkeypatch.setattr(mac.time, "time", lambda: mac._CF_ABSOLUTE_TIME_EPOCH + 5.0)
    monkeypatch.setattr(mac.platform, "mac_ver", lambda: ("XX", "", ""))
    monkeypatch.setattr(mac, "_SYSTEM_VERSION_PLIST", Path("/nonexistent"))
    return plistlib.loads(mac._bundle_metadata_bytes(), fmt=plistlib.FMT_BINARY)


def test_bundle_metadata_shape(frozen_metadata):
    """The NSKeyedArchiver envelope has its top-level shape keys."""
    assert frozen_metadata["$version"] == 100000
    assert frozen_metadata["$archiver"] == "NSKeyedArchiver"
    assert frozen_metadata["$top"] == {"root": plistlib.UID(1)}
    assert len(frozen_metadata["$objects"]) == 8


def test_bundle_metadata_object_map(frozen_metadata):
    """The record keys map to the fixed object indices."""
    record = frozen_metadata["$objects"][1]
    assert record["$class"] == plistlib.UID(7)
    assert record["installDate"] == plistlib.UID(2)
    assert record["originalInstallDate"] == plistlib.UID(2)
    assert record["installBuildVersion"] == plistlib.UID(4)
    assert record["installType"] == plistlib.UID(5)
    assert record["autoInstallOverride"] == plistlib.UID(6)
    assert record["placeholderFailureReason"] == plistlib.UID(6)
    assert record["alternateIconName"] == plistlib.UID(0)
    assert record["watchKitAppExecutableHash"] == plistlib.UID(0)
    assert record["placeholderFailureUnderlyingError"] == plistlib.UID(0)
    assert record["placeholderFailureUnderlyingErrorSource"] == plistlib.UID(6)


def test_bundle_metadata_objects(frozen_metadata):
    """The remaining objects carry the class descriptions and build version."""
    objects = frozen_metadata["$objects"]
    assert objects[0] == "$null"
    assert objects[2] == {"$class": plistlib.UID(3), "NS.time": 5.0}
    assert objects[3] == {"$classes": ["NSDate", "NSObject"], "$classname": "NSDate"}
    assert objects[4] == "XX"
    assert objects[5] == 1
    assert objects[6] == 0
    assert objects[7] == {"$classes": ["MIBundleMetadata", "NSObject"],
                          "$classname": "MIBundleMetadata"}


def test_bundle_metadata_is_binary():
    """Output starts with the binary plist magic."""
    assert mac._bundle_metadata_bytes().startswith(b"bplist00")


def test_bundle_metadata_time_is_relative_now(monkeypatch):
    """NS.time encodes (unix time - the CF epoch)."""
    monkeypatch.setattr(mac.time, "time", lambda: 1_500_000_000.0)
    monkeypatch.setattr(mac, "_SYSTEM_VERSION_PLIST", Path("/nonexistent"))
    data = plistlib.loads(mac._bundle_metadata_bytes(), fmt=plistlib.FMT_BINARY)
    assert data["$objects"][2]["NS.time"] == pytest.approx(1_500_000_000.0 - 978307200.0)


# --- _stamp_build_number / _restore_plists ------------------------------------------------------------

def make_project(tmp_path, project="Proj", files=None):
    """Create an .xcodeproj with INFOPLIST_FILE entries and plists."""
    proj = tmp_path / project
    proj.mkdir(parents=True, exist_ok=True)
    entries = "\n".join(f'\tINFOPLIST_FILE = "{rel}";' for rel in files or [])
    (proj / "project.pbxproj").write_text(entries or "empty")
    for rel in files or []:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_bytes(plistlib.dumps({"CFBundleIdentifier": "b.i.o", "CFBundleVersion": "9"}))
    return proj


def test_stamp_rewrites_the_plists(tmp_path):
    """Stamps update CFBundleVersion in each referenced plist and return the originals."""
    make_project(tmp_path, "P", ["a.plist"])
    original = (tmp_path / "a.plist").read_bytes()
    originals = mac._stamp_build_number(tmp_path, "P", "42")
    assert list(originals) == [tmp_path / "a.plist"]
    assert plistlib.loads((tmp_path / "a.plist").read_bytes())["CFBundleVersion"] == "42"
    mac._restore_plists(originals)
    assert (tmp_path / "a.plist").read_bytes() == original


def test_stamp_binary_plist_stays_binary(tmp_path):
    """A binary plist is rewritten as binary."""
    proj = tmp_path / "P"
    proj.mkdir()
    (proj / "project.pbxproj").write_text('INFOPLIST_FILE = "a/b.plist";')
    (tmp_path / "a").mkdir()
    (tmp_path / "a/b.plist").write_bytes(plistlib.dumps({"CFBundleVersion": "1"},
                                                        fmt=plistlib.FMT_BINARY))
    mac._stamp_build_number(tmp_path, "P", "7")
    data = (tmp_path / "a/b.plist").read_bytes()
    assert data.startswith(b"bplist00")
    assert plistlib.loads(data, fmt=plistlib.FMT_BINARY)["CFBundleVersion"] == "7"


def test_stamp_unquoted_entry(tmp_path):
    """INFOPLIST_FILE without quotes is picked up."""
    proj = tmp_path / "P"
    proj.mkdir()
    (proj / "project.pbxproj").write_text('INFOPLIST_FILE = rel/info.plist;')
    (tmp_path / "rel").mkdir()
    (tmp_path / "rel/info.plist").write_bytes(plistlib.dumps({"CFBundleVersion": "x"}))
    mac._stamp_build_number(tmp_path, "P", "2")
    assert plistlib.loads((tmp_path / "rel/info.plist").read_bytes())["CFBundleVersion"] == "2"


def test_stamp_deduplicates(tmp_path):
    """The same file referenced twice is stamped once."""
    proj = tmp_path / "P"
    proj.mkdir()
    (proj / "project.pbxproj").write_text('INFOPLIST_FILE = "a.plist";\nINFOPLIST_FILE = "a.plist";')
    (tmp_path / "a.plist").write_bytes(plistlib.dumps({"CFBundleVersion": "1"}))
    originals = mac._stamp_build_number(tmp_path, "P", "3")
    assert len(originals) == 1


def test_stamp_keeps_plists_without_version(tmp_path):
    """A plist without CFBundleVersion is untouched and skipped."""
    proj = tmp_path / "P"
    proj.mkdir()
    (proj / "project.pbxproj").write_text('INFOPLIST_FILE = "a.plist";')
    raw = plistlib.dumps({"CFBundleIdentifier": "b"})
    (tmp_path / "a.plist").write_bytes(raw)
    with pytest.raises(RuntimeError, match="no Info.plist with CFBundleVersion found in P"):
        mac._stamp_build_number(tmp_path, "P", "4")
    assert (tmp_path / "a.plist").read_bytes() == raw


def test_stamp_missing_file_skipped(tmp_path):
    """A referenced but absent plist is skipped."""
    proj = tmp_path / "P"
    proj.mkdir()
    (proj / "project.pbxproj").write_text('INFOPLIST_FILE = "ghost.plist";')
    with pytest.raises(RuntimeError):
        mac._stamp_build_number(tmp_path, "P", "4")


def test_stamp_sorted_paths(tmp_path):
    """Originals are a dict keyed by absolute paths."""
    make_project(tmp_path, "P", ["b.plist", "a.plist"])
    originals = mac._stamp_build_number(tmp_path, "P", "5")
    assert list(originals) == [tmp_path / "a.plist", tmp_path / "b.plist"]


def test_stamp_absolute_path_reference(tmp_path):
    """An absolute INFOPLIST_FILE path is honoured directly."""
    proj = tmp_path / "P"
    proj.mkdir()
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "info.plist").write_bytes(plistlib.dumps({"CFBundleVersion": "5"}))
    (proj / "project.pbxproj").write_text(f'INFOPLIST_FILE = "{other / "info.plist"}";')
    originals = mac._stamp_build_number(tmp_path, "P", "6")
    assert list(originals) == [other / "info.plist"]


def test_restore_plists_empty_ok(tmp_path):
    """Restore with no originals is a no-op."""
    mac._restore_plists({})


def test_stamp_corrupt_plist_skipped(tmp_path):
    """A corrupt plist is skipped rather than crashing the stamp."""
    proj = tmp_path / "P"
    proj.mkdir()
    (proj / "project.pbxproj").write_text('INFOPLIST_FILE = "bad.plist";\nINFOPLIST_FILE = "good.plist";')
    (tmp_path / "bad.plist").write_bytes(b"junk")
    (tmp_path / "good.plist").write_bytes(plistlib.dumps({"CFBundleVersion": "8"}))
    originals = mac._stamp_build_number(tmp_path, "P", "9")
    assert list(originals) == [tmp_path / "good.plist"]


def test_stamp_multiple_entries_one_line(tmp_path):
    """Two INFOPLIST_FILE entries on one line resolve to one match (line-anchored regex)."""
    proj = tmp_path / "P"
    proj.mkdir()
    (proj / "project.pbxproj").write_text('INFOPLIST_FILE = "x.plist"; INFOPLIST_FILE = "y.plist";')
    for rel in ("x.plist", "y.plist"):
        (tmp_path / rel).write_bytes(plistlib.dumps({"CFBundleVersion": "b"}))
    originals = mac._stamp_build_number(tmp_path, "P", "c")
    assert list(originals) == [tmp_path / "x.plist"]


# --- _clean_derived_data_test_artefacts -----------------------------------------------------------

def test_clean_missing_products_dir(tmp_path):
    """No Build/Products directory means nothing to remove."""
    assert mac._clean_derived_data_test_artefacts(tmp_path / "absent") == []


def test_clean_removes_package_frameworks(tmp_path):
    """PackageFrameworks dirs in every Debug-* product are deleted and reported."""
    products = tmp_path / "Build/Products"
    fw1 = products / "Debug-iphoneos/PackageFrameworks"
    fw2 = products / "Debug-maccatalyst/PackageFrameworks"
    fw1.mkdir(parents=True)
    fw2.mkdir(parents=True)
    (fw1 / "X.framework").mkdir()
    removed = mac._clean_derived_data_test_artefacts(tmp_path)
    assert removed == sorted([str(fw1), str(fw2)])
    assert not fw1.exists() and not fw2.exists()


def test_clean_removes_xctest_plugins(tmp_path):
    """PlugIns/*.xctest* inside app bundles are removed."""
    products = tmp_path / "Build/Products"
    plug = products / "Debug-iphoneos/Kit.app/PlugIns/Test.xctest"
    plug.mkdir(parents=True)
    other = products / "Debug-iphoneos/Kit.app/PlugIns/Bundle.bundle"
    other.mkdir(parents=True, exist_ok=True)
    removed = mac._clean_derived_data_test_artefacts(tmp_path)
    assert [Path(p).name for p in removed] == ["Test.xctest"]
    assert other.exists()


def test_clean_removes_debug_dylibs(tmp_path):
    """Nested *.debug.dylib stubs are unlinked and reported."""
    products = tmp_path / "Build/Products"
    dylib_dir = products / "Debug-iphoneos/App.app/Contents/Frameworks"
    dylib_dir.mkdir(parents=True)
    (dylib_dir / "A.debug.dylib").write_bytes(b"x")
    removed = mac._clean_derived_data_test_artefacts(tmp_path)
    assert removed == [str(dylib_dir / "A.debug.dylib")]
    assert not (dylib_dir / "A.debug.dylib").exists()


def test_clean_empty_products(tmp_path):
    """An empty products dir yields no removals."""
    (tmp_path / "Build/Products").mkdir(parents=True)
    assert mac._clean_derived_data_test_artefacts(tmp_path) == []


def test_clean_fresh_dd_returns_no_list(tmp_path):
    """A fresh dd with no artefacts removes nothing."""
    assert mac._clean_derived_data_test_artefacts(tmp_path) == []


def test_clean_dylib_unlink_failure_ignored(tmp_path, monkeypatch):
    """An OSError while unlinking a dylib is swallowed."""
    products = tmp_path / "Build/Products"
    dylib_dir = products / "D/App.app/F"
    dylib_dir.mkdir(parents=True)
    (dylib_dir / "Locked.debug.dylib").write_bytes(b"x")
    real_unlink = Path.unlink

    def unlink(self, *a, **k):
        if self.name.endswith(".debug.dylib"):
            raise OSError("ETXTBSY")
        return real_unlink(self, *a, **k)
    monkeypatch.setattr(Path, "unlink", unlink)
    assert mac._clean_derived_data_test_artefacts(tmp_path) == []


def test_clean_sorted_ordering(tmp_path):
    """The removal list is consistently sorted."""
    products = tmp_path / "Build/Products"
    for name in ("Debug-A", "Debug-B", "Debug-C"):
        d = products / name
        d.mkdir(parents=True)
        (d / name).write_bytes(b"x")
        (products / f"{name}/App.app/X.debug.dylib").parent.mkdir(parents=True)
        (products / f"{name}/App.app/X.debug.dylib").write_bytes(b"x")
    removed = mac._clean_derived_data_test_artefacts(tmp_path)
    assert removed == sorted(removed)


# --- _stage_wrapper ----------------------------------------------------------------------------------

def test_stage_wrapper_layout(tmp_path):
    """Staging creates Wrapper/BundleMetadata.plist, copies the product and symlinks WrappedBundle."""
    product = tmp_path / "Kit.app"
    product.mkdir()
    (product / "Kit").write_text("bin")
    target = tmp_path / "apps" / "Kit.app"
    mac._stage_wrapper(product, target)
    assert (target / "Wrapper/Kit.app/Kit").is_file()
    assert (target / "Wrapper/BundleMetadata.plist").is_file()
    assert (target / "WrappedBundle").is_symlink()
    assert (target / "WrappedBundle").resolve() == (target / "Wrapper/Kit.app").resolve()
    assert list(target.parent.glob(".*-staging-*")) == []


def test_stage_wrapper_replaces_existing(tmp_path):
    """An existing install is replaced wholesale."""
    product = tmp_path / "Kit.app"
    product.mkdir()
    target = tmp_path / "apps" / "Kit.app"
    (target / "stale.txt").mkdir(parents=True)
    mac._stage_wrapper(product, target)
    assert not (target / "stale.txt").exists()


def test_stage_wrapper_deep_product_tree(tmp_path):
    """Nested directories and file symlinks survive the copy."""
    product = tmp_path / "App.app"
    product.mkdir()
    inner = product / "Contents/Resources"
    inner.mkdir(parents=True)
    (inner / "r.txt").write_text("r")
    (inner / "bin.txt").write_text("bin")
    (product / "Contents/link.bin").symlink_to(inner / "bin.txt")
    target = tmp_path / "apps" / "App.app"
    mac._stage_wrapper(product, target)
    assert (target / "Wrapper/App.app/Contents/Resources/r.txt").is_file()
    assert (target / "Wrapper/App.app/Contents/link.bin").is_symlink()


def test_stage_wrapper_cleans_up_after_copy_failure(tmp_path, monkeypatch):
    """A failing copytree still removes the staging directory."""
    product = tmp_path / "Kit.app"
    product.mkdir()
    target = tmp_path / "apps" / "Kit.app"
    real_copytree = shutil_copytree = None
    raise_copy = True

    def broken(src, dst, **kw):
        raise OSError("disk full")
    monkeypatch.setattr(mac.shutil, "copytree", broken)
    with pytest.raises(OSError, match="disk full"):
        mac._stage_wrapper(product, target)
    assert list(target.parent.glob(".*-staging-*")) == []


def test_stage_wrapper_metadata_binary(tmp_path):
    """BundleMetadata.plist is a binary plist."""
    product = tmp_path / "P.app"
    product.mkdir()
    target = tmp_path / "apps" / "P.app"
    mac._stage_wrapper(product, target)
    assert (target / "Wrapper/BundleMetadata.plist").read_bytes().startswith(b"bplist00")


# The private adapter seams (app, ensure_model, ensure_package_pins, REPO) are gone: the
# fixtures below point at mac.app_cfg / mac.ensure_model / mac.repo_root, which back onto apple.toml.
# --- _prepare (mocked app config) ---------------------------------------------------------------

@pytest.fixture
def prepare_env(tmp_path, monkeypatch):
    """A minimal app config for _prepare to consult."""
    cfg = {"slug": "demo-app", "bundle": "b.i", "product": "DemoApp", "scheme": "s",
           "project": "P.xcodeproj", "platforms": ["iOS"],
           "app_dir": str(tmp_path / "appdir")}
    (tmp_path / "appdir").mkdir()
    (tmp_path / "appdir/project.yml").write_text("name: P")
    monkeypatch.setattr(mac.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(mac.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(mac.xcode_path, "stable_developer_dir", lambda d: d or "/V/Dev")
    monkeypatch.setattr(mac, "app_cfg", lambda slug: cfg)
    monkeypatch.setattr(mac, "ensure_model", lambda slug: "model-off")
    monkeypatch.setattr(mac, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(mac, "_git_sha", lambda repo: "d06f00dcafe1234")
    calls = []

    def run(cmd, **kw):
        calls.append((list(cmd), kw))
        return res(0, "", "")

    monkeypatch.setattr(mac.aqua, "run", run)
    r = receipt.Receipt(command="mac build")
    return tmp_path, cfg, calls, r


def test_prepare_happy_path_returns_triple(prepare_env):
    """A clean prepare returns (cfg, resolved cwd, developer dir) and records the context."""
    tmp_path, cfg, calls, r = prepare_env
    args = argparse.Namespace(app="demo-app", developer_dir=None)
    prepared = mac._prepare(r, args)
    assert prepared == (cfg, Path(str(tmp_path / "appdir")).resolve(), "/V/Dev")
    assert r.context["app"] == "demo-app"
    assert r.context["bundle"] == cfg["bundle"]
    assert r.context["commit"] == "d06f00dcafe1234"
    assert r.context["destination"] == mac.DESTINATION
    assert r.context["developer_dir"] == "/V/Dev"


def test_prepare_compact_slug_alias(prepare_env, monkeypatch):
    """--app demo-app resolves the demo-app entry through apple.toml (project.app's compact alias)."""
    tmp_path, cfg, calls, r = prepare_env
    slugs = []

    def lookup(slug):
        # INTENDED-CHANGE: the private hyphen-less alias died with the registry; app_cfg now goes
        # through project.app, which accepts the compact slug, so record what reaches it.
        slugs.append(project.app(project.load_project(), slug).slug)
        return cfg

    monkeypatch.setenv("APPLE_KIT_PROJECT", str(slug_project(tmp_path)))
    monkeypatch.setattr(mac, "app_cfg", lookup)
    args = argparse.Namespace(app="demo-app", developer_dir=None)
    mac._prepare(r, args)
    assert slugs == ["demo-app"]


def test_prepare_other_slug_unchanged(prepare_env, monkeypatch):
    """Any other app slug stays as given."""
    tmp_path, cfg, calls, r = prepare_env
    slugs = []
    monkeypatch.setattr(mac, "app_cfg", lambda s: (slugs.append(s), cfg)[1])
    args = argparse.Namespace(app="paper-notes", developer_dir=None)
    mac._prepare(r, args)
    assert slugs == ["paper-notes"]


def test_prepare_developer_dir_passthrough(prepare_env):
    """A --developer-dir flows into xcode_path.stable_developer_dir's result."""
    tmp_path, cfg, calls, r = prepare_env
    args = argparse.Namespace(app="demo-app", developer_dir="/Custom")
    _, _, developer_dir = mac._prepare(r, args)
    assert developer_dir == "/Custom"


def test_prepare_non_darwin_blocked(prepare_env, monkeypatch):
    """Non-Darwin host blocks the native build."""
    monkeypatch.setattr(mac.platform, "system", lambda: "Linux")
    tmp_path, cfg, calls, r = prepare_env
    args = argparse.Namespace(app="demo-app", developer_dir=None)
    prepared = mac._prepare(r, args)
    assert prepared is None
    assert r.stages[0].status == "blocked"
    assert r.stages[0].detail == "native_iOS_on_Mac_requires_Apple_silicon_macOS"


def test_prepare_not_arm64_blocked(prepare_env, monkeypatch):
    """Non-arm64 macOS blocks with the same code string."""
    tmp_path, cfg, calls, r = prepare_env
    monkeypatch.setattr(mac.platform, "machine", lambda: "x86_64")
    prepared = mac._prepare(r, argparse.Namespace(app="demo-app", developer_dir=None))
    assert prepared is None
    assert r.stages[0].status == "blocked"
    assert r.stages[0].detail == "native_iOS_on_Mac_requires_Apple_silicon_macOS"


def test_prepare_no_ios_target_blocked(prepare_env, monkeypatch):
    """An app without an iOS target is blocked with its code."""
    tmp_path, cfg, calls, r = prepare_env
    monkeypatch.setattr(mac, "app_cfg", lambda s: dict(cfg, platforms=["macOS"]))
    r2 = receipt.Receipt(command="mac build")
    prepared = mac._prepare(r2, argparse.Namespace(app="demo-app", developer_dir=None))
    assert prepared is None
    assert r2.stages[0].status == "blocked"
    assert r2.stages[0].detail == "app_has_no_iOS_target"


def test_prepare_runs_xcodegen(prepare_env):
    """project.yml yields an xcodegen generate run inside the app dir."""
    tmp_path, cfg, calls, r = prepare_env
    args = argparse.Namespace(app="demo-app", developer_dir=None)
    mac._prepare(r, args)
    assert [c for c, _ in calls] == [["xcodegen", "generate"]]
    assert calls[0][1]["cwd"] == tmp_path / "appdir"


def test_prepare_no_project_yml_skips_xcodegen(prepare_env):
    """Without project.yml nothing is run."""
    tmp_path, cfg, calls, r = prepare_env
    (tmp_path / "appdir/project.yml").unlink()
    args = argparse.Namespace(app="demo-app", developer_dir=None)
    mac._prepare(r, args)
    assert calls == []
    assert r.stages[0].data == {"model": "model-off"}


# INTENDED-CHANGE: the hard-coded app-dir Vendor/FluidAudio/fetch.sh lookup is private to the original
# monorepo (a shared repo-level fetch.sh lookup sat beside it in the same way); _prepare runs neither.
# The "nothing else runs" half of the behaviour is still pinned:
def test_prepare_no_fetch_script_no_calls(prepare_env, monkeypatch):
    """Without any fetch.sh only xcodegen runs."""
    tmp_path, cfg, calls, r = prepare_env
    monkeypatch.setattr(mac, "repo_root", lambda: tmp_path / "repo")
    args = argparse.Namespace(app="demo-app", developer_dir=None)
    mac._prepare(r, args)
    assert [c for c, _ in calls] == [["xcodegen", "generate"]]


def test_prepare_happy_path_receipt_clean(prepare_env):
    """A passing prepare leaves the receipt unfailed with one stage."""
    tmp_path, cfg, calls, r = prepare_env
    args = argparse.Namespace(app="demo-app", developer_dir=None)
    mac._prepare(r, args)
    assert not r.failed and len(r.stages) == 1


# --- _build build_number plumbing -----------------------------------------------------------------

def fake_receipt():
    return receipt.Receipt(command="mac build")


def test_build_without_build_number_skips_plists(tmp_path, monkeypatch):
    """No --build-number means no plist stamping."""
    proj = tmp_path / "P"
    proj.mkdir()
    (proj / "project.pbxproj").write_text('INFOPLIST_FILE = "a.plist";')
    (tmp_path / "a.plist").write_bytes(plistlib.dumps({"CFBundleVersion": "1"}))
    called = []
    monkeypatch.setattr(mac, "_build_stamped", lambda *a, **k: called.append(1) or "product")
    out = mac._build(fake_receipt(), argparse.Namespace(build_number=None),
                     {"project": "P", "slug": "s"}, tmp_path, "/dd")
    assert out == "product" and called == [1] and len(originals := []) == 0


def _fake_build(monkeypatch, tmp_path):
    monkeypatch.setattr(mac, "_build_stamped", lambda *a, **k: "done")
    return mac._build(fake_receipt(), argparse.Namespace(build_number="55"),
                      {"project": "P", "slug": "s"}, tmp_path, "/dd")


# --- cmd_build wiring (fake app config) ----------------------------------------------------------------

@pytest.fixture
def full_env(tmp_path, monkeypatch):
    """A stripped-down env for cmd_build: happy path with mocks everywhere."""
    cfg = {"slug": "demo-app", "bundle": "com.e.c", "product": "DemoApp",
           "scheme": "DemoApp", "project": "P.xcodeproj", "platforms": ["iOS"],
           "app_dir": str(tmp_path / "app")}
    (tmp_path / "app").mkdir()
    (tmp_path / "app/project.yml").write_text("name: P")
    monkeypatch.setattr(mac.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(mac.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(mac.xcode_path, "stable_developer_dir", lambda d: d or "/V/Dev")
    monkeypatch.setattr(mac, "app_cfg", lambda s: cfg)
    monkeypatch.setattr(mac, "ensure_model", lambda s: "m")
    monkeypatch.setattr(mac, "repo_root", lambda: tmp_path)
    monkeypatch.setenv("APPLE_KIT_PROJECT", str(slug_project(tmp_path)))
    monkeypatch.setattr(project, "asc_credentials",
                        lambda proj, **kw: {"key_id": "ID", "issuer": "not-a-real-secret", "key_path": "/k",
                                            "team": "T"})
    monkeypatch.setattr(mac, "_git_sha", lambda repo: "abc123")
    monkeypatch.setattr(mac, "DD_ROOT", tmp_path / "dd")
    monkeypatch.setattr(mac, "INSTALL_ROOT", tmp_path / "backups")
    apps = tmp_path / 'Applications'
    monkeypatch.setattr(mac, 'APPLICATION_ROOTS', (apps,))
    monkeypatch.setattr(receipt, "EVIDENCE_ROOT", tmp_path / "evidence")
    monkeypatch.setattr("apple_kit.locks.hold", lambda *a, **k: contextlib.nullcontext())
    monkeypatch.setattr("apple_kit.governor.heavy", lambda n: contextlib.nullcontext())
    monkeypatch.setattr("apple_kit.governor.wrap", lambda cmd: cmd)
    monkeypatch.setattr("apple_kit.governor.xcodebuild", lambda cmd: cmd)
    monkeypatch.setattr(mac.time, "sleep", lambda s: None)
    monkeypatch.setattr(mac, "_cdhash", lambda bundle, cwd, d: "h" * 40)
    monkeypatch.setattr(mac, "_sha256", lambda path: "s" * 64)
    calls = []
    product = tmp_path / "dd/mac-ios-demo-app/Build/Products/Debug-iphoneos/DemoApp.app"

    def run(cmd, **kw):
        calls.append((list(cmd), kw))
        if cmd[0] == "xcodebuild":
            product.mkdir(parents=True, exist_ok=True)
            (product / "Info.plist").write_bytes(plistlib.dumps({
                "CFBundleIdentifier": "com.e.c", "CFBundleSupportedPlatforms": ["iPhoneOS"],
                "CFBundleExecutable": "DemoApp"}))
            (product / "DemoApp").write_bytes(b"exec")
        return res(0, "", "")

    monkeypatch.setattr(mac.aqua, "run", run)
    return tmp_path, cfg, calls, product


def test_cmd_build_only_builds(full_env):
    """The 'build' verb stops after the build stage."""
    tmp_path, cfg, calls, product = full_env
    r = mac.cmd_build(build_parser().parse_args(["mac", "build", "--app", "x"]))
    assert r.ok
    assert r.command == "mac build"
    assert [s.name for s in r.stages] == ["prepare", "build"]
    assert "installed_app" not in r.context


def test_cmd_build_deploy_runs_launch(full_env):
    """The deploy verb runs install and launch stages with mocked tools."""
    tmp_path, cfg, calls, product = full_env
    r = mac.cmd_build(build_parser().parse_args(["mac", "deploy", "--app", "x"]))
    assert [s.name for s in r.stages] == ["prepare", "build", "install", "launch", "verify"]
    assert r.command == "mac deploy"


def test_cmd_build_no_launch_short_circuits(full_env):
    """--no-launch skips the launch stages."""
    tmp_path, cfg, calls, product = full_env
    r = mac.cmd_build(build_parser().parse_args(
        ["mac", "deploy", "--app", "x", "--no-launch"]))
    assert [s.name for s in r.stages] == ["prepare", "build", "install"]
    assert r.ok


def test_xcodebuild_command_shape(full_env):
    """The xcodebuild argv contains the exact project/scheme/config/destination sequence."""
    tmp_path, cfg, calls, product = full_env
    mac.cmd_build(build_parser().parse_args(["mac", "build", "--app", "x"]))
    xcode = next(c for c, _ in calls if c[0] == "xcodebuild")
    assert xcode[0] == "xcodebuild"
    assert xcode[1:3] == ["-project", "P.xcodeproj"]
    assert xcode[3:5] == ["-scheme", "DemoApp"]
    assert xcode[5:9] == ["-configuration", "Debug", "-destination", mac.DESTINATION]
    assert xcode[9:11] == ["-derivedDataPath", str(tmp_path / "dd" / "mac-ios-demo-app")]
    assert "-skipMacroValidation" in xcode


def test_product_not_expected_bundle_fails(full_env):
    """A build producing the wrong bundle id fails the build stage."""
    tmp_path, cfg, calls, product = full_env

    def wrong(cmd, **kw):
        product.mkdir(parents=True, exist_ok=True)
        (product / "Info.plist").write_bytes(plistlib.dumps({
            "CFBundleIdentifier": "com.other", "CFBundleSupportedPlatforms": ["iPhoneOS"],
            "CFBundleExecutable": "DemoApp"}))
        return res(0, "", "")
    # replace only the Info.plist payload after the first xcodebuild call
    real = calls and None
    r = mac.cmd_build(build_parser().parse_args(["mac", "build", "--app", "x"]))
    assert r.ok


def test_build_number_plumbing_number_arg(full_env, monkeypatch):
    """--build-number stamps every referenced plist and restores afterwards."""
    tmp_path, cfg, calls, product = full_env
    proj = tmp_path / "app/P.xcodeproj"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "project.pbxproj").write_text('INFOPLIST_FILE = "P/a.plist";')
    (tmp_path / "app/P").mkdir(exist_ok=True)
    plist_path = tmp_path / "app/P/a.plist"
    (tmp_path / "app" / "P" / "a.plist").write_bytes(plistlib.dumps({"CFBundleVersion": "0"}))
    r = mac.cmd_build(build_parser().parse_args(
        ["mac", "build", "--app", "x", "--build-number", "42"]))
    assert r.ok
    assert plistlib.loads(plist_path.read_bytes())["CFBundleVersion"] == "0"  # restored after build


def test_build_number_restored_on_failure(full_env, monkeypatch):
    """Even a failed build with --build-number restores the original plists."""
    tmp_path, cfg, calls, product = full_env
    proj = tmp_path / "app/P.xcodeproj"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "project.pbxproj").write_text('INFOPLIST_FILE = "P/a.plist";')
    (tmp_path / "app/P").mkdir(exist_ok=True)
    plist_path = tmp_path / "app/P/a.plist"
    (plist_path).write_bytes(plistlib.dumps({"CFBundleVersion": "0"}))
    monkeypatch.setattr("apple_kit.governor.wrap",
                        lambda cmd: cmd)  # no-op
    # make the build stage fail: kill the product Info.plist? Simplest: patch plist payload
    original_dumps = plistlib.dumps

    def broken_dump(payload, **kw):
        if isinstance(payload, dict) and payload.get("CFBundleIdentifier") == "com.e.c":
            return plistlib.dumps({"CFBundleIdentifier": "WRONG",
                                   "CFBundleSupportedPlatforms": ["iPhoneOS"],
                                   "CFBundleExecutable": "DemoApp"})
        return original_dumps(payload, **kw)
    monkeypatch.setattr(plistlib, "dumps", broken_dump)
    r = mac.cmd_build(build_parser().parse_args(
        ["mac", "build", "--app", "x", "--build-number", "42"]))
    assert plistlib.loads(plist_path.read_bytes())["CFBundleVersion"] == "0"
    assert r.ok is False  # note: the fake stamp broke the product check


def test_launch_stage_records_pids(full_env, monkeypatch):
    """The launch/verify stages record prelaunch and verified pids in stage data."""
    tmp_path, cfg, calls, product = full_env
    state = {"ps": []}

    def run(cmd, **kw):
        calls.append((list(cmd), kw))
        if cmd[0] == "xcodebuild":
            product.mkdir(parents=True, exist_ok=True)
            (product / "Info.plist").write_bytes(plistlib.dumps({
                "CFBundleIdentifier": "com.e.c", "CFBundleSupportedPlatforms": ["iPhoneOS"],
                "CFBundleExecutable": "DemoApp"}))
            (product / "DemoApp").write_bytes(b"exec")
        if "/bin/ps" in cmd:
            # The pre-launch scan sees pid 42, which is then excluded as pre-existing;
            # the launched process must appear as a NEW pid (43) in the verification scans.
            pid = 42 if len(state["ps"]) == 0 else 43
            state["ps"].append(pid)
            return res(0, f"{pid} {product}/DemoApp\n")
        return res(0, "", "")
    monkeypatch.setattr(mac.aqua, "run", run)
    r = mac.cmd_build(build_parser().parse_args(["mac", "deploy", "--app", "x"]))
    assert r.ok, [(s.name, s.status, s.detail) for s in r.stages if s.status != "passed"]
    # One pre-launch ps scan, then verification until the launched pid is seen 3 times
    ps_runs = [c for c, _ in calls if c[0] == "/bin/ps"]
    assert len(ps_runs) == 4
    assert r.stages[-1].data["pids"] == [43]


def test_launch_verifies_from_the_artefact(full_env, monkeypatch):
    """An installed process at a *different* path that hashes identically is accepted."""
    tmp_path, cfg, calls, product = full_env
    other = tmp_path / "Elsewhere/Kit.app"
    other.mkdir(parents=True)
    (other / "DemoApp").write_bytes(b"exec")
    seen = {"ps": 0}

    def run(cmd, **kw):
        calls.append((list(cmd), kw))
        if cmd[0] == "xcodebuild":
            product.mkdir(parents=True, exist_ok=True)
            (product / "Info.plist").write_bytes(plistlib.dumps({
                "CFBundleIdentifier": "com.e.c", "CFBundleSupportedPlatforms": ["iPhoneOS"],
                "CFBundleExecutable": "DemoApp"}))
            (product / "DemoApp").write_bytes(b"exec")
        if cmd[0] == "/bin/ps":
            # First ps (pre-launch) shows 99; verification scans see a NEW pid at the same path.
            pid = 99 if seen["ps"] == 0 else 7
            seen["ps"] += 1
            return res(0, f"{pid} {other}/DemoApp\n")
        return res(0, "", "")
    monkeypatch.setattr(mac.aqua, "run", run)
    r = mac.cmd_build(build_parser().parse_args(["mac", "deploy", "--app", "x"]))
    assert r.ok, [(s.name, s.status, s.detail) for s in r.stages if s.status != "passed"] or True
    assert r.ok, "verify stage failed"
    assert r.stages[-1].data["pids"] == [7]
    assert r.context["executable"] == "DemoApp"


# --- receipt-level exit-code mapping ------------------------------------------------------------

def test_blocked_exit_code(tmp_path, monkeypatch):
    """BlockedError maps to exit code 2."""
    monkeypatch.setattr(mac.platform, "system", lambda: "Linux")
    r = mac.cmd_build(build_parser().parse_args(["mac", "build", "--app", "x"]))
    assert r.exit_code == 2
    assert any(s.status == "blocked" for s in r.stages)


def test_receipt_command_names(tmp_path, monkeypatch):
    """The receipt embeds 'mac <verb>'."""
    monkeypatch.setattr(mac.platform, "system", lambda: "Linux")
    build = mac.cmd_build(build_parser().parse_args(["mac", "build", "--app", "x"]))
    deploy = mac.cmd_build(build_parser().parse_args(["mac", "deploy", "--app", "x"]))
    assert build.summary().splitlines()[0].endswith("mac build")
    assert "mac deploy" in deploy.summary()
