"""The ``swift boundaries`` checker: configurable package boundary hygiene."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from apple_kit import boundaries


def make_package(root: Path, name: str, *, sources: dict[str, str] | None = None,
                 tests: dict[str, str] | None = None, manifest: bool = True) -> Path:
    """Create a minimal SwiftPM package under ``root``."""
    pkg = root / name
    (pkg / "Sources" / name).mkdir(parents=True, exist_ok=True)
    if manifest:
        (pkg / "Package.swift").write_text("// swift-tools-version: 6.0\n")
    for filename, text in (sources or {"Core.swift": "import Foundation\n"}).items():
        (pkg / "Sources" / name / filename).write_text(text)
    if tests is not None:
        (pkg / "Tests" / f"{name}Tests").mkdir(parents=True, exist_ok=True)
        for filename, text in tests.items():
            (pkg / "Tests" / f"{name}Tests" / filename).write_text(text)
    return pkg


def test_default_rule_sets_are_empty():
    """Nothing app- or organisation-specific is built in."""
    assert boundaries.REQUIRED_PACKAGES == ()
    assert set(boundaries.FORBIDDEN_APP_IMPORTS) == set()
    assert boundaries.FORBIDDEN_PATTERNS == ()


def test_clean_package_passes(tmp_path):
    """A Foundation-only package has no violations."""
    make_package(tmp_path, "DemoCore", tests={"CoreTests.swift": "import XCTest\n"})
    violations = boundaries.check_packages(root=tmp_path, packages=("DemoCore",))
    assert violations == []


def test_forbidden_import_is_flagged_with_location(tmp_path):
    """A forbidden app-target import is reported with file, line and symbol."""
    pkg = make_package(
        tmp_path,
        "DemoCore",
        sources={"Core.swift": "import Foundation\nimport DemoAppUI\n"},
        tests={"CoreTests.swift": "import XCTest\n"},
    )
    violations = boundaries.check_packages(
        root=tmp_path, packages=("DemoCore",), forbidden_imports={"DemoAppUI"}
    )
    assert len(violations) == 1
    (v,) = violations
    assert v["kind"] == "forbidden_import"
    assert v["symbol"] == "DemoAppUI"
    assert v["line"] == 2
    assert v["file"] == str(pkg / "Sources" / "DemoCore" / "Core.swift")


def test_forbidden_import_in_tests_is_flagged(tmp_path):
    """Test files are scanned too: a package test target must not import app modules."""
    pkg = make_package(
        tmp_path,
        "DemoCore",
        sources={"Core.swift": "import Foundation\n"},
        tests={"CoreTests.swift": "import DemoAppUI\n"},
    )
    violations = boundaries.check_packages(
        root=tmp_path, packages=("DemoCore",), forbidden_imports={"DemoAppUI"}
    )
    assert [(v["kind"], v["line"]) for v in violations] == [("forbidden_import", 1)]
    assert violations[0]["file"] == str(pkg / "Tests" / "DemoCoreTests" / "CoreTests.swift")


def test_forbidden_pattern_matches_case_insensitively(tmp_path):
    """A forbidden text pattern is flagged per matching line, labelled with its regex."""
    make_package(
        tmp_path,
        "DemoCore",
        sources={"Core.swift": "let url = \"https://Example.COM/x\"\nlet ok = 1\n"},
        tests={"CoreTests.swift": "import XCTest\n"},
    )
    patterns = boundaries.compile_patterns([r"example\.com"])
    violations = boundaries.check_packages(
        root=tmp_path, packages=("DemoCore",), forbidden_patterns=patterns
    )
    assert [(v["kind"], v["line"], v["symbol"]) for v in violations] == [
        ("forbidden_identifier", 1, r"example\.com")
    ]


def test_missing_required_package_and_manifest_and_tests_and_sources(tmp_path):
    """A required package that is absent or incomplete is reported part by part."""
    assert boundaries.check_packages(root=tmp_path, packages=("Absent",))[0] == {
        "package": "Absent",
        "kind": "missing_package",
        "message": f"Package directory {tmp_path / 'Absent'} does not exist",
    }

    hollow = tmp_path / "Hollow"
    hollow.mkdir()
    kinds = [v["kind"] for v in boundaries.check_packages(root=tmp_path, packages=("Hollow",))]
    assert kinds == ["missing_manifest", "missing_tests", "missing_sources"]


def test_without_require_every_discovered_package_is_scanned(tmp_path):
    """No --require means: scan all packages found under --root."""
    make_package(tmp_path, "A", sources={"A.swift": "import BadKit\n"})
    make_package(tmp_path, "B", sources={"B.swift": "import Foundation\n"})
    violations = boundaries.check_packages(root=tmp_path, forbidden_imports={"BadKit"})
    assert [v["package"] for v in violations] == ["A"]


def test_build_directories_are_skipped(tmp_path):
    """Manifests and sources under .build are not discovered or scanned."""
    pkg = make_package(tmp_path, "A", sources={"A.swift": "import Foundation\n"})
    stale = pkg / ".build" / "deep"
    stale.mkdir(parents=True)
    (stale / "Package.swift").write_text("import BadKit\n")
    assert boundaries.discover_packages(tmp_path) == [pkg]
    assert boundaries.check_packages(root=tmp_path, forbidden_imports={"BadKit"}) == []


def test_cli_json_and_exit_status(tmp_path, capsys):
    """``main`` prints a JSON report and exits 1 when a rule is broken."""
    make_package(tmp_path, "DemoCore", sources={"Core.swift": "import DemoAppUI\n"})
    rc = boundaries.main(
        ["--root", str(tmp_path), "--forbid-import", "DemoAppUI", "--json"]
    )
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["root"] == str(tmp_path)
    assert payload["violations"][0]["kind"] == "forbidden_import"


def test_cli_clean_run_prints_ok(tmp_path, capsys):
    """A clean run prints the OK line and exits 0."""
    make_package(tmp_path, "DemoCore", tests={"CoreTests.swift": "import XCTest\n"})
    rc = boundaries.main(["--root", str(tmp_path), "--require", "DemoCore"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "OK: packages passed boundary checks." in out


def test_cli_repeated_flags_and_defaults():
    """Flags are repeatable and map onto parsed attribute names."""
    args = boundaries.build_parser().parse_args(
        ["--require", "A", "--require", "B", "--forbid-import", "X", "--forbid-import", "Y",
         "--forbid-pattern", "foo", "--forbid-pattern", "bar"]
    )
    assert args.require == ["A", "B"]
    assert args.forbid_import == ["X", "Y"]
    assert [label for label, _ in boundaries.compile_patterns(args.forbid_pattern)] == ["foo", "bar"]


def test_compile_patterns_invalid_regex_raises():
    """A bad regex is reported as an error rather than silently ignored."""
    with pytest.raises(re.error):
        boundaries.compile_patterns(["(unclosed"])
