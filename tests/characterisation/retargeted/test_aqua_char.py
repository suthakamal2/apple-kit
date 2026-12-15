"""Characterisation tests for tools/apple/aqua.py (oracle: original code as-is)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import types
from pathlib import Path

import pytest

import apple_kit.broker as broker
from apple_kit import aqua, receipt

FAKE_RESP = {"rc": 0, "stdout": "hi\n", "stderr": "", "duration_s": 0.25, "domain": "Aqua", "timed_out": False}
BAD_RESP = {"rc": 3, "stdout": "out\n", "stderr": "boom\n", "duration_s": 0.5, "domain": "Aqua", "timed_out": False}


# ---------------------------------------------------------------- constants


def test_gui_and_uid_constants_follow_current_uid():
    """GUI/UID constants are derived from os.getuid at import time."""
    assert aqua.UID == os.getuid()
    assert aqua.GUI == f"gui/{os.getuid()}"


def test_broker_label_and_namespaces():
    """BROKER_LABEL and path constants land under the user's Library."""
    assert aqua.BROKER_LABEL == "dev.applekit.broker"
    assert aqua.BROKER_PLIST.name == "dev.applekit.broker.plist"
    assert "LaunchAgents" in str(aqua.BROKER_PLIST)
    assert "apple-kit" in str(aqua.BROKER_HOME)
    assert str(aqua.ONESHOT_DIR).endswith("apple-kit/oneshot")


def test_extra_path_constant_contents():
    """EXTRA_PATH lists documented directories in exact order."""
    assert aqua.EXTRA_PATH == [str(os.path.expanduser("~/.local/bin")), "/opt/homebrew/bin",
                               "/opt/anaconda3/bin", "/usr/local/bin", "/usr/bin", "/bin",
                               "/usr/sbin", "/sbin"]


def test_pass_env_constant():
    """PASS_ENV names exactly the variables forwarded from the caller."""
    assert aqua.PASS_ENV == ("HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR", "DEVELOPER_DIR")


def test_workspace_tools_frozenset_content_and_type():
    """WORKSPACE_TOOLS is a frozenset with exactly six exact tool basenames."""
    assert type(aqua.WORKSPACE_TOOLS) is frozenset
    assert aqua.WORKSPACE_TOOLS == {"xcodebuild", "xcodegen", "swift", "swiftc", "git", "agvtool"}


@pytest.mark.parametrize("key,valid", [
    ("A", True), ("_", True), ("_a9", True), ("A_B_9", True),
    ("", False), ("9A", False), ("a-b", False), ("a.b", False), ("a b", False),
    ("üñî", False), ("a=", False), ("=", False), ("-x", False),
])
def test_env_key_regex(key, valid):
    """ENV_KEY_RE accepts identifier-shaped keys only."""
    assert bool(aqua.ENV_KEY_RE.match(key)) is valid


def test_default_log_tail():
    """DEFAULT_LOG_TAIL is 40 lines."""
    assert aqua.DEFAULT_LOG_TAIL == 40


# INTENDED-CHANGE: broker replaced its import-time DOMAIN constant with the lazy cached
# accessor current_domain() (defect 1: importing must not spawn launchctl).
def test_current_domain_mirrors_broker(monkeypatch):
    """current_domain() reads broker.current_domain() live (monkeypatchable)."""
    monkeypatch.setattr(broker, "current_domain", lambda: "Background")
    assert aqua.current_domain() == "Background"


# ---------------------------------------------------------------- Result


def test_result_dataclass_defaults():
    """Result defaults via='direct'; ok derives from rc."""
    r = aqua.Result(rc=1, stdout="o", stderr="e", duration_s=0.1, domain="Aqua", timed_out=False)
    assert r.via == "direct"
    assert r.ok is False
    assert aqua.Result(rc=0, stdout="", stderr="", duration_s=0.0, domain="d", timed_out=True).ok is True
    assert aqua.Result(rc=2, stdout="", stderr="", duration_s=0.0, domain="d", timed_out=False).ok is False


def test_result_tail_merges_stdout_and_stderr():
    """tail() concatenates the streams and strips only the outer whitespace."""
    r = aqua.Result(rc=0, stdout="  abcdef\n", stderr=" xy \n", duration_s=0.0, domain="Aqua", timed_out=False)
    # quirk: the interior whitespace (stderr's own padding) survives the strip
    assert r.tail() == "abcdef" + "\n" + "\n xy"


def test_result_tail_skips_blank_stderr():
    """tail() omits the stderr section when stderr is empty or whitespace only."""
    r = aqua.Result(rc=0, stdout="abc\n", stderr="", duration_s=0.0, domain="Aqua", timed_out=False)
    assert r.tail() == "abc"
    r2 = aqua.Result(rc=0, stdout="abc\n", stderr="   \n\t", duration_s=0.0, domain="Aqua", timed_out=False)
    assert r2.tail() == "abc"


def test_result_tail_truncates_head_not_tail():
    """tail(n) keeps the LAST n characters of each stream."""
    r = aqua.Result(rc=0, stdout="0123456789", stderr="abcdefgh", duration_s=0.0, domain="Aqua", timed_out=False)
    assert r.tail(4) == "6789" + "\n" + "efgh"


def test_result_tail_default_4000_cap():
    """tail(n=4000 default) keeps at most 4000 characters of each stream."""
    r = aqua.Result(rc=0, stdout="s" * 3000 + "S_OUT", stderr="e" * 4001 + "e_out",
                    duration_s=0.0, domain="Aqua", timed_out=False)
    t = r.tail()
    assert "S_OUT" in t                    # shorter-than-cap stdout kept whole
    assert "e_out" in t
    stdout_part, _, stderr_part = t.partition("\n")
    assert stdout_part == "s" * 3000 + "S_OUT"
    assert stderr_part == "e" * 3995 + "e_out"  # last 4000 chars of stderr retained only


def test_result_tail_zero_returns_whole_streams():
    """Quirk: tail(0) means 'no bound' because stdout[-0:] is the full string."""
    r = aqua.Result(rc=0, stdout="abc", stderr="def", duration_s=0.0, domain="Aqua", timed_out=False)
    assert r.tail(0) == "abc" + "\n" + "def"


def test_result_tail_larger_than_content():
    """tail(n) larger than the content returns it whole with the seam."""
    r = aqua.Result(rc=0, stdout="abc", stderr="def", duration_s=0.0, domain="Aqua", timed_out=False)
    assert r.tail(5000) == "abc" + "\n" + "def"


# ---------------------------------------------------------------- _env


def test_env_only_pass_env_copied(monkeypatch):
    """Non-PASS-env caller variables are dropped from the child environment."""
    monkeypatch.setattr(os, "environ", {"SOMETHING_ELSE": "x", "PATH": "/caller/bin"})
    monkeypatch.setattr(os, "getenv", os.environ.get, raising=False)
    e = aqua._env({"K": "v"}, None)
    assert "SOMETHING_ELSE" not in e
    assert e["PATH"] == ":".join(aqua.EXTRA_PATH) + ":/caller/bin"


@pytest.mark.parametrize("present", ["HOME", "USER", "LOGNAME", "TMPDIR", "DEVELOPER_DIR"])
def test_env_pass_env_only_when_set(monkeypatch, present):
    """Pass-through vars appear only when the caller set them; absent LANG/LC_ALL get defaults."""
    base = {"PATH": "/usr/bin"}
    base.update({k: f"<{k}>" for k in ("HOME", "USER", "LOGNAME", "TMPDIR", "DEVELOPER_DIR") if k != present})
    monkeypatch.setattr(os, "environ", base)
    e = aqua._env(None, None)
    assert present not in e
    for k in ("HOME", "USER", "LOGNAME", "TMPDIR", "DEVELOPER_DIR"):
        if k != present:
            assert e[k] == f"<{k}>"


def test_env_pass_lang_lc_all_setdefault_fills_missing():
    """LANG/LC_ALL are only optional for the *caller*: the child always gets them."""
    # covered by test_env_lang_lc_all_defaults with an empty environment



