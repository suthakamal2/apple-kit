"""Tests for ``apple.toml`` parsing, credentials, receipts, locks and the lazy CLI dispatcher."""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from apple_kit import locks, project, receipt as receipt_mod
from apple_kit.cli import GROUPS, main
from apple_kit.project import (
    App,
    Project,
    ProjectError,
    SigningAudit,
    WatchApp,
    app,
    asc_credentials,
    asc_issuer,
    asc_key_id,
    asc_key_path,
    find_project_file,
    keychain_read,
    load_project,
    parse_project,
    redact,
    signing_args,
)
from apple_kit.receipt import BlockedError, Receipt

REPO_ROOT = Path(__file__).resolve().parents[1]

MINIMAL = """
schema = 1

[team]
id = "ABCDE12345"

[apps.demo]
bundle = "com.example.demo"
dir = "apps/demo"
project = "Demo.xcodeproj"
scheme = "Demo"
"""

FULL = """
schema = 1

[team]
id = "ABCDE12345"

[defaults]
device = "Phone"
simulator = "Sim"
configuration = "Release"
timeout_s = 120

[hostguard]
max_builds = 3
max_sims = 2
qos = "background"
disk_min_gb = 1.5

[remote]
host = "h.example.com"
user = "u"
path = "/srv"
port = 2222
identity = "id_x"

[apps.demo-app]
bundle = "com.example.demo"
dir = "apps/demo"
project = "Demo.xcodeproj"
scheme = "Demo"
process = "DemoProc"
product = "DemoProduct"
signing = "manual"
platforms = ["iOS", "watchOS", "macOS"]
watch = ["Sources", "Resources"]
build = "xcodegen"
model = "Resources/M.mlmodelc"
ota_target = "target"

[apps.demo-app.watch_app]
scheme = "Watch"
product = "Watch App"
bundle = "com.example.demo.watchkitapp"

[apps.demo-app.signing_audit]
expected_team = "ZZZZZ99999"
require_entitlements = ["a", "b"]
forbid_entitlements = ["c"]
profile_max_age_days = 30

[apps.second]
bundle = "com.example.second"
dir = "apps/second"
project = "Second.xcodeproj"
scheme = "Second"
"""


def _ns(rc: int = 0, out: str = "", err: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=rc, stdout=out, stderr=err)


# --- parsing -----------------------------------------------------------------


def test_valid_minimal():
    p = parse_project(MINIMAL)
    assert p.team_id == "ABCDE12345"
    assert p.root == Path(".")
    a = p.apps["demo"]
    assert isinstance(a, App)
    assert (a.bundle, a.dir, a.project, a.scheme) == ("com.example.demo", "apps/demo", "Demo.xcodeproj", "Demo")


def test_valid_full():
    p = parse_project(FULL)
    assert p.defaults == {"device": "Phone", "simulator": "Sim", "configuration": "Release", "timeout_s": 120}
    assert p.hostguard == {"max_builds": 3, "max_sims": 2, "qos": "background", "disk_min_gb": 1.5}
    assert p.remote == {"host": "h.example.com", "user": "u", "path": "/srv", "port": 2222, "identity": "id_x"}
    assert set(p.apps) == {"demo-app", "second"}
    a = p.apps["demo-app"]
    assert a.process == "DemoProc"
    assert a.product == "DemoProduct"
    assert a.signing == "manual"
    assert a.platforms == ("iOS", "watchOS", "macOS")
    assert a.watch == ("Sources", "Resources")
    assert a.build == "xcodegen"
    assert a.model == "Resources/M.mlmodelc"
    assert a.ota_target == "target"
    assert a.watch_app == WatchApp(scheme="Watch", product="Watch App", bundle="com.example.demo.watchkitapp")
    assert a.signing_audit == SigningAudit(
        expected_team="ZZZZZ99999", require_entitlements=("a", "b"), forbid_entitlements=("c",), profile_max_age_days=30
    )


def test_shipped_example_parses():
    text = (REPO_ROOT / "apple.toml.example").read_text(encoding="utf-8")
    p = parse_project(text)
    assert p.team_id == "ABCDE12345"
    a = p.apps["demo"]
    assert a.bundle == "com.example.demo"
    assert a.scheme == "Demo"
    assert a.watch_app is not None
    assert a.signing_audit is not None
    assert p.defaults and p.hostguard and p.remote


