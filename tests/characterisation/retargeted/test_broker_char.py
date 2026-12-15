"""Characterisation tests for tools/apple/broker.py (oracle: original code as-is)."""

from __future__ import annotations

import io
import json
import os
import sys
import types

import pytest

from apple_kit import broker

PY = sys.executable


# ---------------------------------------------------------------- constants


def test_socket_paths_and_limits():
    """Socket, output cap, and protocol version constants are as declared."""
    assert broker.SOCK_DIR.name == "apple-kit"
    assert str(broker.SOCK_DIR).endswith("Library/Caches/apple-kit")
    assert broker.SOCK_PATH.name == "broker.sock"
    assert broker.SOCK_DIR / "broker.sock" == broker.SOCK_PATH
    assert broker.MAX_OUT == 8 * 1024 * 1024
    assert broker.VERSION == 1


# INTENDED-CHANGE: broker no longer computes its domain at import time (defect 1: importing
# must not spawn launchctl); the probe is lazy and cached behind current_domain().
def test_domain_probe_lazy_on_linux(monkeypatch):
    """On Linux the domain settles to 'unknown' through current_domain(), not at import."""
    # Hermetic: launchctl may exist on the host and an earlier call may have cached its
    # answer, so clear the cache and make the probe fail as it does without launchd.
    monkeypatch.setattr(broker, "_domain_cache", None)

    def no_launchctl(cmd, **kw):
        raise FileNotFoundError("launchctl")

    monkeypatch.setattr(broker.subprocess, "run", no_launchctl)
    assert broker.current_domain() == "unknown"
    assert not hasattr(broker, "DOMAIN")


def test_handle_request_alias_is_execute():
    """_handle_request is the same object as execute."""
    assert broker._handle_request is broker.execute


def test_domain_uses_managername_output(monkeypatch):
    """_domain trims launchctl managername stdout."""
    seen = []
    monkeypatch.setattr(broker.subprocess, "run",
                        lambda cmd, **kw: (seen.append(cmd),
                                           types.SimpleNamespace(returncode=0, stdout="Aqua\n", stderr=""))[1])
    assert broker._domain() == "Aqua"
    assert seen == [["launchctl", "managername"]]


def test_domain_reports_unknown_on_any_failure(monkeypatch):
    """_domain degrades to the literal 'unknown' when launchctl is unusable."""
    def boom(cmd, **kw):
        raise FileNotFoundError("launchctl")

    monkeypatch.setattr(broker.subprocess, "run", boom)
    assert broker._domain() == "unknown"

    def bad_rc(cmd, **kw):
        raise RuntimeError("timeout")

    monkeypatch.setattr(broker.subprocess, "run", bad_rc)
    assert broker._domain() == "unknown"


def test_domain_empty_managername_gives_empty_string(monkeypatch):
    """A successful but empty managername yields '' (not a fallback)."""
    monkeypatch.setattr(broker.subprocess, "run",
                        lambda cmd, **kw: types.SimpleNamespace(returncode=0, stdout="  \n", stderr=""))
    assert broker._domain() == ""


# ---------------------------------------------------------------- validate_request


def test_validate_request_allow_default_cwd_does_not_excuse_a_supplied_cwd():
    """allow_default_cwd=True helps only when cwd is absent; a supplied cwd is still validated."""
    err = broker.validate_request({"allow_default_cwd": True, "cwd": "relative"})
    assert err is not None and err["rc"] == 64
    assert "existing absolute cwd" in err["error"]
    assert broker.validate_request({"allow_default_cwd": True}) is None
    assert broker.validate_request({"allow_default_cwd": True, "cwd": None}) is None


def test_validate_request_string_1_is_not_the_bool_flag():
    """Only the literal True value bypasses; a string never does."""
    err = broker.validate_request({"allow_default_cwd": "true", "cwd": None})
    assert err is not None and err["rc"] == 64


