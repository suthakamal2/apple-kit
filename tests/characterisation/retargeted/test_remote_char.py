"""Characterisation tests for apple_kit.remote: exact current behaviour, fakes only, no ssh or Mac."""

from __future__ import annotations

import argparse
import io
import json
import shlex
import subprocess
import tarfile
from pathlib import Path

import pytest

from apple_kit import remote


# --------------------------------------------------------------------------- constants


def test_default_constants_are_pinned():
    """Default host, repo, python and upload cap are the documented values."""
    assert remote.DEFAULT_HOST == "mac"
    assert remote.DEFAULT_REPO == "~/example/repo-main"
    assert remote.DEFAULT_PYTHON == "/opt/homebrew/bin/python3"
    assert remote.MAX_UPLOAD_BYTES == 5 * 1024 * 1024


def test_regex_constants_accept_documented_charset():
    """Host, pull and safe-remote regex character classes are exactly as written."""
    assert remote._HOST_RE.pattern == r"^[A-Za-z0-9_.@:-]+$"
    assert remote._PULL_RE.pattern == r"^/Users/[^/]+/Library/(Logs|Caches)/apple-kit/"
    assert remote._SAFE_REMOTE_RE.pattern == r"^[A-Za-z0-9_./@+=,:~-]+$"


def test_value_and_list_flag_tuples():
    """_VALUE_FLAGS and _LIST_FLAGS enumerate the toolchain options the forwarder understands."""
    assert remote._VALUE_FLAGS == (
        "--sdk", "--target", "--swift-version", "--developer-dir", "--cwd", "--app",
        "--scheme", "--platform", "--build-config", "--overlay", "--timeout",
    )
    assert remote._LIST_FLAGS == ("--files", "--extra-args")