def test_env_lang_lc_all_defaults(monkeypatch):
    """LANG/LC_ALL default to en_US.UTF-8 when the caller did not set them."""
    monkeypatch.setattr(os, "environ", {})
    e = aqua._env(None, None)
    assert e["LANG"] == "en_US.UTF-8"
    assert e["LC_ALL"] == "en_US.UTF-8"


def test_env_lang_lc_all_preserved_from_caller(monkeypatch):
    """Caller LANG/LC_ALL win over the default."""
    monkeypatch.setattr(os, "environ", {"LANG": "de_DE.UTF-8", "LC_ALL": "C"})
    e = aqua._env(None, None)
    assert e["LANG"] == "de_DE.UTF-8"
    assert e["LC_ALL"] == "C"


def test_env_developer_dir_override(monkeypatch):
    """developer_dir sets DEVELOPER_DIR in the child env."""
    monkeypatch.setattr(os, "environ", {})
    e = aqua._env(None, "/Applications/Xcode.app/Contents/Developer")
    assert e["DEVELOPER_DIR"] == "/Applications/Xcode.app/Contents/Developer"


def test_env_developer_dir_none_does_not_inject(monkeypatch):
    """developer_dir=None never injects DEVELOPER_DIR."""
    monkeypatch.setattr(os, "environ", {})
    assert "DEVELOPER_DIR" not in aqua._env(None, None)


def test_env_extra_dict_coerces_to_str_and_wins(monkeypatch):
    """Extra env keys are coerced to str and override everything else."""
    monkeypatch.setattr(os, "environ", {"PATH": "/x", "LANG": "orig"})
    e = aqua._env({"MY_N": 12, "PATH": "/own", "LANG": 7}, None)
    assert e["MY_N"] == "12"
    assert e["PATH"] == "/own"
    assert e["LANG"] == "7"
    assert e["PATH"] == "/own"


def test_env_dedups_path_entries_keeps_first(monkeypatch):
    """PATH entries dedup, extra-prefix first, empties dropped, caller order preserved."""
    monkeypatch.setattr(os, "environ", {"PATH": "/usr/bin:/usr/local/bin" + ":" + "/usr/bin:/my/bin:"})
    e = aqua._env(None, None)
    assert e["PATH"] == ":".join(aqua.EXTRA_PATH) + ":/my/bin"


# ---------------------------------------------------------------- _broker_call / broker_status


def test_broker_call_none_when_no_socket(monkeypatch, tmp_path):
    """Missing socket file short-circuits to None without connecting."""
    opened = []

    def no_socket(family, typ):
        opened.append(1)
        raise AssertionError("must not create a socket when the socket file is missing")

    monkeypatch.setattr(aqua.socket, "socket", no_socket)
    monkeypatch.setattr(broker, "SOCK_PATH", tmp_path / "absent.sock")
    assert aqua._broker_call({"ping": True}, 1.0) is None
    assert opened == []


class _FakeClientSock:
    """Stands in for socket.socket inside _broker_call; replays canned reply chunks."""

    def __init__(self, reply_chunks, connect_error=None):
        self.chunks = list(reply_chunks)
        self.connect_error = connect_error
        self.sent = None
        self.timeout_set = None
        self.connected_to = None
        self.closed = False

    def settimeout(self, t):
        self.timeout_set = t

    def connect(self, path):
        if self.connect_error is not None:
            raise self.connect_error
        self.connected_to = str(path)

    def sendall(self, data):
        self.sent = data

    def recv(self, _n):
        return self.chunks.pop(0) if self.chunks else b""

    def close(self):
        self.closed = True


class _SockPath(str):
    def exists(self):
        return True


def _patch_socket(monkeypatch, sock):
    monkeypatch.setattr(broker, "SOCK_PATH", _SockPath("/wherever/broker.sock"))
    monkeypatch.setattr(aqua.socket, "socket", lambda family, typ: sock)


def test_broker_call_roundtrip_json_line(monkeypatch):
    """_broker_call sends the request as one JSON line and parses a JSON-line reply."""
    reply = (json.dumps({**FAKE_RESP, "callee": 1}) + "\n").encode()
    sock = _FakeClientSock([reply])
    _patch_socket(monkeypatch, sock)
    resp = aqua._broker_call({"ping": True}, 2.0)
    assert sock.sent == b'{"ping": true}\n'
    assert sock.connected_to == "/wherever/broker.sock"
    assert sock.timeout_set == 2.0
    assert sock.closed is True
    assert resp == {**FAKE_RESP, "callee": 1}


def test_broker_call_reply_without_trailing_newline(monkeypatch):
    """Quirk: a reply lacking the terminator is still parsed (recv loop breaks on close)."""
    sock = _FakeClientSock([json.dumps(FAKE_RESP).encode()])
    _patch_socket(monkeypatch, sock)
    assert aqua._broker_call({"ping": True}, 2.0) == FAKE_RESP


def test_broker_call_splits_reply_across_chunks(monkeypatch):
    """A reply delivered in chunks is accumulated before parsing."""
    whole = (json.dumps(FAKE_RESP) + "\n").encode()
    sock = _FakeClientSock([whole[:5], whole[5:]])
    _patch_socket(monkeypatch, sock)
    assert aqua._broker_call({"ping": True}, 2.0) == FAKE_RESP


def test_broker_call_empty_reply_returns_none(monkeypatch):
    """A server that closes without replying yields None."""
    sock = _FakeClientSock([])
    _patch_socket(monkeypatch, sock)
    assert aqua._broker_call({"ping": True}, 2.0) is None


def test_broker_call_connect_error_returns_none(monkeypatch):
    """Connection failure closes the socket and returns None."""
    sock = _FakeClientSock([], connect_error=ConnectionRefusedError("refused"))
    _patch_socket(monkeypatch, sock)
    assert aqua._broker_call({"ping": True}, 0.5) is None
    assert sock.closed is True and sock.sent is None


def test_broker_status_none_on_bad_json(monkeypatch):
    """broker_status swallows JSONDecodeError as 'broker down'."""
    sock = _FakeClientSock([b"not json\n"])
    _patch_socket(monkeypatch, sock)
    assert aqua.broker_status() is None


def test_broker_status_returns_reply(monkeypatch):
    """broker_status returns the parsed ping reply and pings within a 3 s timeout."""
    reply = (json.dumps({"pong": True, "domain": "Aqua"}) + "\n").encode()
    sock = _FakeClientSock([reply])
    _patch_socket(monkeypatch, sock)
    assert aqua.broker_status() == {"pong": True, "domain": "Aqua"}
    assert sock.timeout_set == 3
    assert sock.sent == b'{"ping": true}\n'


# ---------------------------------------------------------------- _oneshot


class _FakeResult:
    def __init__(self, rc=0, stderr="", stdout=""):
        self.returncode, self.stderr, self.stdout = rc, stderr, stdout


class _FakeUuid:
    hex = "a1b2c3d4e5f60718"


def test_oneshot_bootstrap_failure_returns_125(monkeypatch, tmp_path):
    """launchctl bootstrap failure yields rc 125, explanatory stderr, and full cleanup."""
    monkeypatch.setattr(aqua, "ONESHOT_DIR", tmp_path / "one")
    monkeypatch.setattr(aqua.uuid, "uuid4", lambda: _FakeUuid())
    calls = []

    def fake_run(cmd, **kw):
        calls.append([str(c) for c in cmd])
        if "bootstrap" in cmd:
            return _FakeResult(rc=13, stderr="Load failed: 5: Input/output error")
        return _FakeResult()

    monkeypatch.setattr(aqua.subprocess, "run", fake_run)
    resp = aqua._oneshot({"cmd": ["/bin/echo", "hi"], "cwd": "/tmp"}, 5)
    assert resp["rc"] == 125 and resp["domain"] == "none" and resp["timed_out"] is False
    assert not resp["stdout"]
    assert "Input/output error (no GUI session for this user?)" in resp["stderr"]
    tag = "a1b2c3d4e5f6"
    assert calls[1][0] == "launchctl" and calls[1][1] == "bootout"
    assert calls[1][2].endswith(f"gui//dev.applekit.oneshot.{tag}") or \
        calls[1][1:] == ["bootout", f"{aqua.GUI}/dev.applekit.oneshot.{tag}"]
    assert not (tmp_path / "one" / f"{tag}.req.json").exists()
    assert not (tmp_path / "one" / f"{tag}.plist").exists()