def test_validate_request_valid_cwd_is_none(tmp_path):
    """An existing absolute directory cwd validates clean."""
    assert broker.validate_request({"cwd": str(tmp_path)}) is None


@pytest.mark.parametrize("cwd", [None, "", "rel/path", "/nonexistent/dead/dir", 5, [], b"/tmp", ["str"]])
def test_validate_request_error_shape_with_domain(cwd, tmp_path):
    """Invalid cwd gives the full 64 response including a filled-in domain marker."""
    err = broker.validate_request({"cwd": cwd, "allow_default_cwd": False})
    assert err["ok"] is False and err["rc"] == 64 and err["exit_code"] == 64
    assert err["stdout"] == "" and err["stderr"] == err["error"]
    assert err["duration_s"] == 0.0 and err["timed_out"] is False
    assert "broker requires an existing absolute cwd" in err["error"]
    assert err["error"].startswith("broker requires an existing absolute cwd (got ") \
        and "to prevent stale checkout execution" in err["error"]


def test_validate_request_error_body_uses_error_not_exception(capsys):
    """The gate key is `error`, consistently with the 64 exit contract."""
    err = broker.validate_request({"cwd": 3.5})
    assert "3.5" in err["error"]


# ---------------------------------------------------------------- execute


def test_execute_runs_command_with_stdin_devnull():
    """Waiting for stdin never blocks: stdin is sent to DEVNULL."""
    resp = broker.execute({"cmd": [PY, "-c", "input = input() if False else None; import os; "
                                  "os.read(0, 10)"], "cwd": "/", "timeout": 5})
    assert resp["rc"] == 0  # reading closed stdin returns b'' immediately


def test_execute_env_values_coerced_to_str():
    """Non-string env values are stringified before the child sees them."""
    resp = broker.execute({"cmd": [PY, "-c", "import os; print(os.environ['X_NUM'])"],
                           "cwd": "/", "env": {"X_NUM": 17}})
    assert resp["stdout"].strip() == "17"


def test_execute_timeout_zero_falls_back_to_default_900_check_skipped():
    """Quirk: timeout=0 is falsy so float(req.get('timeout') or 900) yields 900."""
    resp = broker.execute({"cmd": [PY, "-c", "print('fast')"], "cwd": "/", "timeout": 0})
    assert resp["rc"] == 0 and resp["stdout"].strip() == "fast"


@pytest.mark.parametrize("missing_timeout", [{"cmd": [PY, "-c", "print('x')"], "cwd": "/"},
                                             {"cmd": [PY, "-c", "print('x')"], "cwd": "/", "timeout": None}])
def test_execute_missing_timeout_defaults_900(missing_timeout):
    """Missing or None timeout => 900 s (documented here by not blocking)."""
    resp = broker.execute({**missing_timeout, "cwd": "/"})
    assert resp["ok"] is True


def test_execute_spawn_failure_gives_127():
    """A nonexistent executable becomes rc 127 with a 'spawn failed' stderr."""
    resp = broker.execute({"cmd": ["/definitely/not/a/real/tool"],
                           "cwd": "/", "allow_default_cwd": True})
    assert resp["rc"] == 127 and resp["exit_code"] == 127 and resp["ok"] is False
    assert resp["stderr"].startswith("spawn failed: ")
    assert resp["timed_out"] is False and resp["stdout"] == ""


def test_execute_missing_cmd_key_raises_keyerror():
    """A request without 'cmd' crashes with KeyError (no graceful handling)."""
    with pytest.raises(KeyError):
        broker.execute({"allow_default_cwd": True})


def test_execute_timed_out_process_killed_with_124():
    """Long-running children are killpg'd and reported rc 124 with timed_out True."""
    resp = broker.execute({"cmd": [PY, "-c", "import time; time.sleep(10)"], "cwd": "/", "timeout": 0.3})
    assert resp["rc"] == 124 and resp["timed_out"] is True and resp["ok"] is False
    assert 0.25 <= resp["duration_s"] < 10


