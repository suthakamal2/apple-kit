"""The ``signing`` group's real CLI wiring: one nested ``signing`` parser, not flat spaced names."""

from __future__ import annotations

import json

import pytest

from apple_kit import cli
from apple_kit import receipt as receipt_mod
from apple_kit import signing

TEAM = "ABCDE12345"
BUNDLE = "com.example.demo"

PROJECT_TOML = f"""
schema = 1

[team]
id = "{TEAM}"

[apps.demo]
bundle = "{BUNDLE}"
dir = "apps/demo"
project = "Demo.xcodeproj"
scheme = "Demo"

[apps.demo.signing_audit]
expected_team = "{TEAM}"
"""


@pytest.fixture(autouse=True)
def isolated_evidence(tmp_path, monkeypatch):
    """Keep receipts out of the real ``~/Library/Logs`` tree."""
    monkeypatch.setattr(receipt_mod, "EVIDENCE_ROOT", tmp_path / "evidence")
    return tmp_path


def group_parser():
    """A parser wired exactly as ``cli.main`` wires a group: the group word is included in argv."""
    parser = cli._Parser(prog=cli.PROG, add_help=False)
    sub = parser.add_subparsers(dest="group", required=True)
    signing.register(sub)
    return parser


def test_group_word_is_a_single_parser_with_nested_verbs():
    parser = group_parser()
    ns = parser.parse_args(["signing", "bundles", "register", BUNDLE, "--name", "N"])
    assert (ns.group, ns.verb, ns.bundles_command) == ("signing", "bundles", "register")
    assert (ns.bundle_id, ns.name, ns.platform) == (BUNDLE, "N", "IOS")
    assert ns.handler.__name__ == "handle_bundles_register"


def test_intermediate_group_is_a_nested_parser_not_flattened():
    """``signing profiles`` is a group: it still demands one of its own verbs."""
    parser = group_parser()
    with pytest.raises(cli._ParseError):
        parser.parse_args(["signing", "profiles"])
    ns = parser.parse_args(["signing", "profiles", "ensure", BUNDLE])
    assert (ns.verb, ns.profiles_command) == ("profiles", "ensure")
    assert ns.handler.__name__ == "handle_profiles_ensure"


def test_leaf_handler_keeps_the_signing_path_as_its_receipt_command(monkeypatch):
    parser = group_parser()
    ns = parser.parse_args(["signing", "certs", "list"])
    monkeypatch.setattr(signing, "cmd_certs_list", lambda args: print("one line"))
    receipt = ns.handler(ns)
    assert receipt.command == "signing certs list"
    assert receipt.context["stdout"] == "one line\n"


def _patched_cmd(monkeypatch, name, seen):
    """Replace ``cmd_*`` so the Receipt handler runs it (the handler resolves the name at call time)."""

    def fake(args):
        seen["args"] = args

    fake.__name__ = name  # keep the name ``_receipt_handler`` records on the leaf
    monkeypatch.setattr(signing, name, fake)


def test_main_signs_in_a_nested_verb_through_the_real_entrypoint(monkeypatch, capsys):
    """``apple signing certs list`` reaches the leaf handler, not an argparse error."""
    seen = {}
    _patched_cmd(monkeypatch, "cmd_certs_list", seen)
    assert cli.main(["--json", "signing", "certs", "list"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["command"] == "signing certs list"
    assert data["ok"] is True
    assert seen["args"].verb == "certs"


def test_main_reaches_a_leaf_under_an_intermediate_group(monkeypatch):
    seen = {}
    _patched_cmd(monkeypatch, "cmd_profiles_ensure", seen)
    assert cli.main(["--json", "signing", "profiles", "ensure", BUNDLE]) == 0
    assert seen["args"].bundle_id == BUNDLE
    assert seen["args"].platform == "IOS"


def test_main_verify_reaches_the_verify_handler_on_a_missing_app(tmp_path, capsys):
    """A nonexistent ``.app`` is a failed verification receipt, never an argparse/debug crash."""
    project = tmp_path / "apple.toml"
    project.write_text(PROJECT_TOML, encoding="utf-8")
    missing_app = tmp_path / f"{BUNDLE}.app"
    assert not missing_app.exists()

    code = cli.main(["--json", "signing", "verify", str(missing_app),
                     "--app-slug", "demo", "--project", str(project)])

    data = json.loads(capsys.readouterr().out)
    assert code == 1, data  # a failed stage, not exit 2 from a usage error
    assert data["command"].startswith("signing verify")
    assert data["ok"] is False
    # verify_signing's load stage resolved the app and then rejected the path
    assert data["stages"][0]["name"] == "load"
    assert f"{missing_app} is not an .app directory" in data["stages"][0]["detail"]


def test_main_verify_without_a_project_is_blocked_not_a_parse_error(tmp_path, capsys):
    missing_app = tmp_path / f"{BUNDLE}.app"
    code = cli.main(["--json", "signing", "verify", str(missing_app),
                     "--project", str(tmp_path / "missing.toml")])
    data = json.loads(capsys.readouterr().out)
    assert code == 2
    assert data["stages"][0]["status"] == "blocked"
    assert "missing.toml" in data["stages"][0]["detail"]


def test_main_group_help_is_a_clean_exit(capsys):
    assert cli.main(["signing", "--help"]) == 0
    out = capsys.readouterr().out
    assert "usage: apple" in out and "signing" in out


def test_verify_parser_owns_its_own_options():
    parser = group_parser()
    ns = parser.parse_args(["signing", "verify", "Demo.app",
                            "--app-slug", "demo", "--project", "apple.toml"])
    assert (ns.app, ns.app_slug, ns.project) == ("Demo.app", "demo", "apple.toml")
    assert ns.handler is signing._verify_handler


@pytest.mark.parametrize("flags,expected", [([], []), (["--caps", "aps"], ["PUSH_NOTIFICATIONS"])])
def test_pipeline_only_enables_requested_capabilities(monkeypatch, capsys, flags, expected):
    """Exercise the command line and profile flow with no account or Keychain access."""
    enabled, profiles = [], []
    cert = {"id": "C", "attributes": {"certificateType": "DEVELOPMENT"}}
    monkeypatch.setattr(signing, "_all_pages", lambda path: [cert] if "certificates" in path else [])
    monkeypatch.setattr(signing, "_find_bundle", lambda name: {"id": "B", "attributes": {"identifier": name}})
    monkeypatch.setattr(signing, "_request", lambda *args: {"data": []})
    monkeypatch.setattr(signing, "_enable_capability", lambda _, cap: enabled.append(cap))
    monkeypatch.setattr(signing, "_download_profile", lambda pid: "demo.mobileprovision")

    def create(bundle, *args, **kwargs):
        profiles.append(bundle)
        return {"data": {"id": "P"}}

    monkeypatch.setattr(signing, "_create_profile", create)
    assert cli.main(["--json", "signing", "pipeline", BUNDLE, *flags]) == 0
    assert json.loads(capsys.readouterr().out)["ok"]
    assert profiles == ["B"]
    assert enabled == expected