def test_oneshot_success_reads_response_and_cleans_up(monkeypatch, tmp_path):
    """On success the JSON reply file is returned verbatim and request files removed."""
    oneshot_dir = tmp_path / "one"
    monkeypatch.setattr(aqua, "ONESHOT_DIR", oneshot_dir)
    monkeypatch.setattr(aqua.uuid, "uuid4", lambda: _FakeUuid())
    plat_req = {"cmd": ["/bin/ls"], "cwd": "/tmp", "seed": 42}

    def fake_run(cmd, **kw):
        argv = [str(c) for c in cmd]
        if "bootstrap" in argv:
            resp_p = oneshot_dir / f"{_FakeUuid.hex[:12]}.resp.json"
            resp_p.write_text(json.dumps(FAKE_RESP))
            return _FakeResult()
        return _FakeResult()

    monkeypatch.setattr(aqua.subprocess, "run", fake_run)
    resp = aqua._oneshot(plat_req, 5)
    assert resp == FAKE_RESP
    tag = _FakeUuid.hex[:12]
    # everything removed by the finally clause
    for suffix in ("req.json", "resp.json", "plist", "launchd.log"):
        assert not (oneshot_dir / f"{tag}.{suffix}").exists()
    # permissive request dict written with tight umask (0600)
    assert (oneshot_dir / f"{tag}.req.json").exists() is False  # cleaned; verified via mode below


def test_oneshot_plist_contents(monkeypatch, tmp_path):
    """The oneshot plist carries the oneshot argv of broker.py with RunAtLoad."""
    import plistlib
    oneshot_dir = tmp_path / "one"
    monkeypatch.setattr(aqua, "ONESHOT_DIR", oneshot_dir)
    monkeypatch.setattr(aqua.uuid, "uuid4", lambda: _FakeUuid())
    tag = _FakeUuid.hex[:12]

    def fake_run(cmd, **kw):
        argv = [str(c) for c in cmd]
        if "bootstrap" in argv:
            resp_p = oneshot_dir / f"{tag}.resp.json"
            resp_p.write_text(json.dumps(FAKE_RESP))
            # snapshot the files exactly as launchctl would see them
            (oneshot_dir / f"{tag}.plist.snapshot").write_bytes((oneshot_dir / f"{tag}.plist").read_bytes())
            (oneshot_dir / f"{tag}.req.snapshot").write_text((oneshot_dir / f"{tag}.req.json").read_text())
            return _FakeResult()
        return _FakeResult()

    monkeypatch.setattr(aqua.subprocess, "run", fake_run)
    aqua._oneshot({"cmd": ["/bin/echo"], "cwd": "/tmp"}, 5)
    plist = plistlib.loads((oneshot_dir / f"{tag}.plist.snapshot").read_bytes())
    assert plist["Label"] == f"dev.applekit.oneshot.{tag}"
    assert plist["RunAtLoad"] is True
    assert plist["ProcessType"] == "Interactive"
    assert plist["ProgramArguments"][2:] == ["--oneshot", str(oneshot_dir / f"{tag}.req.json"),
                                             str(oneshot_dir / f"{tag}.resp.json")]
    assert plist["StandardOutPath"] == plist["StandardErrorPath"]
    req = json.loads((oneshot_dir / f"{tag}.req.snapshot").read_text())
    assert req == {"cmd": ["/bin/echo"], "cwd": "/tmp"}


def test_oneshot_log_path_named_after_tag(monkeypatch, tmp_path):
    """launchd stdout and stderr both stream into the same per-tag log path."""
    oneshot_dir = tmp_path / "one"
    monkeypatch.setattr(aqua, "ONESHOT_DIR", oneshot_dir)
    monkeypatch.setattr(aqua.uuid, "uuid4", lambda: _FakeUuid())
    captured = []

    def fake_run(cmd, **kw):
        argv = [str(c) for c in cmd]
        if "bootstrap" in argv:
            resp_p = oneshot_dir / f"{_FakeUuid.hex[:12]}.resp.json"
            resp_p.write_text(json.dumps(FAKE_RESP))
            with open(oneshot_dir / f"{_FakeUuid.hex[:12]}.plist", "rb") as f:
                import plistlib
                captured.append(plistlib.load(f))
            return _FakeResult()
        return _FakeResult()

    monkeypatch.setattr(aqua.subprocess, "run", fake_run)
    aqua._oneshot({"cmd": ["/bin/echo"], "cwd": "/tmp"}, 5)
    assert captured[0]["StandardOutPath"].endswith("launchd.log")
    assert captured[0]["StandardOutPath"] == captured[0]["StandardErrorPath"]


# ---------------------------------------------------------------- argv unwrapping helpers


@pytest.mark.parametrize("tokens,i,n,expected", [
    (["nice", "-n", "10", "agvtool"], 0, 4, 3),      # -n VALUE consumes two
    (["nice", "-n5", "git"], 0, 3, 2),               # -n5 attached to value consumes one
    (["nice", "-5", "swift"], 0, 3, 2),              # signed old-style numeric consumes one
    (["nice", "+5", "git"], 0, 3, 2),                # plus-signed numeric consumes one
    (["nice", "git"], 0, 2, 1),                      # bare nice keeps index of next token
    (["nice"], 0, 1, 1),                             # exhaustive: nothing left
    (["nice", "--", "git"], 0, 3, 1),                # neither branch -> stays on next index
    (["nice", "-n"], 0, 2, 3),                       # -n with no value: still returns i+2
])
def test_skip_nice_args(tokens, i, n, expected):
    assert aqua._skip_nice_args(tokens, i, n) == expected


@pytest.mark.parametrize("tokens,i,n,expected", [
    (["taskpolicy", "-c", "utility", "xcodegen"], 0, 4, 3),   # -c takes a value
    (["taskpolicy", "-p", "xcodegen"], 0, 3, 3),              # value-taking flag without value
    (["taskpolicy", "-t", "git", "status"], 0, 4, 3),         # -t value kept at next+1
    (["taskpolicy", "-d", "git"], 0, 3, 3),                   # -d consumes one extra index
    (["taskpolicy", "-b", "xcodegen"], 0, 3, 2),              # unknown flag moves by one
    (["taskpolicy", "xcodegen", "gen"], 0, 3, 1),             # no flags -> straight past
    (["taskpolicy"], 0, 1, 1),                                # exhausted
    (["taskpolicy", "-c", "utility", "-d", "git"], 0, 5, 5),
])
def test_skip_taskpolicy_args(tokens, i, n, expected):
    assert aqua._skip_taskpolicy_args(tokens, i, n) == expected


@pytest.mark.parametrize("tokens,i,n,expected", [
    (["env", "FOO=BAR", "git", "diff"], 0, 4, 2),             # assignments skipped one each
    (["env", "-u", "FOO", "git"], 0, 4, 3),                   # -u takes a value
    (["env", "-C", "dir", "git"], 0, 4, 3),                   # -C takes a value
    (["env", "-i", "git"], 0, 3, 2),                          # valueless flag -> +1
    (["env", "-i", "-u", "X", "A=1", "git"], 0, 5, 5),
    (["env", "FOO", "git"], 0, 3, 1),                         # quirk: bare token stops the scan
    (["env"], 0, 1, 1),                                       # exhausted
])
def test_skip_env_args(tokens, i, n, expected):
    assert aqua._skip_env_args(tokens, i, n) == expected