def test_ssh_and_scp_option_lists_are_exact():
    """The ssh/scp option blocks are byte-for-byte stable."""
    assert remote._SSH_OPTS == ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                                "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=4"]
    assert remote._SCP_OPTS == ["-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]


def test_remote_error_message_carries_prefix():
    """RemoteError is a plain Exception; callers print str(e) as one line."""
    assert remote.RemoteError("apple: boom").args == ("apple: boom",)


# --------------------------------------------------------------------------- _wants_help / should_forward


@pytest.mark.parametrize("argv,expected", [
    (["-h"], True),
    (["--help"], True),
    (["mac", "tree", "-h"], True),
    (["mac", "--help", "tree"], True),
    ([], False),
    (["exec", "--", "-h"], False),
    (["exec", "--", "swift", "--help"], False),
    (["--", "--help"], False),
    (["exec", "--", "x"], False),
])
def test_wants_help_only_before_separator(argv, expected):
    """-h/--help anywhere before -- answers locally; after -- it is the Mac's argv."""
    assert remote._wants_help(argv) is expected


@pytest.mark.parametrize("argv,platform,env,expected", [
    (["mac"], "linux", {}, True),
    (["mac"], "darwin", {}, False),
    (["mac"], "linux", {"KIT_APPLE_REMOTE": "0"}, False),
    (["mac"], "linux", {"KIT_APPLE_REMOTE": "1"}, True),
    (["mac"], "linux", {"KIT_APPLE_REMOTE": ""}, True),  # only literal "0" disables
    (["mac"], "linux", {"KIT_APPLE_REMOTE": "00"}, True),
    (["mac"], "darwin", {}, False),
    (["--mac-info"], "darwin", {}, True),
    (["--mac-info"], "linux", {"KIT_APPLE_REMOTE": "0"}, True),
    (["--mac-host", "h"], "darwin", {"KIT_APPLE_REMOTE": "0"}, True),
    (["--mac-host=h"], "darwin", {}, True),
    (["--mac-hostx"], "darwin", {}, False),
    (["--mac-repo", "/x"], "darwin", {}, False),  # --mac-repo does not force forwarding
    (["--mac-info", "sub"], "darwin", {"KIT_APPLE_REMOTE": "0"}, True),
    (["exec", "--", "--mac-info"], "darwin", {}, False),  # literal after -- never forces
])
def test_should_forward_truth_table(argv, platform, env, expected):
    """should_forward returns the documented platform/env decision for each argv form."""
    assert remote.should_forward(argv, platform=platform, env=env) is expected


def test_should_forward_help_wins_over_darwin():
    """On darwin, help flags short-circuit to False before the platform check."""
    assert remote.should_forward(["-h"], platform="darwin", env={}) is False


# --------------------------------------------------------------------------- _warn_local_paths


def _warnings(capsys):
    return capsys.readouterr().err


@pytest.mark.parametrize("forwarded,home,count", [
    (["/home/u/x"], "/home/u", 1),
    (["/home/u"], "/home/u", 1),
    (["/home/u/x", "/home/u/y"], "/home/u", 2),
    (["--log", "/home/u/x.log"], "/home/u", 1),
    (["--log=/home/u/x.log"], "/home/u", 1),
    (["--log", "/home/other/x"], "/home/u", 0),
    (["/home/uv/x"], "/home/u", 0),  # plain prefix, not path-component aware
    (["/Users/u/x"], "/Users/u", 0),
    (["/x"], "/", 0),
    (["/x"], "", 0),
    ([], "/home/u", 0),
    (["nonpath"], "/home/u", 0),
])
def test_warn_local_path_parametrised(forwarded, home, count, capsys):
    """Exactly the tokens equal to or under home produce the local-path warning."""
    remote._warn_local_paths(forwarded, home)
    assert _warnings(capsys).count("warning") == count


def test_warn_local_path_message_text(capsys):
    """The warning names the value and the fix."""
    remote._warn_local_paths(["--log", "/home/u/x.log"], "/home/u")
    err = _warnings(capsys)
    assert "apple: warning: /home/u/x.log is a path on this host, not the Mac;" in err
    assert "quote '~/...' to mean" in err


def test_warn_only_split_of_flag_equals(capsys):
    """Only --flag=value form inspects the value; bare --flag tokens are inert."""
    remote._warn_local_paths(["--bogus", "/home/u/x"], "/home/u")
    assert _warnings(capsys).count("warning") == 1
    remote._warn_local_paths(["--bogus=/home/u/x"], "/home/u")
    assert _warnings(capsys).count("warning") == 1


# --------------------------------------------------------------------------- _take_value


def test_take_value_equals_form():
    """--flag=value returns the value and advances one."""
    argv = ["--mac-host=h", "x"]
    assert remote._take_value(argv, 0, "--mac-host") == ("h", 1)


@pytest.mark.parametrize("argv,i,flag,expected", [
    (["--pull", "out", "mac"], 0, "--pull", ("out", 2)),
    (["--pull", "", "mac"], 0, "--pull", ("", 2)),
    (["mac", "--mac-host", "h"], 1, "--mac-host", ("h", 3)),
])
def test_take_value_next_token(argv, i, flag, expected):
    """--flag value consumes the following token."""
    assert remote._take_value(argv, i, flag) == expected


@pytest.mark.parametrize("flag", ["--mac-host", "--mac-repo", "--pull"])
def test_take_value_missing_value_raises(flag, capsys):
    """A value flag at the end of argv is a RemoteError naming the flag."""
    with pytest.raises(remote.RemoteError) as e:
        remote._take_value([flag], 0, flag)
    assert str(e.value) == f"apple: {flag} needs a value"


# --------------------------------------------------------------------------- _split_flags


def test_split_flags_empty_argv_defaults():
    """Empty argv yields all defaults from constants, since env adds nothing."""
    opts, forwarded = remote._split_flags([], {})
    assert forwarded == []
    assert opts["host"] == "mac" and opts["repo"] == "~/example/repo-main"
    assert opts["python"] == "/opt/homebrew/bin/python3"
    assert opts["info"] is False and opts["pull"] is None


def test_split_flags_env_overrides():
    """Env values override the defaults, keeping the key names."""
    env = {"KIT_APPLE_SSH_HOST": "envh", "KIT_APPLE_REPO": "/envrepo",
           "KIT_APPLE_PYTHON": "/env/py"}
    opts, _ = remote._split_flags(["mac"], env)
    assert opts["host"] == "envh" and opts["repo"] == "/envrepo" and opts["python"] == "/env/py"


@pytest.mark.parametrize("value", ["", "0"])
def test_split_flags_env_empty_host_falls_back(value):
    """An empty env host is falsy and falls back to the default."""
    opts, _ = remote._split_flags(["mac"], {"KIT_APPLE_SSH_HOST": ""})
    assert opts["host"] == "mac"


def test_split_flags_flags_taken_in_order():
    """Forwarder flags are removed and the rest keeps argv order."""
    argv = ["a", "--mac-host", "h", "b", "--mac-repo", "/r", "c", "d"]
    opts, forwarded = remote._split_flags(argv, {})
    assert forwarded == ["a", "b", "c", "d"]
    assert opts["host"] == "h" and opts["repo"] == "/r"


def test_split_flags_stops_at_separator():
    """Everything from -- is forwarded verbatim, including forwarder spellings."""
    argv = ["exec", "--", "--mac-info", "--mac-host", "zzz"]
    opts, forwarded = remote._split_flags(argv, {})
    assert forwarded == argv
    assert opts["info"] is False and opts["host"] == "mac"


def test_split_flags_info_flag():
    """--mac-info anywhere before -- sets info and is not forwarded."""
    opts, forwarded = remote._split_flags(["--mac-info", "mac"], {})
    assert opts["info"] is True and forwarded == ["mac"]


def test_split_flags_equals_forms():
    """All three value flags accept the = form."""
    argv = ["--pull=/dest", "--mac-host=h2", "--mac-repo=/r2", "mac"]
    opts, forwarded = remote._split_flags(argv, {})
    assert forwarded == ["mac"]
    assert opts == dict(host="h2", repo="/r2", pull="/dest", info=False,
                        python="/opt/homebrew/bin/python3")


@pytest.mark.parametrize("host", [
    "a;b", "a b", "$(id)", "host\nname", "host|name", "h#1", "h'1", "h\x22", "&x", "%x",
    "a/b", "a\\b", "h~", "h!", "h$", "h*", "h?", "h<", "h>", "(x)", "[x]", "{x}", "h😀",
])
def test_split_flags_rejects_hostile_hosts(host):
    """Hosts outside [A-Za-z0-9_.@:-]+ are refused with the invalid --mac-host line."""
    with pytest.raises(remote.RemoteError) as e:
        remote._split_flags(["--mac-host", host, "mac"], {})
    assert str(e.value) == f"apple: invalid --mac-host {host!r}"


@pytest.mark.parametrize("host", [
    "mac", "user@1.2.3.4", "10.0.0.1:22", "a.b-c_d", "A_B-C.D@e:f", "999", ".x",
])
def test_split_flags_accepts_safe_hosts(host):
    """Every character the host regex allows is accepted."""
    opts, _ = remote._split_flags(["--mac-host", host, "mac"], {})
    assert opts["host"] == host


@pytest.mark.parametrize("host", ["-x", "-mac", "--oProxyCommand"])
def test_split_flags_rejects_leading_dash(host):
    """A host beginning with '-' is refused even though '-' is in the charset."""
    with pytest.raises(remote.RemoteError, match="invalid --mac-host"):
        remote._split_flags(["--mac-host", host], {})


def test_split_flags_empty_host_from_flag_falls_back():
    """--mac-host= is falsy so the default host is used (quirk)."""
    opts, _ = remote._split_flags(["--mac-host=", "mac"], {})
    assert opts["host"] == "mac"


def test_split_flags_empty_repo_from_flag_falls_back():
    """--mac-repo= is falsy so the default repo is used (quirk)."""
    opts, _ = remote._split_flags(["--mac-repo=", "mac"], {})
    assert opts["repo"] == "~/example/repo-main"


def test_split_flags_certified_marker_not_flag():
    """--mac-info1 is an unknown long flag and is forwarded verbatim."""
    opts, forwarded = remote._split_flags(["--mac-info1", "mac"], {})
    assert opts["info"] is False and forwarded == ["--mac-info1", "mac"]


# --------------------------------------------------------------------------- _repo_expr / remote & info commands


@pytest.mark.parametrize("repo,tilde,expected", [
    ("~/workspace", "~/", "~/workspace"),
    ("~/my workspace", "~/", "~/'my workspace'"),
    ("/abs path x", "~/", "'/abs path x'"),
    ("plain", "~/", "plain"),
    ("~", "~/", "'~'"),  # bare ~ is quoted whole; expansion needs the slash
    ("~/a", '"$HOME"/', '"$HOME"/a'),
])
def test_repo_expr_forms(repo, tilde, expected):
    """A leading ~/ is split so the remote shell expands the tilde; others are quoted whole."""
    assert remote._repo_expr(repo, tilde=tilde) == expected


def test_remote_cmd_exact_default():
    """The default remote command is the exact canonical string."""
    opts = {"repo": "~/example/repo-main", "python": "/opt/homebrew/bin/python3"}
    assert remote._remote_cmd(opts, ["mac", "tree"]) == (
        "cd ~/example/repo-main && exec /opt/homebrew/bin/python3 -m apple_kit mac tree")


def test_remote_cmd_quotes_every_arg():
    """Forwarded tokens are shell-quoted so shlex.split recovers them byte for byte."""
    opts = {"repo": "/r", "python": "/p"}
    tokens = ["exec", "--", "echo", "a b'c", "$(id)", "x\ny"]
    cmd = remote._remote_cmd(opts, tokens)
    assert cmd == "cd /r && exec /p -m apple_kit " + shlex.join(tokens)
    assert shlex.split(cmd.split("-m apple_kit ", 1)[1]) == tokens


def test_info_cmd_exact_string():
    """_info_cmd emits the git-head/dirty-count/python-version probe."""
    opts = {"repo": "/r", "python": "/py"}
    assert remote._info_cmd(opts) == (
        "cd /r && printf '%s ' \"$(git rev-parse --short HEAD)\" "
        "\"$(git status --porcelain | wc -l | tr -d ' ')\" && "
        "/py -c 'import sys;print(sys.version.split()[0])'")


# --------------------------------------------------------------------------- ssh plumbing


def test_ssh_argv_shape():
    """_ssh_argv is ssh, the option block, the host, and the command last."""
    assert remote._ssh_argv("host", "cmd") == ["ssh", *remote._SSH_OPTS, "host", "cmd"]


# INTENDED-CHANGE: the hint names the ssh destination settings, not a private queueing tool.
def test_unreachable_message_and_code(capsys):
    """rc=255 prints the exact unreachable hint and returns 2."""
    assert remote._unreachable("mac") == 2
    assert capsys.readouterr().err.strip() == (
        "apple: ssh to mac failed (rc=255): Mac unreachable; check the ssh destination "
        "(--mac-host or KIT_APPLE_SSH_HOST)")


# --------------------------------------------------------------------------- _typecheck_files


@pytest.mark.parametrize("forwarded,expected", [
    (["toolchain", "typecheck"], []),
    (["toolchain", "typecheck", "--json"], []),
    (["toolchain", "typecheck", "--json", "a.swift"], ["a.swift"]),
    (["toolchain", "typecheck", "a.swift", "b.swift"], ["a.swift", "b.swift"]),
    (["toolchain", "typecheck", "--sdk", "iphoneos", "a.swift"], ["a.swift"]),
    (["toolchain", "typecheck", "--sdk=iphoneos", "a.swift"], ["a.swift"]),
    (["toolchain", "typecheck", "--files", "a.swift", "b.swift", "--sdk", "x", "c.swift"],
     ["a.swift", "b.swift", "c.swift"]),
    (["toolchain", "typecheck", "--files=a.swift"], ["a.swift"]),
    (["toolchain", "typecheck", "--files="], [""]),
    (["toolchain", "typecheck", "--files", "--sdk", "x"], []),  # list stops at next flag
    (["toolchain", "typecheck", "--files"], []),
    (["toolchain", "typecheck", "--unknown", "a.swift"], ["a.swift"]),
    (["toolchain", "typecheck", "--", "a.swift"], ["a.swift"]),
    (["toolchain", "typecheck", "--extra-args", "-a", "b", "c.swift"], ["b", "c.swift"]),
    (["toolchain", "typecheck", "--target", "--files", "a.swift"], ["a.swift"]),
    (["toolchain", "doctor"], None),
    (["toolchain", "doctor", "--json"], None),
    (["exec", "--", "ls"], None),
    ([], None),
    (["Toolchain", "typecheck"], None),
    (["toolchain"], None),
])
def test_typecheck_files_parses_the_typecheck_call(forwarded, expected):
    """_typecheck_files returns the positional/--files file list, or None for other verbs."""
    assert remote._typecheck_files(forwarded) == expected


def test_typecheck_files_value_flag_eats_next_token_silently():
    """A value flag at the end conceptually consumes nothing; its value is a lone flag skipped."""
    assert remote._typecheck_files(["toolchain", "typecheck", "--cwd", "--files",
                                    "a.swift"]) == ["a.swift"]


# --------------------------------------------------------------------------- _check_upload


@pytest.fixture
def in_tmp(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_check_upload_ok_returns_paths(in_tmp):
    """Relative regular files are returned as local Paths in order."""
    (in_tmp / "a.swift").write_text("x")
    (in_tmp / "s b.swift").write_text("y")
    paths = remote._check_upload(["a.swift", "s b.swift"])
    assert paths == [Path("a.swift"), Path("s b.swift")]


def test_check_upload_empty_list_ok(in_tmp):
    """No files is allowed: an empty upload validates."""
    assert remote._check_upload([]) == []


@pytest.mark.parametrize("name", ["/abs.swift", "../x.swift", "a/../b.swift", "a/../../b.swift",
                                  "..", "../", "x/.."])
def test_check_upload_rejects_bad_paths(name, in_tmp):
    """Absolute paths and any '..' path part are refused with the same message."""
    with pytest.raises(remote.RemoteError) as e:
        remote._check_upload([name])
    assert str(e.value) == (f"apple: typecheck file must be a relative path without '..': {name}")


def test_check_upload_empty_name_rejected(in_tmp):
    """An empty file name hits the relative-path refusal with a blank name."""
    with pytest.raises(remote.RemoteError) as e:
        remote._check_upload([""])
    assert str(e.value) == "apple: typecheck file must be a relative path without '..': "


def test_check_upload_missing_file(in_tmp):
    """A name that is not a regular file has its own message."""
    with pytest.raises(remote.RemoteError) as e:
        remote._check_upload(["gone.swift"])
    assert str(e.value) == "apple: typecheck file not found or not a regular file: gone.swift"


def test_check_upload_directory_rejected(in_tmp):
    """Directories fail the regular-file check."""
    (in_tmp / "d").mkdir()
    with pytest.raises(remote.RemoteError, match="not found or not a regular file: d"):
        remote._check_upload(["d"])


def test_check_upload_size_edge(in_tmp):
    """Exactly 5 MB across two files passes; one byte over fails naming the file."""
    (in_tmp / "a.swift").write_bytes(b"x" * (5 * 1024 * 1024))
    assert remote._check_upload(["a.swift"])
    (in_tmp / "b.swift").write_bytes(b"y")
    with pytest.raises(remote.RemoteError, match=r"exceeds 5 MB at: b.swift"):
        remote._check_upload(["a.swift", "b.swift"])


def test_check_upload_unicode_and_spaces_names_ok(in_tmp):
    """Unicode and spaced file names pass when present as regular files."""
    (in_tmp / "zhong 中.swift").write_text("x")
    (in_tmp / "a b.swift").write_text("y")
    assert remote._check_upload(["zhong 中.swift", "a b.swift"])


# --------------------------------------------------------------------------- _tar_bytes


def test_tar_bytes_roundtrip_contents(in_tmp, monkeypatch):
    """The upload is a gzip tar named by the file's own posix path with its content."""
    monkeypatch.chdir(in_tmp)
    (in_tmp / "a.swift").write_text("hi")
    (in_tmp / "sub").mkdir()
    (in_tmp / "sub" / "b.swift").write_text("yo")
    data = remote._tar_bytes([Path("a.swift"), Path("sub") / "b.swift"])
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        assert tar.getnames() == ["a.swift", "sub/b.swift"]
        assert tar.extractfile("a.swift").read() == b"hi"


def test_tar_bytes_is_gzip_compressed(in_tmp, monkeypatch):
    """The magic bytes show gzip header bytes 1f 8b."""
    monkeypatch.chdir(in_tmp)
    (in_tmp / "a.swift").write_bytes(b"0" * 10000)
    data = remote._tar_bytes([Path("a.swift")])
    assert len(data) < 10000 and data[:2] == b"\x1f\x8b"


# --------------------------------------------------------------------------- _is_cwd_option


@pytest.mark.parametrize("tok,expected", [
    ("--cwd", True), ("--cw", True), ("--c", True), ("--cwd=x", True), ("--cw=x", True),
    ("--cdu", False), ("--cdw", False), ("--cx", False), ("--cwds", False), ("cwd", False),
    ("--", False), ("--cd", False), ("--cworkflow", False), ("--cdw=1", False),
])
def test_is_cwd_option_prefixes(tok, expected):
    """Any prefix of --cwd with at least three characters counts (argparse abbreviation rule)."""
    assert remote._is_cwd_option(tok) is expected


# --------------------------------------------------------------------------- _typecheck_app_flag


@pytest.mark.parametrize("forwarded,expected", [
    (["toolchain", "typecheck", "--app", "p"], "p"),
    (["toolchain", "typecheck", "--app=p"], "p"),
    (["toolchain", "typecheck", "--app", "p", "--sdk", "x"], "p"),
    (["toolchain", "typecheck"], None),
    (["toolchain", "typecheck", "--app"], None),  # dangling --app is not detected
    (["toolchain", "typecheck", "--app="], ""),
    (["toolchain", "typecheck", "--appx", "p"], None),
    (["toolchain", "typecheck", "--app", "p", "--", "--app", "later"], "p"),
    (["toolchain", "typecheck", "--", "--app", "x"], None),
    (["toolchain", "doctor", "--app", "p"], None),
    (["--json", "toolchain", "typecheck", "--app=p"], "p"),
])
def test_typecheck_app_flag_forms(forwarded, expected):
    """The --app value on a typecheck call is returned for both = and next-token spellings."""
    assert remote._typecheck_app_flag(forwarded) == expected


@pytest.mark.parametrize("forwarded,expected", [
    (["toolchain", "typecheck", "--dirty"], True),
    (["toolchain", "typecheck", "--dirty=true"], False),  # exact token only
    (["toolchain", "typecheck", "--dirty", "--", "--dirty"], True),
    (["toolchain", "typecheck", "--", "--dirty"], False),
    (["toolchain", "typecheck"], False),
    (["toolchain", "doctor", "--dirty"], True),  # the verb is not checked (quirk)
    ([], False),
])
def test_typecheck_has_dirty(forwarded, expected):
    """--dirty is an exact token searched only before --, regardless of the verb."""
    assert remote._typecheck_has_dirty(forwarded) is expected


# --------------------------------------------------------------------------- _collect_dirty_swift_files


@pytest.fixture
def git_repo(tmp_path, monkeypatch):
    (tmp_path / "apps/ios/A").mkdir(parents=True)
    (tmp_path / "clients").mkdir()
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _dirty(monkeypatch, entries, rc=0):
    """Run _collect_dirty_swift_files with a stubbed git status -z output."""
    raw = "".join(e if e.endswith("\0") else e + "\0" for e in entries)

    def run(cmd, **kwargs):
        assert cmd[:2] == ["git", "status"]
        return subprocess.CompletedProcess(cmd, rc, raw.encode(), "")
    monkeypatch.setattr(remote.subprocess, "run", run)
    return remote._collect_dirty_swift_files()


def test_collect_dirty_names_and_files_only(git_repo, monkeypatch):
    """Modified Swift and manifest paths are returned once, in order, only if they exist."""
    (git_repo / "apps/ios/A/S.swift").write_text("x")
    (git_repo / "Package.swift").write_text("pkg")
    result = _dirty(monkeypatch, [" M apps/ios/A/S.swift", "?? Package.swift"])
    assert result == ["apps/ios/A/S.swift", "Package.swift"]


def test_collect_dirty_missing_file_not_listed(git_repo, monkeypatch):
    """A status line whose path does not exist on disk is dropped."""
    assert _dirty(monkeypatch, [" M apps/ios/A/Ghost.swift"]) == []


@pytest.mark.parametrize("path", [
    "apps/ios/Vendor/WebRTC/B.swift", "apps/x/.build/checks/C.swift",
    "clients/y/.build/D.swift", "a/.build/b/Package.swift",
])
def test_collect_dirty_vendor_and_build_skipped(git_repo, monkeypatch, path):
    """Vendor and .build paths never reach the upload set."""
    assert _dirty(monkeypatch, [f" M {path}"]) == []


@pytest.mark.parametrize("kind,entry,expected", [
    ("root package", "?? Package.swift", True),
    ("nested package", "M  apps/ios/PaperNotes/Package.swift", True),
    ("bundled package", "?? apps/ios/x/Package.swift", True),
    ("project yml", "?? clients/h/project.yml", True),
    ("root project yml", "M  project.yml", True),
    ("xyz file", " M notes.txt", False),
    ("py file", "?? tools/x.py", False),
    ("swiftish name", " M notswift.txt.swift.bak", False),
])
def test_collect_dirty_extension_filter(kind, entry, expected, git_repo, monkeypatch):
    """Only Swift files, Package.swift and project.yml qualify (and must exist on disk)."""
    path = entry.split(" ", 2)[2] if " " in entry[3:] else entry[3:]
    p = git_repo / path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("x")
    found = _dirty(monkeypatch, [entry])
    assert (found != []) is expected


def test_collect_dirty_rename_consumes_source_path(git_repo, monkeypatch):
    """A rename pair is stored destination-first; the second NUL field is the old name."""
    (git_repo / "clients/new.swift").write_text("x")
    (git_repo / "clients/old.swift").write_text("x")
    result = _dirty(monkeypatch, ["R  clients/new.swift", "clients/old.swift"])
    assert result == ["clients/new.swift"]


def test_collect_dirty_rc_nonzero_and_empty(git_repo, monkeypatch):
    """A failing or silent git status yields no files."""
    assert _dirty(monkeypatch, [" M a.swift"], rc=128) == []
    assert _dirty(monkeypatch, [], rc=0) == []


def test_collect_dirty_deduuplicates(git_repo, monkeypatch):
    """Duplicate paths collapse to one entry."""
    (git_repo / "apps/a.swift").write_text("x")
    assert _dirty(monkeypatch, [" M apps/a.swift", "M  apps/a.swift"]) == ["apps/a.swift"]


def test_collect_dirty_short_entries_ignored(git_repo, monkeypatch):
    """Entries under four chars (e.g. '' from trailing NUL) are skipped."""
    assert _dirty(monkeypatch, [" M x", ""]) == []


# --------------------------------------------------------------------------- overlay & typecheck commands


def _tc_cmd(forwarded):
    return remote._typecheck_cmd({"repo": "/r", "python": "/py"}, forwarded)


def _ovl_cmd(forwarded):
    return remote._typecheck_app_overlay_cmd({"repo": "/r", "python": "/py"}, forwarded)


def test_typecheck_cmd_exact_text():
    """The plain typecheck remote command has the canonical mktemp/tar/cd/PYTHONPATH shape."""
    cmd = _tc_cmd(["toolchain", "typecheck", "A.swift"])
    assert cmd.startswith('d=$(mktemp -d /tmp/apple-kit-tc.XXXXXX) && tar -xzf - -C "$d" && cd "$d" && ')
    assert 'PYTHONPATH=/r /py -m apple_kit toolchain typecheck' in cmd
    assert ' --cwd "$d" A.swift' in cmd
    assert cmd.endswith('; rc=$?; rm -rf "$d"; exit $rc')


def test_typecheck_cmd_strips_separate_cwd_pair():
    """--cwd <value> (and abbreviations) are removed from the head and the value with them."""
    assert ' --cwd "$d" ' in _tc_cmd(["toolchain", "typecheck", "--cwd", "/old", "A.swift"])
    body = _tc_cmd(["toolchain", "typecheck", "--cwd", "/old", "A.swift"])
    assert shlex.split(body.split("-m apple_kit ", 1)[1].split("; rc=$?")[0]) == \
        ["toolchain", "typecheck", "--cwd", "$d", "A.swift"]


def test_typecheck_cmd_keeps_token_order_after_insertion():
    """The forced --cwd is inserted right after 'typecheck'; the rest keeps argv order."""
    body = _tc_cmd(["toolchain", "typecheck", "A.swift", "B.swift", "--sdk", "ios"])
    argv = shlex.split(body.split("-m apple_kit ", 1)[1].split("; rc=$?")[0].replace('"$d"', "D"))
    assert argv == ["toolchain", "typecheck", "--cwd", "D", "A.swift", "B.swift", "--sdk", "ios"]


def test_typecheck_cmd_equals_cwd_form():
    """--cwd=/x takes the '=' path and only advances one slot."""
    body = _tc_cmd(["toolchain", "typecheck", "--cwd=/old", "A.swift"])
    assert shlex.split(body.split("-m apple_kit ", 1)[1].split("; rc=$?")[0]) == \
        ["toolchain", "typecheck", "--cwd", "$d", "A.swift"]


def test_typecheck_cmd_separator_tail_preserved():
    """Tokens after -- ride along at the end verbatim."""
    body = _tc_cmd(["toolchain", "typecheck", "A.swift", "--", "--json"])
    argv = shlex.split(body.split("-m apple_kit ", 1)[1].split("; rc=$?")[0])
    assert argv[-3:] == ["A.swift", "--", "--json"]


def test_typecheck_app_overlay_cmd_exact_text():
    """The --app overlay command unpacks the tar and injects --overlay rather than --cwd."""
    cmd = _ovl_cmd(["toolchain", "typecheck", "--app", "p", "A.swift"])
    assert cmd.startswith('d=$(mktemp -d /tmp/apple-kit-tc.XXXXXX) && tar -xzf - -C "$d" && ')
    assert "cd /r && /py -m apple_kit toolchain typecheck --overlay \"$d\" --app p A.swift" in cmd
    assert cmd.endswith("; rc=$?; rm -rf \"$d\"; exit $rc")


def test_typecheck_app_overlay_cmd_removes_cwd_and_overlay_options():
    """--cwd pairs and --overlay/--overlay= options are dropped from the head."""
    body = _ovl_cmd(["toolchain", "typecheck", "--app", "p", "--cwd", "/x", "--overlay", "/y",
                     "--overlay=/z", "A.swift"])
    argv = shlex.split(body.split("-m apple_kit ", 1)[1].split("; rc=$?")[0])
    assert argv == ["toolchain", "typecheck", "--overlay", "$d", "--app", "p", "A.swift"]


def test_typecheck_overlay_repo_uses_dollar_home():
    """The overlay path expands through "$HOME" on the Mac side."""
    cmd = remote._typecheck_app_overlay_cmd(
        {"repo": "~/rm", "python": "/py"}, ["toolchain", "typecheck", "--app", "p"])
    assert 'cd "$HOME"/' in cmd and cmd.count("rm") >= 1


def test_typecheck_non_app_typecheck_uses_pythonpath():
    """Without --app the PYTHONPATH form is used instead of the overlay form."""
    cmd = _tc_cmd(["toolchain", "typecheck", "A.swift"])
    assert "PYTHONPATH=" in cmd and "--overlay" not in cmd


# --------------------------------------------------------------------------- _mac_info (ssh)


class FakeRunner:
    def __init__(self, results=None, scp_creates=True):
        self.calls = []
        self.results = list(results or [])
        self.scp_creates = scp_creates

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if argv[0] == "scp":
            Path(argv[-1]).write_text("pulled")
            return subprocess.CompletedProcess(argv, 0 if self.scp_creates else 1, "", "")
        if "test -f" in argv[-1]:
            # the remote path probe: report the path itself as its real path
            return subprocess.CompletedProcess(argv, 0, argv[-1].rsplit(" ", 1)[-1] + "\n", "")
        if self.results:
            return self.results.pop(0)
        return subprocess.CompletedProcess(argv, 0, "", "")


def done(rc=0, out=""):
    return subprocess.CompletedProcess([], rc, out, "")


NO_ENV: dict = {}


def test_mac_info_prints_fields(capsys):
    """A healthy probe prints mac= / repo= / head= / dirty= / python=."""
    runner = FakeRunner([done(0, "abc1234 3 3.13.1\n")])
    assert remote._mac_info({"host": "h", "repo": "~/repo", "python": "/py"}, runner) == 0
    assert capsys.readouterr().out.strip() == "mac=h repo=~/repo head=abc1234 dirty=3 python=3.13.1"


def test_mac_info_uses_ssh_and_devnull_stdin():
    """The probe is one ssh call with stdin detached."""
    runner = FakeRunner([done(0, "a b c")])
    remote._mac_info({"host": "h", "repo": "/r", "python": "/py"}, runner)
    argv, kwargs = runner.calls[0]
    assert argv[0] == "ssh" and argv[-2] == "h" and "git rev-parse --short HEAD" in argv[-1]
    assert "apple_kit" not in argv[-1]
    assert kwargs["stdin"] is subprocess.DEVNULL and kwargs["text"] is True


@pytest.mark.parametrize("stdout,rc,expected", [
    ("a b", 0, 1), ("", 0, 1), ("a b c", 3, 3), ("", 7, 7), ("", 0, 1),
])
def test_mac_info_failures(stdout, rc, expected, capsys):
    """Bad output or a non-zero rc prints one failure line and returns rc (or 1 for rc=0)."""
    runner = FakeRunner([done(rc, stdout)])
    assert remote._mac_info({"host": "h", "repo": "/r", "python": "/py"}, runner) == expected
    err = capsys.readouterr().err.strip()
    if rc == 255:
        assert "unreachable" in err
    elif expected == 1:
        assert err == "apple: mac info failed on h (rc=0)"


def test_mac_info_unreachable(capsys):
    """rc=255 from the info probe maps to the shared unreachable message."""
    runner = FakeRunner([done(255)])
    assert remote._mac_info({"host": "h", "repo": "/r", "python": "/py"}, runner) == 2
    assert "ssh to h failed (rc=255)" in capsys.readouterr().err


# --------------------------------------------------------------------------- _parse_receipt


@pytest.mark.parametrize("stdout,expected", [
    ('{"command":"x"}', {"command": "x"}),
    ("noise\n{\"command\":\"x\"}", {"command": "x"}),
    ('{"a":1}\n{"command":"y"}', {"command": "y"}),
    ('{"command":"x"} trailing garbage', {"command": "x"}),
    ('  \n{"command":"x"}\n', {"command": "x"}),
    ('{"nested":{"command":"deep"}}', None),  # "command" is checked on the top level only
    ('{"command":"x"}\nnope\n{"command":"z"}', {"command": "z"}),
    ("[1,2]", None),
    ("no braces", None),
    ("", None),
    ("{\"broken", None),
    ('{"exit_code":1}', None),  # dict without "command" is skipped
    ('{"command":12}', {"command": 12}),
])
def test_parse_receipt_selection(stdout, expected):
    """The last line-leading JSON object containing 'command' wins."""
    assert remote._parse_receipt(stdout) == expected


def test_parse_receipt_requires_line_start():
    """Objects not at a line start (leading spaces) are not candidates."""
    assert remote._parse_receipt('   {"command":"x"}') is None


def test_parse_receipt_multiline_object():
    """An indent-2 receipt printed across lines still parses."""
    obj = {"command": "mac shot", "exit_code": 0}
    text = "prefix\n" + json.dumps(obj, indent=2)
    assert remote._parse_receipt(text) == obj


def test_parse_receipt_last_wins_over_invalid():
    """An unparsable later candidate does not stop the scan of earlier lines."""

    stdout = '{"command":"good"}\n{bad json'
    assert remote._parse_receipt(stdout) == {"command": "good"}


# --------------------------------------------------------------------------- _pullable / _pull_wanted


@pytest.mark.parametrize("path,expected", [
    ("/Users/u/Library/Logs/apple-kit/x/shot.png", True),
    ("/Users/u/Library/Caches/apple-kit/x/y.log", True),
    ("/Users/USER/Library/Logs/apple-kit", False),  # bare dir lacks the trailing slash
    ("/Users/u/Library/Logs/other/x", False),
    ("/Users/u/Library/Logs/apple-kitx/y", False),
    ("/etc/passwd", False),
    ("relative/path", False),
    (None, False), (12, False), (True, False), (True, False), ([], False),
    ("/Users/u/Library/Logs/apple-kit/a/../id_rsa", False),
    ("/Users/u/Library/Logs/apple-kit/..", False),
    ("/Users/u/Library/Logs/apple-kit/a b/c", False),  # space is outside the safe charset
    ("/Users/u/Library/Logs/apple-kit/邮", False),  # unicode outside the safe charset
    ("/Users/u/Library/Logs/apple-kit/to/\\evil", False),
    ("/Users/u/Library/Logs/apple-kit/see\nnewline", False),
])
def test_pullable_allow_list(path, expected):
    """Only regular, safe, relative-looking paths under the app log/cache roots pull."""
    assert remote._pullable(path) is expected


@pytest.mark.parametrize("receipt,expected", [
    ({}, []),
    ({"artefacts": None}, []),
    ({"artefacts": ["/Users/u/Library/Logs/apple-kit/a"]}, ["/Users/u/Library/Logs/apple-kit/a"]),
    ({"stages": []}, []),
    ({"stages": [{"log_path": "lp"}, {"name": "reshape"}]}, ["lp", None]),
    ({}, []),
    ({"artefacts": "str", "stages": "str"}, ["s", "t", "r"]),
])
def test_pull_wanted_receipt_keys(receipt, expected):
    """Artefacts and per-stage log_path are gathered unfiltered (dedupe/filter is the caller's job)."""
    assert remote._pull_wanted(receipt) == expected


# --------------------------------------------------------------------------- _local_name


def test_local_name_first_choice(tmp_path):
    """The first candidate is just dest/base."""
    p = remote._local_name(tmp_path / "dest", "a.png")
    assert p.parent == tmp_path / "dest" and p.name == "a.png"


@pytest.mark.parametrize("existing,expected", [
    ([], "a.png"),
    (["a.png"], "2-a.png"),
    (["a.png", "2-a.png"], "3-a.png"),
    (["2-a.png"], "a.png"),
])
def test_local_name_columnised(existing, expected, tmp_path):
    """Collisions bump the number prefix until free."""
    for name in existing:
        (tmp_path / name).write_text("x")
    assert remote._local_name(tmp_path, "a.png").name == expected


# --------------------------------------------------------------------------- _summary


def _rcpt(**over):
    receipt = {"ok": True, "command": "mac tree",
               "stages": [{"name": "probe", "status": "passed", "duration_s": 1.25, "detail": "fine"}],
               "artefacts": []}
    receipt.update(over)
    return receipt


@pytest.mark.parametrize("status,mark", [("passed", "✓"), ("failed", "✗"), ("blocked", "⊘"),
                                         ("skipped", "·"), ("weird", "?"), (None, "?")])
def test_summary_status_marks(status, mark):
    """Stage statuses map to their glyphs; unknown statuses fall back to '?'."""
    receipt = _rcpt(stages=[{"name": "s", "status": status, "duration_s": 0.0, "detail": ""}])
    lines = remote._summary(receipt, {}).splitlines()
    assert lines[0] == "OK  mac tree"
    assert lines[1].startswith(f"  {mark} ")


def test_summary_ok_and_fail_labels():
    """ok toggles the OK/FAIL banner."""
    assert remote._summary(_rcpt(ok=True), {}).splitlines()[0] == "OK  mac tree"
    assert remote._summary(_rcpt(ok=False), {}).splitlines()[0] == "FAIL  mac tree"


def test_summary_formats_duration_and_detail():
    """Duration is a right-aligned one-decimal float; missing 最近 detail is blank."""
    receipt = _rcpt(stages=[{"name": "u", "status": "passed", "duration_s": None, "detail": "d"}])
    line = remote._summary(receipt, {}).splitlines()[1]
    assert line == f"  ✓ {'u':<14} {'  0.0':>7}s  d"


def test_summary_no_detail_key():
    """A stage without 'detail' renders an empty tail (key get with default '')."""
    receipt = _rcpt(stages=[{"name": "z", "status": "passed", "duration_s": 2.0}])
    assert remote._summary(receipt, {}).splitlines()[1].endswith("s  ")


def test_summary_lists_pulled_files():
    """Pulled local paths print as → lines in insertion order."""
    out = remote._summary({"ok": True, "command": "c", "stages": None},
                          {"a": "/d/one.png", "b": "/d/2-one.png"})
    assert out.splitlines()[1:] == ["  → /d/one.png", "  → /d/2-one.png"]


def test_summary_no_stages_prints_banner_only():
    """A receipt with no stages has exactly the banner line."""
    assert remote._summary({"ok": False, "command": "c", "stages": None}, {}) == "FAIL  c"


# --------------------------------------------------------------------------- _report_pull


def test_report_pull_json_mode(capsys):
    """JSON mode prints the receipt with a merged pulled map, indent-2."""
    receipt = {"command": "c", "exit_code": 0, "ok": True, "stages": [], "context": {}}
    pulled = {"remote": "/local"}
    rc = remote._report_pull(receipt, pulled, True, 99)
    data = json.loads(capsys.readouterr().out)
    assert data["pulled"] == pulled and data["command"] == "c" and rc == 0


def test_report_pull_text_prints_context_stdout_stderr(capsys):
    """Text mode appends non-empty context.stdout then context.stderr, both rstripped."""
    receipt = {"command": "c", "ok": True, "exit_code": 3, "stages": [],
               "context": {"stdout": "out\n\n", "stderr": "err\n"}}
    assert remote._report_pull(receipt, {}, False, 9) == 3
    assert capsys.readouterr().out == "OK  c\nout\nerr\n"


@pytest.mark.parametrize("exc,summary,expected_out", [
    ("ctx.stdout", "banner line", True),
    (None, "banner line", False),  # no context at all
])
def test_report_pull_text_context_variants(exc, summary, expected_out, capsys):
    """Missing or non-string context values print nothing extra."""
    ctx = {exc: "x\n"} if exc in ("ctx.stdout",) else {}
    receipt = {"command": "c", "ok": False, "exit_code": None, "stages": [], "context": ctx}
    rc = remote._report_pull(receipt, {}, False, 5)
    assert capsys.readouterr().out.splitlines()[0] == "FAIL  c"
    assert rc == 5  # non-int exit_code falls back to the ssh rc


def test_report_pull_text_skip_whitespace_context(capsys):
    """Whitespace-only stdout/stderr are suppressed."""
    receipt = {"command": "c", "ok": True, "exit_code": 0, "stages": [],
               "context": {"stdout": "  \n", "stderr": "\n"}}
    remote._report_pull(receipt, {}, False, 4)
    assert capsys.readouterr().out == "OK  c\n"


def test_report_pull_json_exit_code_bool_quirk():
    """A bool exit_code passes the isinstance(int) gate and is returned as-is (quirk)."""
    receipt = {"command": "c", "stages": [], "exit_code": True}
    rc = remote._report_pull(receipt, {}, True, 42)
    assert rc is True


def test_report_pull_float_exit_code_falls_back():
    """A float exit_code is not an int, so fallback rc is used."""
    receipt = {"command": "c", "stages": [], "exit_code": 3.0}
    assert remote._report_pull(receipt, {}, False, 11) == 11


# --------------------------------------------------------------------------- _prepare_forward / stream


def _runner_for_upload_check():
    calls = []

    def runner(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, "", "")
    runner.calls = calls
    return runner


def test_prepare_forward_plain_forward_stdin_devnull(in_tmp, monkeypatch):
    """Non-typecheck forwarding sets stdin=DEVNULL and the plain remote command, no input."""
    cmd, kwargs = remote._prepare_forward({"repo": "/r", "python": "/p"}, ["mac"], None)
    assert kwargs == {"check": False, "stdin": subprocess.DEVNULL}
    assert cmd == "cd /r && exec /p -m apple_kit mac"


def test_prepare_forward_typecheck_upload(in_tmp, monkeypatch):
    """A typecheck call uploads the tar via input= and uses the --cwd unpack command."""
    (in_tmp / "A.swift").write_text("let a=1")
    cmd, kwargs = remote._prepare_forward(
        {"repo": "/r", "python": "/p"}, ["toolchain", "typecheck", "A.swift"], None)
    assert isinstance(kwargs["input"], bytes)
    with tarfile.open(fileobj=io.BytesIO(kwargs["input"]), mode="r:gz") as tar:
        assert tar.getnames() == ["A.swift"]
    assert '--cwd "$d"' in cmd and "cd \"$d\"" in cmd


def test_prepare_forward_stdin_bytes_for_injection(in_tmp):
    """The injected tar builder wins and receives the validated path list."""
    (in_tmp / "A.swift").write_text("x")
    seen = {}

    def builder(paths):
        seen["paths"] = paths
        return b"BYTES"

    cmd, kwargs = remote._prepare_forward({"repo": "/r", "python": "/p"},
                                          ["toolchain", "typecheck", "A.swift"], builder)
    assert seen == {"paths": [Path("A.swift")]} and kwargs["input"] == b"BYTES"


def test_prepare_forward_app_with_files_uses_overlay(in_tmp):
    """--app typecheck with files uses the overlay command and still uploads."""
    (in_tmp / "A.swift").write_text("x")
    cmd, kwargs = remote._prepare_forward({"repo": "/r", "python": "/p"},
                                          ["toolchain", "typecheck", "--app", "p", "A.swift"], None)
    assert "--overlay \"$d\"" in cmd and isinstance(kwargs.get("input"), bytes)


def test_prepare_forward_app_without_files_plain(in_tmp):
    """--app with no files: plain remote command, stdin detached."""
    cmd, kwargs = remote._prepare_forward({"repo": "/r", "python": "/p"},
                                          ["toolchain", "typecheck", "--app", "p"], None)
    assert kwargs == {"check": False, "stdin": subprocess.DEVNULL}
    assert "--app p" in cmd


def test_prepare_forward_upload_refusal_raises(in_tmp):
    """Upload validation runs before any transport setup."""
    with pytest.raises(remote.RemoteError):
        remote._prepare_forward({"repo": "/r", "python": "/p"}, ["toolchain", "typecheck",
                                                                "/abs.swift"], None)


def test_forward_stream_rc_passthrough_and_unreachable(capsys):
    """_forward_stream returns the ssh rc; 255 becomes 2 with the hint."""
    runner = FakeRunner([done(5, "")])
    assert remote._forward_stream({"host": "h", "repo": "/r", "python": "/p"}, ["mac"], runner, None) == 5
    runner = FakeRunner([done(255)])
    assert remote._forward_stream({"host": "h", "repo": "/r", "python": "/p"}, ["mac"], runner, None) == 2
    assert "unreachable" in capsys.readouterr().err


def test_forward_stream_forwarded_tokens_no_json_added():
    """Stream mode forwards the argv verbatim: no --json appended."""
    runner = FakeRunner([done(0)])
    remote._forward_stream({"host": "h", "repo": "/r", "python": "/p"}, ["mac", "tree"], runner, None)
    assert runner.calls[0][0][-1].endswith("mac tree")


# --------------------------------------------------------------------------- ssh pull path


def test_forward_pull_scp_calls_and_json_added(tmp_path):
    """Pull mode appends --json once and scps only allow-listed paths in receipt order."""
    receipt = {"command": "mac", "ok": True, "exit_code": 0, "stages": [], "context": {},
               "artefacts": [
                   "/Users/u/Library/Logs/apple-kit/a/one.png",
                   "/Users/u/Library/Logs/apple-kit/../x",
                   "/Users/u/Library/Caches/apple-kit/2-one.png",
               ]}
    runner = FakeRunner([done(0, json.dumps(receipt))])
    dest = tmp_path / "pulled"
    assert remote.forward(["--pull", str(dest), "mac"], env=NO_ENV, runner=runner) == 0
    scp_calls = [c for c in runner.calls if c[0][0] == "scp"]
    assert [c[0] for c in scp_calls] == [
        ["scp", *remote._SCP_OPTS, "mac:/Users/u/Library/Logs/apple-kit/a/one.png", str(dest / "one.png")],
        ["scp", *remote._SCP_OPTS, "mac:/Users/u/Library/Caches/apple-kit/2-one.png", str(dest / "2-one.png")],
    ]
    assert scp_calls[0][1]["check"] is False


def test_forward_pull_scp_failure_message(tmp_path, capsys):
    """A failing scp prints one line per path and the file is absent from the summary."""
    receipt = {"command": "c", "ok": True, "exit_code": 0, "stages": [],
               "artefacts": ["/Users/u/Library/Logs/apple-kit/x.png"], "context": {}}
    runner = FakeRunner([done(0, json.dumps(receipt))], scp_creates=False)
    assert remote.forward(["--pull", str(tmp_path), "c"], env=NO_ENV, runner=runner) == 0
    assert "apple: scp of /Users/u/Library/Logs/apple-kit/x.png failed (rc=1)" in capsys.readouterr().err


def test_forward_pull_dest_made_with_parents(tmp_path):
    """The pull destination is created recursively."""
    receipt = {"command": "c", "ok": True, "exit_code": 0, "stages": [], "artefacts": [], "context": {}}
    runner = FakeRunner([done(0, json.dumps(receipt))])
    dest = tmp_path / "a" / "b"
    remote.forward(["--pull", str(dest), "c"], env=NO_ENV, runner=runner)
    assert dest.is_dir()


def test_forward_pull_json_dedup_in_output(tmp_path, capsys):
    """The same log path appearing twice pulls once; local_SEP name deduped."""
    receipt = {"command": "c", "ok": True, "exit_code": 0, "stages": [], "context": {},
               "artefacts": ["/Users/u/Library/Logs/apple-kit/a/x.png",
                             "/Users/u/Library/Logs/apple-kit/b/x.png"]}
    runner = FakeRunner([done(0, json.dumps(receipt))])
    remote.forward(["c", "--json", "--pull", str(tmp_path / "out")], env=NO_ENV, runner=runner)
    data = json.loads(capsys.readouterr().out)
    assert set(data["pulled"].values()) == {str(tmp_path / "out" / "x.png"),
                                            str(tmp_path / "out" / "2-x.png")}


def test_forward_pull_stage_logs_pulled_also(tmp_path):
    """Stage log_path entries are separate scp sources."""
    receipt = {"command": "c", "ok": True, "exit_code": 0, "context": {}, "artefacts": [],
               "stages": [{"name": "s", "status": "passed", "log_path":
                           "/Users/u/Library/Logs/apple-kit/j/s.log"}]}
    runner = FakeRunner([done(0, json.dumps(receipt))])
    remote.forward(["--pull", str(tmp_path), "c"], env=NO_ENV, runner=runner)
    assert any("s.log" in c[0][-2] for c in runner.calls if c[0][0] == "scp")


# INTENDED-CHANGE: Phase B non-goal — the Mac-jobs HTTPS transport (``remote_macjobs``), its
# ``_transport()`` selection and the ``worker log`` HTTPS fallback were removed; the secure shell
# forwarder is the only transport. Tests dropped here (each exercised a removed path):
#   test_select_transport_matrix, test_select_transport_invalid,
#   test_transport_env_error_wraps_as_remote_error, test_transport_injected_runner_counts_as_ssh,
#   test_transport_subprocess_runner_checks_which, test_transport_which_injection

# --------------------------------------------------------------------------- forward top level


def test_forward_rename_error_path_prints_one_line(capsys):
    """RemoteError from flag parsing is one stderr line, rc 2, no ssh call."""
    runner = FakeRunner()
    assert remote.forward(["--pull"], env=NO_ENV, runner=runner) == 2
    assert capsys.readouterr().err.strip() == "apple: --pull needs a value"
    assert runner.calls == []


def test_forward_local_path_warning_emitted(capsys, monkeypatch):
    """forward passes expanduser('~') into the local-path warning."""
    monkeypatch.setattr("os.path.expanduser", lambda p: "/home/w/x")
    runner = FakeRunner([done(0)])
    remote.forward(["/home/w/x"], env={}, runner=runner, which=lambda n: "/usr/bin/ssh")
    assert "path on this host" in capsys.readouterr().err


def test_forward_file_not_found_prints_ssh_missing(capsys, monkeypatch):
    """runner raising FileNotFoundError lands on the ssh-missing message, rc 2."""
    def boom(argv, **kwargs):
        raise FileNotFoundError
    monkeypatch.delenv("KIT_APPLE_TRANSPORT", raising=False)
    monkeypatch.delenv("KIT_APPLE_SSH_HOST", raising=False)
    monkeypatch.delenv("KIT_APPLE_REPO", raising=False)
    monkeypatch.delenv("KIT_APPLE_PYTHON", raising=False)
    monkeypatch.setenv("KIT_APPLE_TRANSPORT", "ssh")
    assert remote.forward(["mac"], runner=boom, env={}) == 2
    err = capsys.readouterr().err.strip().splitlines()
    assert err == ["apple: ssh binary not found on this host, so the Mac cannot be reached; "
                   "run this from remote-host or the Mac"]


# INTENDED-CHANGE: Phase B non-goal — the Mac-jobs HTTPS transport was removed, so its
# ``_mac_info_macjobs``, ``_pull_macjobs`` and ``_forward_macjobs`` paths are gone. Tests dropped
# here (each exercised a removed path):
#   test_mac_info_macjobs_success, test_mac_info_macjobs_failures,
#   test_mac_info_macjobs_strips_empty_lines, test_pull_macjobs_dedupes_and_filters,
#   test_pull_macjobs_unpullable_paths_never_requested, test_pull_macjobs_no_receipt_prints_stdout,
#   test_pull_macjobs_bad_rc_with_receipt_uses_receipt_code,
#   test_pull_macjobs_jobs_pull_receives_local_name_and_dest, test_forward_macjobs_plain_stream,
#   test_forward_macjobs_pull_without_json_appends_json, test_forward_macjobs_pull_with_json_keeps_argv,
#   test_forward_macjobs_no_pull_with_json, test_forward_macjobs_transport_error_is_one_line_rc2,
#   test_forward_macjobs_check_key_failure_worker_log,
#   test_forward_macjobs_check_key_failure_other_verbs_raise,
#   test_forward_macjobs_info_flag_routes_to_macjobs_info, test_forward_macjobs_upload_extra_files
