"""The group word must reach the group's own parser: `apple <group> <verb> ...` (regression: W0 consumed it)."""

from __future__ import annotations

import json
import sys
import types

from apple_kit import receipt as receipt_mod
from apple_kit.cli import GROUPS, main
from apple_kit.receipt import Receipt


def _install(monkeypatch):
    seen = {}

    def handler(ns):
        seen["ns"] = ns
        r = Receipt(command="fake")
        r.add("run", "passed", "ok")
        return r

    def register(sub):
        p = sub.add_parser("fake")
        p.add_argument("--flag", action="store_true")
        verbs = p.add_subparsers(dest="verb")
        v = verbs.add_parser("go")
        v.add_argument("--n", type=int, default=0)
        v.set_defaults(handler=handler)
        p.set_defaults(handler=handler)

    mod = types.ModuleType("apple_kit.fake_group_mod")
    mod.register = register
    monkeypatch.setitem(sys.modules, "apple_kit.fake_group_mod", mod)
    monkeypatch.setitem(GROUPS, "fake", ("fake_group_mod", "test only"))
    return seen


def test_group_flags_reach_parser(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(receipt_mod, "EVIDENCE_ROOT", tmp_path)
    seen = _install(monkeypatch)
    assert main(["--json", "fake", "--flag"]) == 0
    assert seen["ns"].flag is True
    assert json.loads(capsys.readouterr().out)["exit_code"] == 0


def test_group_subverb_reaches_parser(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(receipt_mod, "EVIDENCE_ROOT", tmp_path)
    seen = _install(monkeypatch)
    assert main(["fake", "go", "--n", "3"]) == 0
    assert seen["ns"].n == 3 and seen["ns"].verb == "go"


def test_verb_help_exits_zero(capsys):
    """`apple sim boot --help` prints the verb usage and exits 0 (argparse help is not an error)."""
    from apple_kit import cli

    assert cli.main(["sim", "boot", "--help"]) == 0
    assert capsys.readouterr().out.startswith("usage: apple sim boot")


# --------------------------------------------------------------------------- #
# `apple <group> --help` / bare group prints the group's own help (INTENDED-CHANGE:
# these used to print the top-level usage with every group listed)
# --------------------------------------------------------------------------- #
import io


def _capture_help(argv):
    """Run main() with stdout captured around it (group help bypasses pytest's capsys)."""
    buf = io.StringIO()
    saved = sys.stdout
    sys.stdout = buf
    try:
        code = main(argv)
    finally:
        sys.stdout = saved
    return code, buf.getvalue()


def test_signing_group_help_shows_signing_verbs():
    """`apple signing --help` lists the signing verbs, not the top-level groups."""
    code, text = _capture_help(["signing", "--help"])
    assert code == 0
    assert text.startswith("usage: apple signing")
    assert "bundles" in text and "profiles" in text
    assert "scaffold" not in text  # the other groups are not this group's help


def test_sim_bare_group_help_shows_sim_verbs():
    """A bare `apple sim` also prints the sim group's verbs, exit 0."""
    code, text = _capture_help(["sim"])
    assert code == 0
    assert text.startswith("usage: apple sim")
    assert "boot" in text and "erase" in text


def test_top_level_help_still_lists_groups():
    """`apple --help` keeps the top-level group list."""
    code, text = _capture_help(["--help"])
    assert code == 0
    assert "groups:" in text and "signing" in text and "sim" in text