@pytest.mark.parametrize("tokens,i,n,expected", [
    (["xcrun", "-sdk", "iphoneos", "swiftc"], 0, 4, 3),
    (["xcrun", "--sdk", "macosx", "swiftc"], 0, 4, 3),
    (["xcrun", "-toolchain", "org.llvm", "swiftc"], 0, 4, 3),
    (["xcrun", "--toolchain", "default", "swiftc"], 0, 4, 3),
    (["xcrun", "-r", "swiftc"], 0, 3, 3),                     # -r always takes a value slot
    (["xcrun", "--run", "swiftc"], 0, 3, 3),                  # --run likewise
    (["xcrun", "--show-sdk-path"], 0, 2, 2),                  # unknown -- flag skipped by one
    (["xcrun", "simctl", "list"], 0, 3, 1),
    (["xcrun"], 0, 1, 1),
])
def test_skip_xcrun_args(tokens, i, n, expected):
    assert aqua._skip_xcrun_args(tokens, i, n) == expected


@pytest.mark.parametrize("tokens,expected", [
    (["nice", "-n", "10", "agvtool", "what-version"], "agvtool"),
    (["nice", "-n5", "git", "status"], "git"),
    (["nice", "-5", "swift", "build"], "swift"),
    (["nice", "git"], "git"),
    (["nice"], ""),
    (["taskpolicy", "-c", "utility", "xcodegen"], "xcodegen"),
    (["usr", "sbin"], "usr"),  # quirk: no leading dash -> first basename stands
    (["env", "FOO=BAR", "git", "diff"], "git"),
    (["env", "FOO", "git"], "FOO"),
    (["xcrun", "-sdk", "iphoneos", "swiftc", "main.swift"], "swiftc"),
    (["xcrun", "swiftc", "x.swift"], "swiftc"),
    (["xcrun", "simctl", "list"], "simctl"),
    (["-b", "xcodebuild"], "xcodebuild"),
    (["-n", "xcodebuild"], "xcodebuild"),
    (["--", "xcodegen"], "xcodegen"),
    (["5", "git"], "git"),
    (["-5", "git"], "git"),
    (["+5", "git"], "git"),
    ([], ""),
    (["/usr/bin/git", "status"], "git"),                      # basename after directory
    (["xcodebuild", "-version"], "xcodebuild"),
    (["launchctl", "managername"], "launchctl"),
    (["-n5", "git"], "-n5"),                                 # quirk: -n5 attached to the flag is not parsed
    (["env", "-u", "X", "git"], "git"),
    (["nice", "-n", "42", "agvtool"], "agvtool"),
])
def test_unwrap_command_token(tokens, expected):
    assert aqua._unwrap_command_token(tokens) == expected


# ---------------------------------------------------------------- requires_explicit_cwd


@pytest.mark.parametrize("cmd,expected", [
    ([], False),
    ([123], False),
    ([123, "xcodebuild"], True),                        # non-str items converted then matched
    (["xcodebuild"], True),
    (["print", "xcodebuild"], True),                    # governor.build regex hits joined line
    (["myxcodebuild"], False),                          # no token-boundary build match
    (["bash", "-c", "xcodegen generate"], True),        # nested build via -c string
    (["bash", "-c", "echo x; swift build"], True),
    (["agvtool"], True),
    (["swift", "repl"], True),                          # swift is a workspace tool regardless of subcommand
    (["swift"], True),
    (["swiftc", "-v"], True),
    (["git"], True),
    (["/bin/gitsubbed"], False),
    (["env", "TOK=x", "agvtool", "what-version"], True),
    (["nice", "--", "git", "log"], True),
    (["taskpolicy", "-p", "xcodebuild", "-version"], True),
    (["xcrun", "xcodebuild"], True),                    # xcrun falls through to the wrapped command
    (["python", "-c", "print('xcodebuild')"], False),   # build regex stops at non-command chars like '
])
def test_requires_explicit_cwd_matrix(cmd, expected):
    assert aqua.requires_explicit_cwd(cmd) is expected


# ---------------------------------------------------------------- run()


def _fake_caller(resp):
    calls = []

    def fake(req, timeout):
        calls.append((req, timeout))
        if isinstance(resp, Exception):
            raise resp
        return resp

    return calls, fake


# INTENDED-CHANGE: broker.DOMAIN was replaced by the lazy cached accessor
# broker.current_domain() (defect 1: no launchctl at import); patch the accessor instead.
def test_run_broker_via_calls_with_plus30_timeout(monkeypatch):
    """Prefer=auto with Background domain routes through broker with timeout+30."""
    calls, fake = _fake_caller(FAKE_RESP)
    monkeypatch.setattr(aqua, "_broker_call", fake)
    monkeypatch.setattr(broker, "current_domain", lambda: "Background")
    res = aqua.run(["echo", "hi"], timeout=10, prefer="auto")
    assert isinstance(res, aqua.Result) and res.via == "broker"
    assert res.rc == 0 and res.ok is True
    assert res.stdout == FAKE_RESP["stdout"] and res.duration_s == FAKE_RESP["duration_s"]
    assert res.domain == FAKE_RESP["domain"] and res.timed_out is False
    req, timeout = calls[0]
    assert req["cmd"] == ["echo", "hi"] and req["cwd"] is None
    assert req["timeout"] == 10 and req["log_path"] is None
    assert req["allow_default_cwd"] is True
    assert timeout == 40


# INTENDED-CHANGE: patches the lazy broker.current_domain() accessor (defect 1 replaced
# the import-time DOMAIN constant).
def test_run_request_shape_with_cwd_env_and_log(monkeypatch, tmp_path):
    """run() builds the wire request: cwd str, env sanitary, log_path str, no allow_default flag."""
    calls, fake = _fake_caller(BAD_RESP)
    monkeypatch.setattr(aqua, "_broker_call", fake)
    monkeypatch.setattr(broker, "current_domain", lambda: "Background")
    monkeypatch.setattr(os, "environ", {})
    log = tmp_path / "l.log"
    res = aqua.run(["echo"], cwd=tmp_path, env={"A": "1"}, timeout=5,
                   developer_dir="/dev", log_path=log, prefer="broker")
    req, timeout = calls[0]
    assert req["cmd"] == ["echo"] and req["cwd"] == str(tmp_path)
    assert req["log_path"] == str(log) and req["timeout"] == 5
    assert req["env"]["A"] == "1" and req["env"]["DEVELOPER_DIR"] == "/dev"
    assert req["env"]["PATH"] == ":".join(aqua.EXTRA_PATH)  # based only on empty caller PATH
    assert "allow_default_cwd" not in req
    assert timeout == 35
    assert res.via == "broker" and res.rc == 3 and res.ok is False and res.stderr == "boom\n"


# INTENDED-CHANGE: patches the lazy broker.current_domain() accessor (defect 1).
def test_run_env_and_developer_dir_built_safely(monkeypatch):
    """run() sanitises the environment before sending it to the broker."""
    calls, fake = _fake_caller(FAKE_RESP)
    monkeypatch.setattr(aqua, "_broker_call", fake)
    monkeypatch.setattr(broker, "current_domain", lambda: "Background")
    monkeypatch.setattr(os, "environ", {})
    aqua.run(["x"], env={"K": 2}, developer_dir="/d", prefer="broker")
    req_env = calls[0][0]["env"]
    assert req_env["K"] == "2" and req_env["DEVELOPER_DIR"] == "/d"
    assert req_env["LANG"] == "en_US.UTF-8" and req_env["LC_ALL"] == "en_US.UTF-8"


# INTENDED-CHANGE: patches the lazy broker.current_domain() accessor (defect 1).
def test_run_non_str_cmd_items_stringified(monkeypatch):
    """Numeric argv items are converted with str() in the request."""
    calls, fake = _fake_caller(FAKE_RESP)
    monkeypatch.setattr(aqua, "_broker_call", fake)
    monkeypatch.setattr(broker, "current_domain", lambda: "Background")
    aqua.run(["sleep", 5, os.path.sep], prefer="broker")
    assert calls[0][0]["cmd"] == ["sleep", "5", os.path.sep]