def test_defaults_applied():
    a = parse_project(MINIMAL).apps["demo"]
    assert a.process == "Demo"
    assert a.product == "Demo"
    assert a.signing == "asc-auto"
    assert a.platforms == ("iOS",)
    assert a.watch == ()
    assert a.build == "xcodebuild"
    assert a.model is None
    assert a.ota_target is None
    assert a.watch_app is None
    assert a.signing_audit is None


def test_signing_audit_defaults():
    p = parse_project(
        MINIMAL.replace("[apps.demo]", "[apps.demo.signing_audit]\nrequire_entitlements = []\n\n[apps.demo]")
    )
    audit = p.apps["demo"].signing_audit
    assert audit == SigningAudit(expected_team="ABCDE12345", require_entitlements=(), forbid_entitlements=(), profile_max_age_days=365)


def test_no_apps_allowed():
    p = parse_project('schema = 1\n[team]\nid = "ABCDE12345"\n')
    assert p.apps == {}


@pytest.mark.parametrize(
    "text",
    [
        MINIMAL.replace("schema = 1", "schema = 1\nbogus_key = 1"),
        MINIMAL.replace('id = "ABCDE12345"', 'id = "ABCDE12345"\nextra = "x"'),
        MINIMAL.replace('scheme = "Demo"', 'scheme = "Demo"\nunknown_app_key = true'),
    ],
)
def test_unknown_keys_rejected(text):
    with pytest.raises(ProjectError, match="unknown key"):
        parse_project(text)


@pytest.mark.parametrize("schema", ["", "schema = 2", 'schema = "1"'])
def test_bad_schema(schema):
    text = MINIMAL.replace("schema = 1", schema)
    with pytest.raises(ProjectError, match="schema"):
        parse_project(text)


def test_missing_team():
    with pytest.raises(ProjectError, match="team"):
        parse_project('schema = 1\n')


def test_team_table_not_a_table():
    with pytest.raises(ProjectError, match="team"):
        parse_project('schema = 1\nteam = "x"\n')


def test_bad_team_id():
    with pytest.raises(ProjectError, match="id"):
        parse_project(MINIMAL.replace('"ABCDE12345"', '"short"'))


@pytest.mark.parametrize("bundle", ['"nodot"', '"bad space.com"', '""'])
def test_bad_bundle(bundle):
    with pytest.raises(ProjectError, match="bundle"):
        parse_project(MINIMAL.replace('"com.example.demo"', bundle))


@pytest.mark.parametrize("d", ['"/abs/path"', '"apps/../escape"'])
def test_bad_dir(d):
    with pytest.raises(ProjectError, match="dir"):
        parse_project(MINIMAL.replace('"apps/demo"', d))


@pytest.mark.parametrize(
    ("line", "match"),
    [
        ('signing = "auto"', "signing"),
        ('platforms = ["iOS", "Android"]', "platforms"),
        ("platforms = []", "platforms"),
        ('build = "default"', "build"),
    ],
)
def test_bad_enum_values(line, match):
    text = MINIMAL.replace('[apps.demo]\n', f"[apps.demo]\n{line}\n")
    assert line not in MINIMAL
    with pytest.raises(ProjectError, match=match):
        parse_project(text)


def test_bad_watch_app_missing_field():
    text = MINIMAL + '\n[apps.demo.watch_app]\nscheme = "W"\nproduct = "WP"\n'
    with pytest.raises(ProjectError, match="bundle"):
        parse_project(text)


def test_wrong_types():
    with pytest.raises(ProjectError, match="timeout_s"):
        parse_project(MINIMAL + "\n[defaults]\ntimeout_s = 0\n")
    with pytest.raises(ProjectError, match="scheme"):
        parse_project(MINIMAL.replace('scheme = "Demo"', "scheme = 3"))


def test_bad_slug():
    with pytest.raises(ProjectError, match="slug"):
        parse_project(MINIMAL.replace("[apps.demo]", "[apps.Demo]"))


def test_invalid_toml():
    with pytest.raises(ProjectError, match="TOML"):
        parse_project("schema = = 1")


# --- discovery / loading -----------------------------------------------------


def test_find_project_file_walks_up(tmp_path, monkeypatch):
    monkeypatch.delenv(project.PROJECT_ENV, raising=False)
    (tmp_path / "apple.toml").write_text(MINIMAL)
    nested = tmp_path / "a" / "b" / "c"
    nested.mkdir(parents=True)
    assert find_project_file(nested) == tmp_path / "apple.toml"
    assert find_project_file(tmp_path) == tmp_path / "apple.toml"


