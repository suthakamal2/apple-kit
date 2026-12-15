"""The ``swift`` CLI group: verb wiring, receipts and exit-code mapping."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import pytest

from apple_kit import cli
from apple_kit import receipt as receipt_mod
from apple_kit import swift_gate


@pytest.fixture(autouse=True)
def isolated_evidence(tmp_path, monkeypatch):
    """Keep receipts out of the real ``~/Library/Logs`` tree."""
    monkeypatch.setattr(receipt_mod, "EVIDENCE_ROOT", tmp_path / "evidence")
    return tmp_path


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """An empty repo root with an apps/ directory."""
    root = tmp_path / "repo"
    (root / "apps").mkdir(parents=True)
    monkeypatch.setattr(swift_gate, "REPO_ROOT", root)
    monkeypatch.setattr(swift_gate, "APPS_DIR", root / "apps")
    return root


def make_package(root: Path, name: str, source: str) -> Path:
    pkg = root / "apps" / name
    (pkg / "Sources" / name).mkdir(parents=True)
    (pkg / "Package.swift").write_text("// swift-tools-version: 6.0\n")
    (pkg / "Sources" / name / "Core.swift").write_text(source)
    return pkg


def test_group_is_registered_in_cli():
    """The lazy group table points ``swift`` at the gate module."""
    assert cli.GROUPS["swift"][0] == "swift_gate"


def test_discover_json_receipt_on_empty_tree(repo, capsys):
    """``apple --json swift discover`` returns a receipt even with no packages."""
    assert cli.main(["--json", "swift", "discover"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "swift discover"
    assert payload["exit_code"] == 0
    assert payload["stages"][0]["status"] == "passed"
    assert "No SwiftPM packages found under apps/." in payload["context"]["stdout"]


def test_check_flags_apple_only_import_and_exits_1(repo, capsys):
    """A SwiftUI import in a portable package fails the check verb."""
    pkg = make_package(repo, "DemoCore", "import SwiftUI\n")
    assert cli.main(["swift", "check", str(pkg)]) == 1
    out = capsys.readouterr().out
    assert "FAIL  swift check" in out
    assert "SwiftUI" in out


def test_check_clean_package_exits_0(repo, capsys):
    """A Foundation-only package passes the check verb."""
    pkg = make_package(repo, "DemoCore", "import Foundation\n")
    assert cli.main(["swift", "check", str(pkg)]) == 0
    out = capsys.readouterr().out
    assert "OK  swift check" in out


def test_check_json_receipt_carries_verb_output(repo, capsys):
    """The verb's stdout lands in the receipt context as well as the stage detail."""
    pkg = make_package(repo, "DemoCore", "import UIKit\n")
    assert cli.main(["--json", "swift", "check", str(pkg)]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["stages"][0]["status"] == "failed"
    assert "import UIKit" in payload["context"]["stdout"]


def _handler(fn):
    return swift_gate._handler_for("demo", fn)


@pytest.mark.parametrize(("rc", "status", "exit_code"), [(0, "passed", 0), (1, "failed", 1), (2, "blocked", 2)])
def test_exit_code_mapping(rc, status, exit_code):
    """rc 0 → passed, rc 2 → blocked, any other nonzero → failed."""
    def cmd(ns):
        print("verb output")
        return rc

    receipt = _handler(cmd)(argparse.Namespace(json=False))
    assert receipt.command == "swift demo"
    assert receipt.stages[0].status == status
    assert receipt.exit_code == exit_code
    assert receipt.context["stdout"] == "verb output\n"


def test_unavailable_output_maps_to_blocked():
    """A verb that reports an unavailable toolchain blocks rather than fails."""
    def cmd(ns):
        print("swift/docker unavailable on this host")
        return 1

    receipt = _handler(cmd)(argparse.Namespace())
    assert receipt.stages[0].status == "blocked"
    assert receipt.exit_code == 2


def test_swift_unavailable_diagnostic_stays_failed():
    """A real Swift ``is unavailable`` diagnostic is a failure, not an environmental block."""
    def cmd(ns):
        print("error: 'foo()' is unavailable in Swift")
        return 1

    receipt = _handler(cmd)(argparse.Namespace(json=False))
    assert receipt.stages[0].status == "failed"
    assert receipt.exit_code == 1


def test_blocked_marker_needs_the_full_phrase():
    """The bare word ``unavailable`` no longer blocks a nonzero exit."""
    assert swift_gate._stage_status(1, "error: unavailable") == "failed"
    assert swift_gate._stage_status(1, "swift/docker unavailable") == "blocked"


def test_stage_status_matrix():
    """rc 0 passes, rc 2 blocks, and only the gate's own phrase blocks a nonzero rc."""
    assert swift_gate._stage_status(0) == "passed"
    assert swift_gate._stage_status(2) == "blocked"
    assert swift_gate._stage_status(127, "swift: command not found") == "failed"
    assert swift_gate.BLOCKED_TOOLCHAIN_PHRASE == "swift/docker unavailable"


def test_swift_gate_exclude_env_extends_exclusions(monkeypatch):
    """``SWIFT_GATE_EXCLUDE`` names repo-relative packages the Linux gate must skip."""
    monkeypatch.setenv("SWIFT_GATE_EXCLUDE", "apps/a, apps/ios/AppUI/")
    assert swift_gate._excluded_paths_from_env() == {"apps/a", "apps/ios/AppUI"}
    monkeypatch.setenv("SWIFT_GATE_EXCLUDE", "")
    assert swift_gate._excluded_paths_from_env() == set()


def test_discover_skips_excluded_packages(monkeypatch, repo):
    """A package in the exclusion set (fed by SWIFT_GATE_EXCLUDE) is not discovered."""
    make_package(repo, "Skipped", "import Foundation\n")
    monkeypatch.setattr(swift_gate, "LINUX_EXCLUDED_PACKAGES", {"apps/Skipped"})
    assert swift_gate.discover_packages() == []
    assert cli.main(["--json", "swift", "discover"]) == 0


def test_missing_binary_maps_to_blocked():
    """A missing swift/docker binary is an environmental block, not a failure."""
    def cmd(ns):
        raise FileNotFoundError("docker")

    receipt = _handler(cmd)(argparse.Namespace(json=False))
    assert receipt.stages[0].status == "blocked"
    assert "unavailable" in receipt.stages[0].detail


def test_native_missing_binary_reports_the_unavailable_phrase(monkeypatch, tmp_path):
    """A native run whose binary is absent reports the phrase the CLI maps to blocked."""
    def boom(*args, **kwargs):
        raise FileNotFoundError("swift")

    monkeypatch.setattr(swift_gate.subprocess, "Popen", boom)
    ok, out = swift_gate.run_native(tmp_path, "build", timeout=5, no_scratch_cache=True)
    assert ok is False
    assert out.startswith(swift_gate.BLOCKED_TOOLCHAIN_PHRASE)


def test_group_help_returns_zero(capsys):
    """``apple swift --help`` works with no swift toolchain installed."""
    assert cli.main(["swift", "--help"]) == 0
    assert "usage: apple" in capsys.readouterr().out


def test_module_entrypoint_help_runs_without_toolchain(tmp_path):
    """``python -m apple_kit swift --help`` exits 0 in a bare directory."""
    src = Path(swift_gate.__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, "-m", "apple_kit", "swift", "--help"],
        cwd=tmp_path,
        env={"PYTHONPATH": str(src), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "usage: apple" in proc.stdout


def test_standalone_parser_lists_every_verb():
    """build_parser exposes the seven gate verbs."""
    help_text = swift_gate.build_parser().format_help()
    for verb in ("discover", "complexity", "guard", "check", "build", "test", "all"):
        assert verb in help_text


def test_group_parser_accepts_verb_flags():
    """The nested group parser keeps the standalone flags per verb."""
    parser = cli._Parser(prog=cli.PROG, add_help=False)
    sub = parser.add_subparsers(dest="group", required=True)
    swift_gate.register(sub)
    ns = parser.parse_args(["swift", "check", "apps/x", "--max-cc", "9", "--strict-complexity"])
    assert (ns.group, ns.verb) == ("swift", "check")
    assert (ns.packages, ns.max_cc, ns.strict_complexity) == (["apps/x"], 9, True)


def test_boundaries_verb_runs_through_the_cli(repo, capsys):
    """``apple swift boundaries`` scans the given root and reports violations."""
    make_package(repo, "DemoCore", "import DemoAppUI\n")
    assert cli.main(
        ["swift", "boundaries", "--root", str(repo), "--forbid-import", "DemoAppUI"]
    ) == 1
    out = capsys.readouterr().out
    assert "FAIL  swift boundaries" in out
    assert "DemoAppUI" in out


# --------------------------------------------------------------------------- #
# INTENDED-CHANGE: an unmatchable named target (and an empty tree with no target)
# is now a *blocked* gate (rc 2), never a false green.
# --------------------------------------------------------------------------- #
def test_all_named_target_matching_no_package_is_blocked(repo, capsys):
    """`apple swift all Core` with no such package: receipt blocked, detail names the target."""
    code = cli.main(["--json", "swift", "all", "Core"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["command"] == "swift all"
    assert payload["stages"][0]["status"] == "blocked"
    assert "'Core'" in payload["stages"][0]["detail"]


def test_all_without_target_and_no_packages_is_blocked(repo, capsys):
    """`apple swift all` over an empty tree blocks too — nothing ran, nothing can pass."""
    code = cli.main(["--json", "swift", "all"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["stages"][0]["status"] == "blocked"


def test_named_target_that_matches_never_reports_a_missing_package(repo, capsys, monkeypatch):
    """A well-matched target keeps the plain gate path (no 'no SwiftPM package found')."""
    pkg = make_package(repo, "WristCore", "import Foundation\n")
    builds = []

    def record_build(pkg_dir, mode, **kwargs):
        builds.append((pkg_dir, mode))
        return True, ""

    monkeypatch.setattr(swift_gate, "run_native", record_build)
    assert cli.main(["--json", "swift", "all", "--native", "apps/WristCore"]) == 0
    assert builds == [(pkg, "test")]
    payload = json.loads(capsys.readouterr().out)
    detail = payload["stages"][0]["detail"]
    assert "no SwiftPM package found" not in detail


def test_bare_package_name_selects_by_directory_name(tmp_path, monkeypatch):
    """`swift all Core` selects apps/<app>/Core; an unknown bare name stays unmatched."""
    from apple_kit import swift_gate as sg
    apps = tmp_path / "apps"
    for app in ("one", "two"):
        (apps / app / "Core").mkdir(parents=True)
        (apps / app / "Core" / "Package.swift").write_text("// swift-tools-version:5.9\n")
    monkeypatch.setattr(sg, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(sg, "APPS_DIR", apps)
    selected, unmatched = sg.resolve_gate_packages(["Core", "Nope"])
    assert sorted(p.parent.name for p in selected) == ["one", "two"]
    assert unmatched == ["Nope"]


def test_parent_gate_includes_a_failing_second_package(repo, capsys):
    make_package(repo, "Alpha", "import Foundation\n")
    make_package(repo, "Beta", "import UIKit\n")
    assert cli.main(["--json", "swift", "check", "apps", "apps/Alpha"]) == 1
    output = json.loads(capsys.readouterr().out)["context"]["stdout"]
    assert "Beta" in output and "2 package(s)" in output


def test_invalid_docker_cache_gives_blocked_receipt(repo, capsys):
    make_package(repo, "Demo", "import Foundation\n")
    cache = repo / "file"
    cache.touch()
    assert cli.main(["--json", "swift", "build", "--docker", "--cache-dir", str(cache)]) == 2
    stage = json.loads(capsys.readouterr().out)["stages"][0]
    assert stage["status"] == "blocked" and str(cache) in stage["detail"]


def test_exact_package_does_not_select_nested_example(repo):
    package = make_package(repo, "Alpha", "import Foundation\n")
    nested = make_package(repo, "Alpha/Examples/Nested", "import Foundation\n")
    assert swift_gate.select_packages(["apps/Alpha"]) == [package]
    assert swift_gate.select_packages(["apps"]) == [nested, package]


def test_static_check_does_not_claim_to_have_run_docker(repo, capsys):
    make_package(repo, "Demo", "import Foundation\n")
    assert cli.main(["--json", "swift", "check", "apps/Demo", "--docker"]) == 0
    output = json.loads(capsys.readouterr().out)["context"]["stdout"]
    assert "static checks" in output and "docker" not in output