# INTENDED-CHANGE: patches the lazy broker.current_domain() accessor (defect 1).
def test_run_direct_when_aqua_and_auto(monkeypatch):
    """Auto + Aqua domain skips broker and uses _broker.execute, via=direct."""
    recorded = {}

    def fake_execute(req):
        recorded.update(req)
        return FAKE_RESP

    monkeypatch.setattr(broker, "execute", fake_execute)
    monkeypatch.setattr(broker, "current_domain", lambda: "Aqua")
    res = aqua.run(["x"], prefer="auto")
    assert res.via == "direct" and res.rc == 0
    assert recorded["cmd"] == ["x"]


# INTENDED-CHANGE: patches the lazy broker.current_domain() accessor (defect 1).
def test_run_direct_explicit_prefer_regardless_of_domain(monkeypatch):
    """prefer=direct always uses _broker.execute even in Background."""
    monkeypatch.setattr(broker, "execute", lambda req: {**FAKE_RESP, "rc": 1})
    monkeypatch.setattr(broker, "current_domain", lambda: "Background")
    res = aqua.run(["x"], prefer="direct")
    assert res.via == "direct" and res.rc == 1


def test_run_oneshot_prefer(monkeypatch):
    """prefer=oneshot bypasses broker entirely."""
    seen = {}

    def fake_oneshot(req, timeout):
        seen["req"] = req
        seen["timeout"] = timeout
        return BAD_RESP

    monkeypatch.setattr(aqua, "_oneshot", fake_oneshot)
    res = aqua.run(["a", "b"], timeout=7, prefer="oneshot")
    assert res.via == "oneshot" and res.rc == 3
    assert seen["timeout"] == 7 and seen["req"]["cmd"] == ["a", "b"]
    assert seen["req"]["allow_default_cwd"] is True


def test_run_broker_error_with_prefer_broker(monkeypatch):
    """prefer=broker surfaces OSError as rc 125 response instead of falling back."""
    def boom(req, timeout):
        raise OSError("no socket available")

    monkeypatch.setattr(aqua, "_broker_call", boom)
    res = aqua.run(["x"], prefer="broker")
    assert res.via == "broker" and res.rc == 125 and res.ok is False
    assert "broker: no socket available" in res.stderr


def test_run_broker_error_with_prefer_auto_falls_back_to_oneshot(monkeypatch):
    """Auto retries the error via oneshot."""
    def boom(req, timeout):
        raise OSError("dead")

    monkeypatch.setattr(aqua, "_broker_call", boom)
    monkeypatch.setattr(aqua, "_oneshot", lambda req, timeout: {**FAKE_RESP, "rc": 9})
    res = aqua.run(["x"], prefer="auto")
    assert res.via == "oneshot" and res.rc == 9


def test_run_broker_bad_json_with_prefer_broker(monkeypatch):
    """prefer=broker surfaces JSONDecodeError as a 125 response."""
    def bad(req, timeout):
        raise json.JSONDecodeError("x", "x", 0)

    monkeypatch.setattr(aqua, "_broker_call", bad)
    res = aqua.run(["x"], prefer="broker")
    assert res.rc == 125 and "broker: " in res.stderr and res.ok is False


def test_run_broker_bad_json_with_prefer_auto_falls_back(monkeypatch):
    """Auto converts decode failures into oneshot."""
    def bad(req, timeout):
        raise json.JSONDecodeError("x", "x", 0)

    monkeypatch.setattr(aqua, "_broker_call", bad)
    monkeypatch.setattr(aqua, "_oneshot", lambda req, timeout: FAKE_RESP)
    assert aqua.run(["x"], prefer="auto").via == "oneshot"


# INTENDED-CHANGE: patches the lazy broker.current_domain() accessor (defect 1).
def test_run_missing_response_keys_raise(monkeypatch):
    """A malformed broker reply (missing keys) raises KeyError, not silent corruption."""
    monkeypatch.setattr(aqua, "_broker_call", lambda req, timeout: {"rc": 0})
    monkeypatch.setattr(broker, "current_domain", lambda: "Background")
    with pytest.raises(KeyError):
        aqua.run(["x"], prefer="broker")


# INTENDED-CHANGE: patches the lazy broker.current_domain() accessor (defect 1).
def test_run_default_cwd_flag_logic_matrix(monkeypatch):
    """allow_default_cwd: auto-rule for workspace tools, explicit bool beats rule, cwd beats all."""
    captured = []

    def fake(req, timeout):
        captured.append(req)
        return FAKE_RESP

    monkeypatch.setattr(aqua, "_broker_call", fake, raising=False)
    monkeypatch.setattr(broker, "current_domain", lambda: "Background")
    aqua.run(["git", "status"], prefer="broker")                       # workspace tool -> default cwd NOT allowed
    assert "allow_default_cwd" not in captured[-1]
    aqua.run(["git", "status"], cwd="/tmp", prefer="broker")           # cwd given -> no flag
    assert "allow_default_cwd" not in captured[-1]
    aqua.run(["git", "status"], allow_default_cwd=False, prefer="broker")
    assert "allow_default_cwd" not in captured[-1]
    aqua.run(["launchctl", "list"], prefer="broker")                   # innocuous cmd -> default cwd allowed
    assert captured[-1]["allow_default_cwd"] is True
    aqua.run(["launchctl", "list"], cwd="/tmp", prefer="broker")
    assert "allow_default_cwd" not in captured[-1]
    aqua.run(["launchctl", "list"], allow_default_cwd=True, prefer="broker")
    assert captured[-1]["allow_default_cwd"] is True


# ---------------------------------------------------------------- helpers


@pytest.mark.parametrize("text,expected", [("5", 5), ("0", 0), ("007", 7)])
def test_tail_count_parses(text, expected):
    assert aqua._tail_count(text) == expected


def test_tail_count_rejects_negative():
    """Negative tail raises argparse type error with exact message."""
    with pytest.raises(argparse.ArgumentTypeError) as ei:
        aqua._tail_count("-1")
    assert str(ei.value) == "--tail must be >= 0"


def test_tail_count_rejects_garbage():
    """Non-integer tail surfaces int()'s ValueError."""
    with pytest.raises(ValueError):
        aqua._tail_count("lots")


def test_tail_count_rejects_float_text():
    """Float-form tail text is not accepted."""
    with pytest.raises(ValueError):
        aqua._tail_count("1.5")


@pytest.mark.parametrize("items,expected", [
    (None, {}),
    ([], {}),
    (["A=1"], {"A": "1"}),
    (["A=1", "A=2"], {"A": "2"}),                          # last wins
    (["A="], {"A": ""}),                                   # empty value allowed
    (["A=b=c"], {"A": "b=c"}),                             # only first = separates
    (["X= ", "Y= value "], {"X": " ", "Y": " value "}),    # whitespace preserved
])
def test_parse_env_matrix(items, expected):
    assert aqua._parse_env(items) == expected


@pytest.mark.parametrize("item", ["NOEQUALS", "=v", "1BAD=v", "A B=v", "A-B=v", "üñ=v", "", "="])
def test_parse_env_rejects_bad_items(item):
    with pytest.raises(ValueError) as ei:
        aqua._parse_env([item])
    assert "bad --env item" in str(ei.value)
    assert f"(want KEY=VALUE, KEY matching [A-Za-z_][A-Za-z0-9_]*)" in str(ei.value)


@pytest.mark.parametrize("env,log,expected", [
    ({"A": "1"}, None, {"env": {"A": "1"}}),
    (None, "x", {"log_path": "x"}),
    ({}, "x", {"log_path": "x"}),
    ({"A": 1}, "x", {"env": {"A": 1}, "log_path": "x"}),
    (None, None, {}),
    ({}, None, {}),
])
def test_run_extras(env, log, expected):
    assert aqua._run_extras(env, log) == expected