def test_execute_invalid_utf8_output_decoded_with_replacement():
    """Bytes the child writes with broken UTF-8 come back as U+FFFD runs."""
    resp = broker.execute({"cmd": [PY, "-c", "import os; os.write(1, b'a\\xffe')"],
                           "cwd": "/", "allow_default_cwd": True})
    assert resp["rc"] == 0
    assert resp["stdout"] == "a\ufffde"


def test_execute_stdout_max_out_truncation(monkeypatch):
    """Only the last MAX_OUT bytes of each stream survive the response."""
    monkeypatch.setattr(broker, "MAX_OUT", 16)
    resp = broker.execute({"cmd": [PY, "-c", "print('x' * 40)"], "cwd": "/",
                           "allow_default_cwd": True})
    assert resp["stdout"] == ("x" * 40 + "\n")[-16:]


def test_execute_log_path_written_on_success(tmp_path):
    """log_path receives a '$ cmd' transcript with an explicit stderr section."""
    log = tmp_path / "sub" / "run.log"
    resp = broker.execute({"cmd": [PY, "-c", "print('out1')"], "cwd": "/",
                           "allow_default_cwd": True, "log_path": str(log)})
    assert resp["rc"] == 0
    content = log.read_text()
    lines = content.splitlines()
    assert lines[0].startswith("$ ") and "print('out1')" in lines[0]
    assert "out1" in lines[1]
    assert "--- stderr ---" in content


def test_execute_log_path_records_stderr(tmp_path):
    """Log transcript carries stderr after the marker."""
    log = tmp_path / "err.log"
    broker.execute({"cmd": [PY, "-c", "import sys; sys.stderr.write('bad')"], "cwd": "/",
                    "allow_default_cwd": True, "log_path": str(log)})
    body = log.read_text().split("--- stderr ---\n")[-1]
    assert body.startswith("bad")


def test_execute_log_path_survives_oserror(tmp_path):
    """An unwritable log path is swallowed, the response still comes back."""
    dirish = tmp_path / "actually-a-directory"
    dirish.mkdir()
    resp = broker.execute({"cmd": [PY, "-c", "print('ok')"], "cwd": "/",
                           "allow_default_cwd": True, "log_path": str(dirish)})
    assert resp["ok"] is True and resp["rc"] == 0  # IsADirectoryError swallowed as OSError


def test_execute_log_path_written_for_cwd_error(tmp_path):
    """Even the 64 cwd-guard response keeps the log-writing code out of harm's way."""
    log = tmp_path / "guard.log"
    resp = broker.execute({"cmd": [PY, "-c", "print('x')"], "cwd": "relative", "log_path": str(log)})
    assert resp["rc"] == 64
    assert not log.exists()


def test_execute_response_key_shape():
    """Every key of a normal response, with the types the protocol documents."""
    resp = broker.execute({"cmd": [PY, "-c", "print('k')"], "cwd": "/", "allow_default_cwd": True})
    assert set(resp) == {"ok", "exit_code", "rc", "stdout", "stderr", "duration_s", "domain", "timed_out"}
    assert isinstance(resp["ok"], bool)
    assert isinstance(resp["duration_s"], float)
    assert isinstance(resp["stdout"], str) and isinstance(resp["stderr"], str)
    # INTENDED-CHANGE: the import-time DOMAIN constant was replaced by a lazy cached
    # accessor (defect 1), so responses read the domain through it.
    assert resp["domain"] == broker.current_domain()
    assert resp["exit_code"] == resp["rc"]


def test_execute_duration_rounded_to_milli():
    """duration_s is rounded to 3 decimals, so it reflects real elapsed time."""
    resp = broker.execute({"cmd": [PY, "-c", "print('x')"], "cwd": "/", "allow_default_cwd": True})
    assert resp["duration_s"] == round(resp["duration_s"], 3)
    assert resp["duration_s"] >= 0.0