def test_find_project_file_none(tmp_path, monkeypatch):
    monkeypatch.delenv(project.PROJECT_ENV, raising=False)
    assert find_project_file(tmp_path) is None


def test_find_project_file_env_wins(tmp_path, monkeypatch):
    (tmp_path / "apple.toml").write_text(MINIMAL)
    other = tmp_path / "elsewhere.toml"
    other.write_text(MINIMAL)
    monkeypatch.setenv(project.PROJECT_ENV, str(other))
    assert find_project_file(tmp_path) == other
    monkeypatch.setenv(project.PROJECT_ENV, str(tmp_path / "missing.toml"))
    assert find_project_file(tmp_path) == tmp_path / "apple.toml"


def test_load_project(tmp_path, monkeypatch):
    monkeypatch.delenv(project.PROJECT_ENV, raising=False)
    path = tmp_path / "apple.toml"
    path.write_text(MINIMAL)
    p = load_project(path)
    assert p.path == path
    assert p.root == tmp_path


def test_load_project_missing(tmp_path, monkeypatch):
    monkeypatch.delenv(project.PROJECT_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ProjectError, match="no apple.toml found"):
        load_project()


# --- app() -------------------------------------------------------------------


def test_app_lookup_and_normalisation():
    p = parse_project(MINIMAL)
    assert app(p, "demo").slug == "demo"
    # input with dashes removed matches the stored key (the _ref semantics)
    assert app(p, "de-mo").slug == "demo"


def test_app_compacted_input_matches_stored_slug():
    p = parse_project(FULL)
    assert app(p, "demo-app").slug == "demo-app"


def test_app_slug_without_dashes_matches():
    text = MINIMAL.replace("[apps.demo]", "[apps.myapp]")
    p = parse_project(text)
    assert app(p, "my-app").slug == "myapp"


def test_app_unknown_lists_slugs():
    p = parse_project(FULL)
    with pytest.raises(ProjectError) as ei:
        app(p, "nope")
    assert "demo-app" in str(ei.value) and "second" in str(ei.value)


# --- credentials -------------------------------------------------------------


def test_keychain_read_ok():
    seen = {}

    def runner(cmd, **kw):
        seen["cmd"], seen["kw"] = cmd, kw
        return _ns(0, "VALUE\n")

    assert keychain_read("ACC", runner=runner) == "VALUE"
    assert seen["cmd"] == ["/usr/bin/security", "find-generic-password", "-s", "dev.applekit.asc", "-a", "ACC", "-w"]
    assert seen["kw"]["capture_output"] is True and seen["kw"]["text"] is True and seen["kw"]["timeout"] == 15


@pytest.mark.parametrize("rc,out", [(44, ""), (0, ""), (0, "   \n")])
def test_keychain_read_misses(rc, out):
    assert keychain_read("ACC", runner=lambda *a, **k: _ns(rc, out)) is None


def test_keychain_read_oserror():
    def runner(*a, **k):
        raise OSError("no security")

    assert keychain_read("ACC", runner=runner) is None


def test_keychain_read_timeout():
    def runner(*a, **k):
        raise subprocess.TimeoutExpired("security", 15)

    assert keychain_read("ACC", runner=runner) is None


def test_keychain_read_non_darwin_without_runner(monkeypatch):
    monkeypatch.setattr(project.sys, "platform", "linux")

    def boom(*a, **k):
        raise AssertionError("must not shell out")

    monkeypatch.setattr(project.subprocess, "run", boom)
    assert keychain_read("ACC") is None


def test_asc_issuer_keychain_then_env(monkeypatch):
    monkeypatch.setenv("ASC_ISSUER_ID", "env-issuer")
    assert asc_issuer(runner=lambda *a, **k: _ns(0, "kc-issuer")) == "kc-issuer"
    monkeypatch.delenv("ASC_ISSUER_ID")
    assert asc_issuer(runner=lambda *a, **k: _ns(44, "")) is None


def test_asc_key_id_env_fallback(monkeypatch):
    monkeypatch.setenv("ASC_KEY_ID", "env-key")
    assert asc_key_id(runner=lambda *a, **k: _ns(44, "")) == "env-key"
    assert asc_key_id(runner=lambda *a, **k: _ns(0, "kc-key")) == "kc-key"


