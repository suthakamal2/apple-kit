"""Security regressions for ``apple_kit.remote`` pull mode.

Before each copy the forwarder now asks the Mac whether the path is a regular file (not a
symlink) and where its real path lands, then applies the allow-list to that real path.
"""

from __future__ import annotations

import subprocess

from apple_kit import remote

LOG_DIR = "/Users/u/Library/Logs/apple-kit"
CACHE_DIR = "/Users/u/Library/Caches/apple-kit"


class FakeRunner:
    """Records argv; answers the remote path probe and the copy separately."""

    def __init__(self, probe_rc=0, real_path=None, copy_rc=0):
        self.probe_rc = probe_rc
        self.real_path = real_path
        self.copy_rc = copy_rc
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if argv[0] == "ssh":
            out = self.real_path if self.real_path is not None else argv[-1].rsplit(" ", 1)[-1]
            return subprocess.CompletedProcess(argv, self.probe_rc, out + "\n", "")
        return subprocess.CompletedProcess(argv, self.copy_rc, "", "")

    def copies(self):
        return [c for c in self.calls if c[0][0] == "scp"]

    def probes(self):
        return [c for c in self.calls if c[0][0] == "ssh"]


def receipt_for(*paths):
    return {"command": "c", "ok": True, "exit_code": 0, "stages": [],
            "artefacts": list(paths), "context": {}}


def test_probe_checks_regular_file_not_symlink_and_realpath(tmp_path):
    """One ssh round trip asserts -f, rejects symlinks and prints realpath."""
    runner = FakeRunner()
    remote._pull("host", receipt_for(f"{LOG_DIR}/a.log"), tmp_path, runner)
    argv, kwargs = runner.probes()[0]
    assert argv[0] == "ssh" and argv[-2] == "host"
    script = argv[-1]
    assert 'test -f "$1"' in script
    assert '! test -L "$1"' in script
    assert 'realpath "$1"' in script
    assert f"{LOG_DIR}/a.log" in script
    assert kwargs["capture_output"] is True and kwargs["text"] is True
    assert kwargs["stdin"] is subprocess.DEVNULL


def test_copy_uses_the_verified_real_path(tmp_path):
    real = f"{LOG_DIR}/real.log"
    runner = FakeRunner(real_path=real)
    pulled = remote._pull("host", receipt_for(f"{LOG_DIR}/link.log"), tmp_path, runner)
    assert pulled == {f"{LOG_DIR}/link.log": str(tmp_path / "real.log")}
    assert runner.copies()[0][0][-2] == f"host:{real}"


def test_probe_failure_skips_the_file(tmp_path, capsys):
    """A failed probe (not a regular file, or a symlink) means no copy at all."""
    runner = FakeRunner(probe_rc=1)
    pulled = remote._pull("host", receipt_for(f"{LOG_DIR}/x.png"), tmp_path, runner)
    assert pulled == {}
    assert runner.copies() == []
    assert "not pulling" in capsys.readouterr().err


def test_real_path_outside_the_allow_list_is_skipped(tmp_path, capsys):
    """A symlink whose real target escapes the roots is refused even though the probe passed."""
    runner = FakeRunner(real_path="/Users/u/Library/Logs/other/secret.txt")
    pulled = remote._pull("host", receipt_for(f"{CACHE_DIR}/x.png"), tmp_path, runner)
    assert pulled == {}
    assert runner.copies() == []
    assert "not pulling" in capsys.readouterr().err


def test_empty_real_path_is_skipped(tmp_path, capsys):
    runner = FakeRunner(real_path="")
    assert remote._pull("host", receipt_for(f"{LOG_DIR}/x.png"), tmp_path, runner) == {}
    assert runner.copies() == []
    assert capsys.readouterr().err


def test_unallow_listed_request_path_is_never_probed(tmp_path):
    """The local allow-list still runs first: a bad path costs no round trip."""
    runner = FakeRunner()
    assert remote._pull("host", receipt_for("/etc/passwd"), tmp_path, runner) == {}
    assert runner.calls == []


def test_symlink_probe_fails_closed(tmp_path, capsys):
    """A symlink inside the allow-listed tree must not be followed off the allow-list."""
    runner = FakeRunner(probe_rc=1, real_path="/Users/u/Documents/private-key")
    remote._pull("host", receipt_for(f"{CACHE_DIR}/link"), tmp_path, runner)
    assert runner.copies() == []
    assert "not pulling" in capsys.readouterr().err