def test_execute_method_kwargs_stride():
    """start_new_session is set so killpg targets the whole group."""
    # indirect characterisation via the timeout test above; this documents the intent
    import inspect
    src = inspect.getsource(broker.execute)
    assert "start_new_session=True" in src
    assert "stdin=subprocess.DEVNULL" in src


# ---------------------------------------------------------------- Handler


def _make_handler(request_bytes):
    h = object.__new__(broker.Handler)
    h.rfile = io.BytesIO(request_bytes)
    h.wfile = io.BytesIO()
    return h


def _handler_response(handler):
    handler.handle()
    raw = handler.wfile.getvalue()
    line = raw.decode()
    assert line.endswith("\n"), "responses are newline-terminated"
    return json.loads(line)


def test_handler_ping_reply():
    """A ping request replies with pong, domain, pid and version."""
    # INTENDED-CHANGE: the import-time DOMAIN constant was replaced by a lazy cached
    # accessor (defect 1), so pings read the domain through it.
    h = _make_handler(b'{"ping": true}\n')
    resp = _handler_response(h)
    assert resp["pong"] is True and resp["domain"] == broker.current_domain()
    assert resp["version"] == broker.VERSION and resp["pid"] == os.getpid()


def test_handler_execute_passthrough(tmp_path):
    """A plain request is answered by execute() (handle the cheque)."""
    h = _make_handler(json.dumps({"cmd": [PY, "-c", "print('h')"], "cwd": "/",
                                  "allow_default_cwd": True}).encode() + b"\n")
    resp = _handler_response(h)
    assert resp["stdout"].strip() == "h" and resp["ok"] is True


def test_handler_empty_request_becomes_cwd_error():
    """An empty line yields '{}' then the mandatory-cwd failure."""
    resp = _handler_response(_make_handler(b""))
    assert resp["rc"] == 64 and "absolute cwd" in resp["error"]


def test_handler_broken_json_gives_125():
    """Malformed JSON becomes a 125 'broker error' response naming the exception."""
    resp = _handler_response(_make_handler(b"{nope\n"))
    assert resp["rc"] == 125 and resp["ok"] is False
    assert resp["stderr"].startswith("broker error: JSONDecodeError")


def test_handler_crash_reports_generic_broker_error():
    """Any handler exception maps to rc 125 with the class name."""
    class BoomReq(dict):
        def get(self, k, d=None):
            raise RuntimeError("kaboom")

    h = _make_handler(json.dumps({"cmd": [PY, "-c", "pass"], "cwd": "/", "allow_default_cwd": "x"}).encode())
    # force an execute-path crash by patching handle-request
    original = broker._handle_request
    try:
        broker._handle_request = lambda req: (_ for _ in ()).throw(ValueError("bad req"))
        h = _make_handler(b'{"cmd": ["x"]}\n')
        resp = _handler_response(h)
        assert resp["rc"] == 125 and "broker error: ValueError: bad req" in resp["stderr"]
    finally:
        broker._handle_request = original


# ---------------------------------------------------------------- oneshot


def test_oneshot_writes_response_atomically(monkeypatch, tmp_path):
    """The .tmp staged write is renamed to the final path and exit code is 0."""
    sent = {"marker": True}
    monkeypatch.setattr(broker, "execute", lambda req: sent)
    req = tmp_path / "in.json"
    resp = tmp_path / "out.json"
    req.write_text(json.dumps({"hello": "world"}))
    received = []
    monkeypatch.setattr(broker, "execute", lambda r: (received.append(r), sent)[1])
    rc = broker.oneshot(str(req), str(resp))
    assert rc == 0
    assert received == [{"hello": "world"}]
    assert json.loads(resp.read_text()) == sent
    assert not (tmp_path / "out.json.tmp").exists()