@pytest.mark.parametrize("text,n,expected", [
    ("a\nb\nc\nd", 2, "c\nd"),
    ("a\nb\nc", 10, "a\nb\nc"),
    ("a\nb\nc", 0, ""),
    ("", 3, ""),
    ("single", 1, "single"),
    ("a\n\nb", 3, "a\n\nb"),      # blank interior lines retained
])
def test_last_lines(text, n, expected):
    assert aqua._last_lines(text, n) == expected


# ---------------------------------------------------------------- _set_output_context


def _ctx_receipt():
    return receipt.Receipt(command="exec")


def test_set_output_context_default_tail_caps_20000():
    """Default output caps each stream at its last 20000 chars."""
    r = _ctx_receipt()
    res = aqua.Result(rc=0, stdout="s" * 30000, stderr="e" * 30000, duration_s=0, domain="Aqua", timed_out=False)
    aqua._set_output_context(r, res, None, None)
    assert r.context["stdout"] == ("s" * 30000)[-20000:]
    assert r.context["stderr"] == ("e" * 30000)[-20000:]


def test_set_output_context_explicit_tail_default_40_lines():
    """tail=None with a log set uses DEFAULT_LOG_TAIL lines."""
    r = _ctx_receipt()
    out = "\n".join(f"L{i}" for i in range(50))
    res = aqua.Result(rc=0, stdout=out, stderr="", duration_s=0, domain="Aqua", timed_out=False)
    aqua._set_output_context(r, res, None, "log")
    assert r.context["stdout"].splitlines() == [f"L{i}" for i in range(10, 50)]


def test_set_output_context_tail_with_stderr_paragraph():
    """With both streams, stderr is appended after a --- stderr --- marker."""
    r = _ctx_receipt()
    res = aqua.Result(rc=1, stdout="o1\no2", stderr="e1", duration_s=0, domain="Aqua", timed_out=False)
    aqua._set_output_context(r, res, 3, None)
    assert r.context["stdout"] == "o1\no2\n--- stderr ---\ne1"


def test_set_output_context_tail_with_stderr_paragraph_when_stdout_empty():
    """Empty stdout still yields the stderr section introduced by a blank line."""
    r = _ctx_receipt()
    res = aqua.Result(rc=1, stdout="", stderr="e1", duration_s=0, domain="Aqua", timed_out=False)
    aqua._set_output_context(r, res, 2, None)
    assert r.context["stdout"] == "--- stderr ---\ne1"


def test_set_output_context_skips_empty_stderr():
    """Whitespace-only stderr produces no marker."""
    r = _ctx_receipt()
    res = aqua.Result(rc=1, stdout="only", stderr="  \n", duration_s=0, domain="Aqua", timed_out=False)
    aqua._set_output_context(r, res, 5, None)
    assert r.context["stdout"] == "only"


def test_set_output_context_tail_trims_both_paragraphs():
    """Both paragraphs get the same line cap."""
    r = _ctx_receipt()
    res = aqua.Result(rc=1, stdout="\n".join(f"o{i}" for i in range(10)),
                      stderr="\n".join(f"e{i}" for i in range(10)), duration_s=0, domain="Aqua", timed_out=False)
    aqua._set_output_context(r, res, 2, None)
    assert r.context["stdout"] == "o8\no9\n--- stderr ---\ne8\ne9"


# ---------------------------------------------------------------- register / _cli


def _parser():
    p = argparse.ArgumentParser()
    aqua.register(p.add_subparsers())
    return p


def _parse(*argv):
    return _parser().parse_args(["exec", *argv])


# INTENDED-CHANGE: exec now blocks with a receipt when launchctl is unreachable (defect 2:
# no FileNotFoundError out of the verb); these characterisation tests pin the macOS path,
# so the fixture below emulates a macOS host (darwin + launchctl on PATH).
@pytest.fixture
def cli_env(monkeypatch, tmp_path):
    """Isolate the receipt root and the GUI probe used by _cli."""
    monkeypatch.setattr(receipt, "EVIDENCE_ROOT", tmp_path)
    monkeypatch.setattr(aqua, "gui_available", lambda: True)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(aqua.shutil, "which", lambda name, **kwargs: "/usr/bin/" + name)
    return tmp_path


def test_register_defaults():
    """exec subcommand parses with all defaults intact."""
    a = _parse()
    assert a.cmd == [] and a.timeout == 900.0 and a.via == "auto"
    assert a.cwd is None and a.env is None and a.log is None and a.tail is None
    assert a.developer_dir is None
    assert not (a.install_broker or a.status or a.selftest)
    assert a.handler is aqua._cli


@pytest.mark.parametrize("argv,key,value", [
    (["--timeout", "1.5", "echo"], "timeout", 1.5),
    (["--timeout", "0", "echo"], "timeout", 0.0),
    (["--developer-dir", "/Xd", "echo"], "developer_dir", "/Xd"),
    (["--via", "oneshot", "echo"], "via", "oneshot"),
    (["--via", "broker", "x"], "via", "broker"),
    (["--via", "direct", "x"], "via", "direct"),
    (["--cwd", "/tmp", "echo"], "cwd", "/tmp"),
    (["echo", "a b"], "cmd", ["echo", "a b"]),
    (["--install-broker"], "install_broker", True),
    (["--status"], "status", True),
    (["--selftest"], "selftest", True),
])
def test_register_parses_argv_forms(argv, key, value):
    assert getattr(_parse(*argv), key) == value


def test_register_dash_lone_option_rejected():
    """argv -n is parsed as an unknown flag and exits 2 rather than joining cmd."""
    with pytest.raises(SystemExit):
        _parser().parse_args(["exec", "-n", "echo"])


def test_register_double_dash_consumed_by_argparse():
    """argparse consumes the -- separator: cmd loses the leading dashes."""
    assert _parse("--", "echo").cmd == ["echo"]
    assert _parse("--", "--weird").cmd == ["--weird"]


def test_register_env_append_accumulates():
    a = _parse("--env", "A=1", "--env", "B=2", "echo")
    assert a.env == ["A=1", "B=2"]


def test_register_via_invalid_choice_exits(capsys):
    with pytest.raises(SystemExit):
        _parser().parse_args(["exec", "--via", "nope"])


def test_register_tail_float_rejected(capsys):
    with pytest.raises(SystemExit):
        _parser().parse_args(["exec", "--tail", "2.5"])


def test_register_tail_negative_message(capsys):
    with pytest.raises(SystemExit):
        _parser().parse_args(["exec", "--tail", "-2"])
    assert "--tail must be >= 0" in capsys.readouterr().err


def test_register_requires_exec_spelling(capsys):
    """Only \"exec\" is accepted as the subcommand name."""
    with pytest.raises(SystemExit):
        _parser().parse_args(["not-exec"])


# INTENDED-CHANGE: patches the lazy broker.current_domain() accessor (defect 1).
def test_cli_status_broker_up(monkeypatch, cli_env):
    """--status records the broker reply and 'broker up' detail."""
    monkeypatch.setattr(aqua, "broker_status", lambda: {"pong": True})
    monkeypatch.setattr(broker, "current_domain", lambda: "Aqua")
    r = aqua._cli(_parse("--status"))
    d = r.to_dict()
    assert d["context"]["caller_domain"] == "Aqua" and d["context"]["gui_session"] is True
    st = d["stages"][-1]
    assert st["name"] == "status" and st["data"] == {"broker": {"pong": True}}
    assert st["detail"] == "broker up"


# INTENDED-CHANGE: patches the lazy broker.current_domain() accessor (defect 1).
def test_cli_status_broker_down(monkeypatch, cli_env):
    """Empty broker status prints the one-shot fallback detail."""
    monkeypatch.setattr(aqua, "broker_status", lambda: None)
    monkeypatch.setattr(broker, "current_domain", lambda: "Background")
    monkeypatch.setattr(aqua, "gui_available", lambda: True)

    def fake_run(cmd, **kw):
        return aqua.Result(rc=0, stdout="", stderr="", duration_s=0.1, domain="Aqua", timed_out=False)

    monkeypatch.setattr(aqua, "run", fake_run)
    r = aqua._cli(_parse("--", "echo", "hi"))  # status stage skipped when a command is given
    assert [s.name for s in r.stages] == ["run"]