def test_asc_key_path(tmp_path, monkeypatch):
    monkeypatch.delenv("ASC_PRIVATE_KEY_PATH", raising=False)
    assert asc_key_path(None) is None
    assert asc_key_path("KEY123").name == "AuthKey_KEY123.p8"
    custom = tmp_path / "k.p8"
    monkeypatch.setenv("ASC_PRIVATE_KEY_PATH", str(custom))
    assert asc_key_path("KEY123") == custom


def test_asc_credentials_happy_and_missing(tmp_path, monkeypatch):
    key = tmp_path / "AuthKey_KID777.p8"
    monkeypatch.setenv("ASC_PRIVATE_KEY_PATH", str(key))
    p = parse_project(MINIMAL)
    monkeypatch.setenv("ASC_ISSUER_ID", "issuer-1")
    monkeypatch.setenv("ASC_KEY_ID", "KID777")
    assert asc_credentials(p, runner=lambda *a, **k: _ns(44, "")) is None  # key file absent
    key.write_text("fake")
    creds = asc_credentials(p, runner=lambda *a, **k: _ns(44, ""))
    assert creds == {"key_id": "KID777", "issuer": "issuer-1", "key_path": str(key), "team": "ABCDE12345"}


def test_asc_credentials_missing_issuer(tmp_path, monkeypatch):
    monkeypatch.delenv("ASC_ISSUER_ID", raising=False)
    monkeypatch.setenv("ASC_KEY_ID", "KID777")
    assert asc_credentials(parse_project(MINIMAL), runner=lambda *a, **k: _ns(44, "")) is None


CREDS = {"key_id": "K1", "issuer": "ISS", "key_path": "/k.p8", "team": "T1"}


def test_signing_args():
    assert signing_args("manual", None) == []
    assert signing_args("manual", CREDS) == []
    args = signing_args("asc-auto", CREDS)
    assert args[0] == "-allowProvisioningUpdates"
    assert "DEVELOPMENT_TEAM=T1" in args
    assert args[args.index("-authenticationKeyIssuerID") + 1] == "ISS"
    with pytest.raises(ValueError, match="unknown signing mode"):
        signing_args("adhoc", CREDS)
    with pytest.raises(ValueError, match="ASC credentials"):
        signing_args("asc-auto", None)


def test_redact():
    cmd = ["xcodebuild", "-authenticationKeyIssuerID", "ISS", "ISS"]
    assert redact(cmd, CREDS) == ["xcodebuild", "-authenticationKeyIssuerID", "<redacted>", "<redacted>"]
    assert redact(cmd, None) == cmd


FAKE_TEAM = "ABCDE12345"
_ID_LIKE = re.compile(r"\b[A-Z0-9]{10}\b")


def test_no_hardcoded_ids():
    """The shipped example must carry only the fake team id, and no other id-like token."""
    text = (REPO_ROOT / "apple.toml.example").read_text(encoding="utf-8")
    tokens = set(_ID_LIKE.findall(text))
    tokens.discard(FAKE_TEAM)
    assert tokens == set(), f"unexpected id-like tokens in example: {sorted(tokens)}"


# --- receipts ----------------------------------------------------------------


def test_receipt_exit_codes(tmp_path, monkeypatch):
    monkeypatch.setattr(receipt_mod, "EVIDENCE_ROOT", tmp_path)
    r = Receipt(command="demo")
    assert r.exit_code == 1
    r.add("a", "passed")
    assert r.ok and r.exit_code == 0
    r.add("b", "skipped")
    assert r.ok
    r.add("c", "failed")
    assert not r.ok and r.exit_code == 1
    r2 = Receipt(command="demo")
    r2.add("a", "blocked")
    assert r2.exit_code == 2 and not r2.ok
    r2.add("b", "skipped")
    assert r2.exit_code == 2
    r2.add("c", "failed")
    assert r2.exit_code == 1
    r3 = Receipt(command="demo")
    r3.add("a", "blocked")
    r3.add("b", "passed")
    assert r3.exit_code == 2