def test_oneshot_overwrites_existing_response(monkeypatch, tmp_path):
    """A pre-existing response file is replaced, not appended."""
    monkeypatch.setattr(broker, "execute", lambda req: {"id": 1})
    req = tmp_path / "in.json"
    resp = tmp_path / "out.json"
    req.write_text(json.dumps({"id": 1}))
    resp.write_text("STALE")
    broker.oneshot(str(req), str(resp))
    assert json.loads(resp.read_text()) == {"id": 1}


def test_main_oneshot_argv_dispatch(monkeypatch):
    """main() with --oneshot req resp calls oneshot(req, resp) and returns its rc."""
    seen = {}

    def fake_oneshot(req_path, resp_path):
        seen["pair"] = (req_path, resp_path)
        return 7

    monkeypatch.setattr(broker, "oneshot", fake_oneshot)
    monkeypatch.setattr(sys, "argv", ["broker.py", "--oneshot", "REQ", "RESP"])
    rc = broker.main()
    assert rc == 7 and seen["pair"] == ("REQ", "RESP")


def test_main_server_path_setup(monkeypatch, capsys, tmp_path):
    """Server bootcand: creates/cleans the 0700 socket dir, binds a 0600 socket, prints the banner."""
    sock_dir = tmp_path / "sockdir"
    monkeypatch.setattr(broker, "SOCK_DIR", sock_dir)
    monkeypatch.setattr(broker, "SOCK_PATH", sock_dir / "broker.sock")
    created = {}

    class FakeServer:
        def __init__(self, path, handler):
            created["path"] = path

        def serve_forever(self):
            return None

    monkeypatch.setattr(broker, "Server", FakeServer)
    chmods = []
    monkeypatch.setattr(broker.os, "chmod", lambda p, m: chmods.append((str(p), m)))
    argv_backup = sys.argv
    sys.argv = ["broker.py"]
    rc = broker.main()
    sys.argv = argv_backup
    assert rc == 0
    assert chmods == [(str(sock_dir), 0o700), (str(sock_dir / "broker.sock"), 0o600)]
    assert created["path"] == str(sock_dir / "broker.sock")
    banner = capsys.readouterr().out
    assert banner.startswith("kit apple-broker v1 domain=")
    assert "sock=" in banner
    assert sock_dir.is_dir()


# ---------------------------------------------------------------- handler-level cwd guard


def test_handler_cwd_guard_missing_dir(tmp_path):
    """A request whose cwd is missing is answered 64 without spawning."""
    h = _make_handler(json.dumps({"cmd": [PY, "-c", "print('x')"],
                                  "cwd": str(tmp_path / "gone")}).encode() + b"\n")
    resp = _handler_response(h)
    assert resp["rc"] == 64 and "absolute cwd" in resp["error"]


def test_handler_cwd_guard_relative(tmp_path):
    """Relative cwd through the handler is rejected with the exact message."""
    h = _make_handler(json.dumps({"cmd": [PY, "-c", "print('x')"], "cwd": "."}).encode() + b"\n")
    resp = _handler_response(h)
    assert resp["rc"] == 64 and "'.'" in resp["error"]


def test_main_unlinks_stale_socket(monkeypatch, tmp_path, capsys):
    """A leftover socket file at SOCK_PATH is removed before binding."""
    sock_dir = tmp_path / "sockdir"
    sock_dir.mkdir()
    stale = sock_dir / "broker.sock"
    stale.write_text("leftover")
    monkeypatch.setattr(broker, "SOCK_DIR", sock_dir)
    monkeypatch.setattr(broker, "SOCK_PATH", stale)

    class FakeServer:
        def __init__(self, path, handler):
            pass

        def serve_forever(self):
            return None

    monkeypatch.setattr(broker, "Server", FakeServer)
    argv_backup = sys.argv
    sys.argv = ["broker.py"]
    try:
        rc = broker.main()
    except FileNotFoundError:
        rc = "missing-socket-not-an-error"
    finally:
        sys.argv = argv_backup
    assert not stale.exists()