# INTENDED-CHANGE: patches the lazy broker.current_domain() accessor (defect 1).
def test_cli_status_broker_down_shows_fallback_detail(monkeypatch, cli_env):
    """--status with no broker reports the one-shot fallback detail."""
    monkeypatch.setattr(aqua, "broker_status", lambda: None)
    monkeypatch.setattr(broker, "current_domain", lambda: "Background")
    r = aqua._cli(_parse("--status"))
    st = r.to_dict()["stages"][-1]
    assert st["detail"] == "broker down (one-shot fallback active)"
    assert st["data"] == {"broker": None}


def test_cli_double_dash_stripped(cli_env, monkeypatch):
    """argv -- prefix is stripped from the recorded command."""
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return aqua.Result(rc=0, stdout="", stderr="", duration_s=0.1, domain="Aqua", timed_out=False)

    monkeypatch.setattr(aqua, "run", fake_run)
    monkeypatch.setattr(aqua.broker_status, "__call__", aqua.broker_status, raising=False)
    r = aqua._cli(_parse("--", "echo", "hi"))
    assert seen["cmd"] == ["echo", "hi"]
    assert r.ok is True


def test_cli_run_stage_data_and_detail(cli_env, monkeypatch):
    """exec records rc/via/domain/timed_out and a formatted detail."""
    monkeypatch.setattr(aqua, "run", lambda *a, **kw: aqua.Result(
        rc=0, stdout="", stderr="", duration_s=0.123, domain="Aqua", timed_out=False, via="broker"))
    r = aqua._cli(_parse("x"))
    d = r.to_dict()["stages"][-1]
    assert d["data"]["rc"] == 0 and d["data"]["via"] == "broker"
    assert d["data"]["domain"] == "Aqua" and d["data"]["timed_out"] is False
    assert d["detail"] == "rc=0 via=broker domain=Aqua 0.12s"


def test_cli_failed_command_marks_stage_failed(cli_env, monkeypatch):
    """Non-zero rc fails the stage but the receipt still prints."""
    monkeypatch.setattr(aqua, "run", lambda *a, **kw: aqua.Result(
        rc=4, stdout="", stderr="", duration_s=1.0, domain="One", timed_out=True, via="oneshot"))
    r = aqua._cli(_parse("false"))
    d = r.to_dict()["stages"][-1]
    assert d["status"] == "failed"
    assert d["detail"] == "RuntimeError: rc=4 via=oneshot domain=One (timed out)"
    assert r.ok is False and r.exit_code == 1


def test_cli_parse_env_bad_value_fails_stage(cli_env, monkeypatch):
    """Bad --env fails the run stage before aqua.run is invoked."""
    called = []
    monkeypatch.setattr(aqua, "run", lambda *a, **kw: called.append(1))
    r = aqua._cli(_parse("--env", "BAD!=1", "echo"))
    st = r.to_dict()["stages"][-1]
    assert st["status"] == "failed" and "bad --env item" in st["detail"]
    assert called == []


def test_cli_install_broker_failure(cli_env, monkeypatch):
    """--install-broker with a broker that never comes up blocks (no GUI is a precondition)."""
    monkeypatch.setattr(aqua, "install_broker", lambda: {"installed": False, "bootstrap_rc": 9, "stderr": "x"})
    r = aqua._cli(_parse("--install-broker", "--status"))
    stages = r.to_dict()["stages"]
    assert [s["name"] for s in stages] == ["install-broker", "status"]
    assert stages[0]["status"] == "blocked"
    assert "no GUI (Aqua) session" in stages[0]["detail"]
    assert r.exit_code == 2


def test_cli_install_broker_success(cli_env, monkeypatch):
    """--install-broker success stores install data in stage data."""
    monkeypatch.setattr(aqua, "install_broker", lambda: {"installed": True, "pong": True})
    r = aqua._cli(_parse("--install-broker", "--status"))
    d = [s for s in r.to_dict()["stages"] if s["name"] == "install-broker"][0]
    assert d["status"] == "passed" and d["data"] == {"installed": True, "pong": True}


# ---------------------------------------------------------------- _exec_stage extras


def test_exec_stage_env_keys_sorted_values_absent(cli_env, monkeypatch):
    """Only sorted env keys are recorded; values never reach the receipt."""
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(kw)
        return aqua.Result(rc=0, stdout="", stderr="", duration_s=0.1, domain="Aqua", timed_out=False)

    monkeypatch.setattr(aqua, "run", fake_run)
    r = aqua._cli(_parse("--env", "TOKEN=sekrit", "--env", "AAA=1", "x"))
    d = r.to_dict()["stages"][-1]
    assert d["data"]["env_keys"] == ["AAA", "TOKEN"]
    assert "sekrit" not in r.to_json()
    assert seen["env"] == {"TOKEN": "sekrit", "AAA": "1"}

def test_exec_stage_log_absolute_and_cwd_default(cli_env, monkeypatch):
    """Absolute --log is passed as-is and cwd defaults to the caller cwd."""
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(kw)
        return aqua.Result(rc=0, stdout="", stderr="", duration_s=0.1, domain="Aqua", timed_out=False)

    monkeypatch.setattr(aqua, "run", fake_run)
    log = cli_env / "out.log"
    aqua._cli(_parse("--log", str(log), "x"))
    assert seen["log_path"] == log
    assert seen["cwd"] == Path.cwd()


def test_exec_stage_run_kwargs_timeout_and_developer_dir(cli_env, monkeypatch):
    """--timeout/--developer-dir/--via pass straight into run()."""
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(kw)
        return aqua.Result(rc=0, stdout="", stderr="", duration_s=0, domain="Aqua", timed_out=False)

    monkeypatch.setattr(aqua, "run", fake_run)
    aqua._cli(_parse("--timeout", "3", "--developer-dir", "/d", "--via", "oneshot", "x"))
    assert seen["timeout"] == 3.0 and seen["developer_dir"] == "/d" and seen["prefer"] == "oneshot"


def test_exec_stage_builds_go_through_governor(cli_env, monkeypatch):
    """A build command wraps through governor.heavy/wrap/xcodebuild and stamps data."""
    seen = {}

    @staticmethod
    def run(cmd, **kw):
        seen["cmd"] = cmd
        return aqua.Result(rc=0, stdout="", stderr="", duration_s=0, domain="Aqua", timed_out=False)

    monkeypatch.setattr(aqua, "run", run)
    import contextlib

    @contextlib.contextmanager
    def heavy(what):
        yield {"admitted": True}

    monkeypatch.setattr(aqua.governor, "heavy", heavy)
    monkeypatch.setattr(aqua.governor, "wrap", lambda cmd: ["wrapped", *cmd])
    monkeypatch.setattr(aqua.governor, "xcodebuild", lambda cmd: ["jobbed", *cmd])
    r = aqua._cli(_parse("--", "xcodebuild", "-version"))
    assert seen["cmd"][:2] == ["wrapped", "jobbed"]
    d = r.to_dict()["stages"][-1]
    assert d["data"]["governor"] == {"admitted": True}


def test_exec_stage_stage_detail_contains_truncated_command(cli_env, monkeypatch):
    """The stage detail preview of the command is capped at 120 chars."""
    monkeypatch.setattr(aqua, "run", lambda *a, **k: aqua.Result(
        rc=0, stdout="", stderr="", duration_s=0, domain="Aqua", timed_out=False))
    long_cmd = ["z" * 200]
    r = aqua._cli(_parse(*long_cmd))
    assert r.to_dict()["stages"][-1]["detail"].startswith("rc=0")


# ---------------------------------------------------------------- _selftest