def test_receipt_stage_swallows(tmp_path, monkeypatch):
    monkeypatch.setattr(receipt_mod, "EVIDENCE_ROOT", tmp_path)
    r = Receipt(command="x")
    with r.stage("boom"):
        raise RuntimeError("nope")
    with r.stage("block"):
        raise BlockedError("locked")
    with r.stage("fine") as st:
        st.data["k"] = 1
    assert [s.status for s in r.stages] == ["failed", "blocked", "passed"]
    assert "RuntimeError: nope" in r.stages[0].detail
    assert r.stages[1].detail == "locked"
    assert r.failed


def test_receipt_json_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(receipt_mod, "EVIDENCE_ROOT", tmp_path)
    r = Receipt(command="my cmd")
    r.add("a", "passed", "all good", n=2)
    r.artefacts.append("/some/where")
    d = json.loads(r.to_json())
    assert d == r.to_dict()
    assert d["stages"][0]["data"] == {"n": 2}
    ev = r.evidence_dir()
    assert ev.parent == tmp_path
    assert ev.name.endswith("-my-cmd")
    assert "→ /some/where" in r.summary()


def test_receipt_module_field_names():
    import dataclasses

    names = [f.name for f in dataclasses.fields(Receipt)]
    assert names == ["command", "stages", "context", "artefacts", "_evidence"]


# --- locks -------------------------------------------------------------------


def test_hold_mutual_exclusion(tmp_path, monkeypatch):
    monkeypatch.setattr(locks, "LOCK_DIR", tmp_path)
    with locks.hold("sim:x", timeout=1, note="first"):
        assert "pid=" in locks.holder("sim:x")
        assert locks.holder("never-taken") == "?"
        err = []

        def contender():
            try:
                with locks.hold("sim:x", timeout=0.2, poll=0.02):
                    err.append("acquired?")
            except locks.LockTimeout as e:
                err.append(e)

        t = threading.Thread(target=contender)
        t.start()
        t.join(5)
        assert not t.is_alive()
        assert isinstance(err[0], locks.LockTimeout)
        assert "busy" in str(err[0])
    # lock released: can take it again immediately
    with locks.hold("sim:x", timeout=0):
        pass


# --- cli ---------------------------------------------------------------------


def test_cli_json_blocked_group(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(receipt_mod, "EVIDENCE_ROOT", tmp_path)
    # a group whose module does not exist, so the test does not depend on which units have shipped
    monkeypatch.setitem(GROUPS, "ghost", ("ghost_module_not_shipped", "test only"))
    assert main(["--json", "ghost"]) == 2
    d = json.loads(capsys.readouterr().out)
    assert d["exit_code"] == 2
    loads = [s for s in d["stages"] if s["name"] == "load"]
    assert loads and loads[0]["status"] == "blocked"
    assert d["artefacts"] and Path(d["artefacts"][0]).name == "receipt.json"
    assert Path(d["artefacts"][0]).is_file()


def test_cli_text_blocked_group(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(receipt_mod, "EVIDENCE_ROOT", tmp_path)
    monkeypatch.setitem(GROUPS, "ghost", ("ghost_module_not_shipped", "test only"))
    assert main(["ghost"]) == 2
    out = capsys.readouterr().out
    assert "not available in this build" in out


def test_cli_no_args(capsys):
    assert main([]) == 2


def test_cli_unknown_group(capsys):
    assert main(["bogus"]) == 2
    assert "bogus" in capsys.readouterr().err


def test_cli_help_and_version(capsys):
    assert main(["--help"]) == 0
    assert main(["-h"]) == 0
    out = capsys.readouterr().out
    for g in GROUPS:
        assert g in out
    assert main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == "apple-kit 0.1.0"


def test_cli_imports_only_receipt():
    import os
    import sys

    code = (
        "import sys, apple_kit.cli;"
        "print(sorted(m for m in sys.modules if m.startswith('apple_kit')))"
    )
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT / "src"))
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "['apple_kit', 'apple_kit.cli', 'apple_kit.receipt']"


def test_cli_groups_complete():
    assert set(GROUPS) == {
        "init", "signing", "swift", "exec", "toolchain", "sim",
        "device", "mac", "scenario", "agent", "host",
    }
    assert GROUPS["exec"][0] == "aqua"
    assert GROUPS["host"][0] == "governor"
    assert all(len(v) == 2 and v[1] for v in GROUPS.values())


@pytest.mark.parametrize("key", ["watch_app", "signing_audit"])
def test_app_subtables_must_be_tables(key):
    with pytest.raises(ProjectError, match=key):
        parse_project(MINIMAL + f"{key} = 123\n")