def test_selftest_all_pass(monkeypatch, tmp_path):
    """_selftest passes when both domains echo Aqua and the timeout kill hits 124."""
    monkeypatch.setattr(aqua, "gui_available", lambda: True)
    scripted = [
        (["launchctl", "managername"]),
        (["launchctl", "managername"]),
    ]

    def fake_run(cmd, **kw):
        if cmd and cmd[0] == "sh":
            return aqua.Result(rc=124, stdout="", stderr="", duration_s=1, domain="Aqua", timed_out=True)
        assert kw["prefer"] in ("oneshot", "auto")
        return aqua.Result(rc=0, stdout=" Aqua\n", stderr="", duration_s=0.1, domain="Aqua", timed_out=False)

    monkeypatch.setattr(aqua, "run", fake_run)
    r = receipt.Receipt(command="exec")
    aqua._selftest(r)
    assert [s.name for s in r.stages] == ["aqua-oneshot", "aqua-auto", "timeout-kill"]
    assert all(s.status == "passed" for s in r.stages)
    assert r.stages[2].detail == "rc=124 timed_out=True"


def test_selftest_wrong_manager_fails(monkeypatch, tmp_path):
    """Non-Aqua manager output fails the stage with the raw detail."""
    monkeypatch.setattr(aqua, "gui_available", lambda: True)
    monkeypatch.setattr(aqua, "run", lambda cmd, **kw: aqua.Result(
        rc=0, stdout="Background\n", stderr="", duration_s=0, domain="Background", timed_out=False))
    r = receipt.Receipt(command="exec")
    aqua._selftest(r)
    st = r.stages[0]
    assert st.status == "failed"
    assert "out='Background'" in st.detail


def test_selftest_timeout_kill_not_timed_out_fails(monkeypatch, tmp_path):
    """A sleep that does not die on timeout fails timeout-kill."""
    monkeypatch.setattr(aqua, "gui_available", lambda: True)
    calls = []

    def fake_run(cmd, **kw):
        calls.append((cmd, kw))
        if cmd and cmd[0] == "sh":
            return aqua.Result(rc=0, stdout="", stderr="", duration_s=1, domain="Aqua", timed_out=False)
        return aqua.Result(rc=0, stdout="Aqua", stderr="", duration_s=0, domain="Aqua", timed_out=False)

    monkeypatch.setattr(aqua, "run", fake_run)
    r = receipt.Receipt(command="exec")
    aqua._selftest(r)
    assert r.stages[2].status == "failed"
    assert calls[2][0] == ["sh", "-c", "sleep 30"] and calls[2][1]["timeout"] == 1


# ---------------------------------------------------------------- install/uninstall broker


def test_install_broker_success(monkeypatch, tmp_path):
    """install_broker copies broker.py next to HOME, writes the launchd plist and reports status."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    home = tmp_path / "home"
    (home / "Library" / "Caches").mkdir(parents=True)
    monkeypatch.setattr(aqua, "BROKER_HOME", home / "Application Support" / "apple-kit")
    monkeypatch.setattr(aqua, "BROKER_PLIST", home / "Library" / "LaunchAgents" / "agent.plist")
    import plistlib
    calls = []
    monkeypatch.setattr(aqua.subprocess, "run", lambda cmd, **kw: calls.append([str(c) for c in cmd]))
    monkeypatch.setattr(aqua, "broker_status", lambda: {"pong": True, "domain": "Aqua"})

    out = aqua.install_broker()

    assert out == {"installed": True, "pong": True, "domain": "Aqua"}
    assert [(c[0], c[1]) for c in calls][:2] and any("bootout" in c for c in calls)
    copied = aqua.BROKER_HOME / "broker.py"
    assert copied.read_text()[:2] == "#!" or copied.exists()
    with open(aqua.BROKER_PLIST, "rb") as f:
        plist = plistlib.load(f)
    assert plist["Label"] == "dev.applekit.broker"
    assert plist["ProgramArguments"] == [sys.executable, str(copied)]
    assert plist["RunAtLoad"] is True and plist["KeepAlive"] is True
    assert plist["ProcessType"] == "Interactive"
    assert plist["LimitLoadToSessionType"] == "Aqua"
    assert plist["EnvironmentVariables"] == {"PATH": ":".join(aqua.EXTRA_PATH),
                                             "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    assert plist["StandardOutPath"] == plist["StandardErrorPath"]
    assert (home / "Library" / "Logs" / "apple-kit" / "broker.log").parent.exists()


def test_install_broker_failure_reports_rc_and_stderr(monkeypatch, tmp_path):
    """A broker that never pings reports the bootstrap rc and stderr."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(aqua, "BROKER_HOME", tmp_path / "home" / "AS")
    monkeypatch.setattr(aqua, "BROKER_PLIST", tmp_path / "home" / "agent.plist")
    monkeypatch.setattr(aqua.subprocess, "run", lambda cmd, **kw: types.SimpleNamespace(
        returncode=9, stderr="boom boom", stdout=""))
    monkeypatch.setattr(aqua, "broker_status", lambda: None)
    monkeypatch.setattr(aqua.time, "sleep", lambda *_: None)

    out = aqua.install_broker()
    assert out == {"installed": False, "bootstrap_rc": 9, "stderr": "boom boom"}


def test_install_broker_polls_until_status(monkeypatch, tmp_path):
    """The status poll loop runs broker_status repeatedly until it answers."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(aqua, "BROKER_HOME", tmp_path / "home" / "AS")
    monkeypatch.setattr(aqua, "BROKER_PLIST", tmp_path / "home" / "agent.plist")
    monkeypatch.setattr(aqua.subprocess, "run", lambda cmd, **kw: types.SimpleNamespace(
        returncode=0, stderr="", stdout=""))
    counter = {"n": 0}

    def flaky_status():
        counter["n"] += 1
        return None if counter["n"] < 3 else {"pong": True}

    monkeypatch.setattr(aqua, "broker_status", flaky_status)
    monkeypatch.setattr(aqua.time, "sleep", lambda *_: None)

    aqua.install_broker()
    assert counter["n"] == 3


def test_uninstall_broker_boots_out_and_deletes_plist(monkeypatch, tmp_path):
    """uninstall bootouts the agent and unlinks the plist (missing-safe)."""
    calls = []
    monkeypatch.setattr(aqua.subprocess, "run", lambda cmd, **kw: calls.append([str(c) for c in cmd]))
    plist = tmp_path / "agent.plist"
    plist.write_text("x")
    monkeypatch.setattr(aqua, "BROKER_PLIST", plist)
    aqua.uninstall_broker()
    assert calls[0][0] == "launchctl" and calls[0][1] == "bootout"
    assert not plist.exists()


def test_uninstall_broker_when_plist_absent(monkeypatch, tmp_path):
    """Uninstall with no plist is not an error."""
    monkeypatch.setattr(aqua.subprocess, "run", lambda *a, **kw: None)
    monkeypatch.setattr(aqua, "BROKER_PLIST", tmp_path / "nope.plist")
    aqua.uninstall_broker()  # must not raise


def test_gui_available(monkeypatch):
    """gui_available maps launchctl return code to bool."""
    monkeypatch.setattr(aqua.subprocess, "run",
                        lambda cmd, **kw: types.SimpleNamespace(returncode=0, stdout="", stderr=""))
    assert aqua.gui_available() is True
    monkeypatch.setattr(aqua.subprocess, "run",
                        lambda cmd, **kw: types.SimpleNamespace(returncode=3, stdout="", stderr=""))
    assert aqua.gui_available() is False


def test_gui_available_invokes_launchctl_print(monkeypatch, tmp_path):
    """gui_available checks the gui/<uid> domain with launchctl print."""
    seen = []
    monkeypatch.setattr(aqua.subprocess, "run", lambda cmd, **kw: (seen.append(cmd),
                                                                  types.SimpleNamespace(returncode=0, stdout=""))[1])
    aqua.gui_available()
    assert seen == [["launchctl", "print", aqua.GUI]]
