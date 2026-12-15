#!/usr/bin/env python3
"""Package boundary hygiene for SwiftPM packages.

Every rule is configuration: which packages must exist (``--require``), which
modules their sources and tests must not import (``--forbid-import``) and which
text patterns must not appear in them (``--forbid-pattern``). Nothing is
hard-coded, so the checker carries no knowledge of any particular repository.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

REPO_ROOT = Path(os.environ.get("SWIFT_REPO_ROOT") or Path.cwd())
DEFAULT_ROOT = REPO_ROOT

# Empty by default: name the packages and rules that matter in your repository.
REQUIRED_PACKAGES: tuple[str, ...] = ()
FORBIDDEN_APP_IMPORTS: set[str] = set()
FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = ()

IMPORT_RE = re.compile(r"^\s*(?:@[\w()]+\s+)*import\s+(?:\w+\s+)?(\w+)")


def compile_patterns(patterns: list[str] | tuple[str, ...]) -> list[tuple[str, re.Pattern[str]]]:
    """Compile each pattern case-insensitively, labelled with its source regex.

    An invalid regex raises ``re.error`` rather than being silently skipped.
    """
    return [(pattern, re.compile(pattern, re.IGNORECASE)) for pattern in patterns]


def discover_packages(root: Path = DEFAULT_ROOT) -> list[Path]:
    """Every SwiftPM package directory under ``root``, sorted, skipping build dirs."""
    found: list[Path] = []
    for manifest in sorted(Path(root).rglob("Package.swift")):
        rel_parts = manifest.relative_to(root).parts
        if any(part in (".build", ".swiftpm") for part in rel_parts):
            continue
        found.append(manifest.parent)
    return found


def iter_package_source_files(pkg_dir: Path) -> list[Path]:
    """Return non-test Swift source files inside a package directory."""
    sources_dir = pkg_dir / "Sources"
    if sources_dir.is_dir():
        candidates = sorted(sources_dir.rglob("*.swift"))
    else:
        candidates = sorted(pkg_dir.rglob("*.swift"))
    result: list[Path] = []
    for path in candidates:
        rel_parts = path.relative_to(pkg_dir).parts
        if any(part in ("Tests", ".build", ".swiftpm") for part in rel_parts):
            continue
        if path.name == "Package.swift":
            continue
        result.append(path)
    return result


def iter_package_test_files(pkg_dir: Path) -> list[Path]:
    """Return Swift test files under Tests/ inside a package directory."""
    tests_dir = pkg_dir / "Tests"
    if not tests_dir.is_dir():
        return []
    return [
        path
        for path in sorted(tests_dir.rglob("*.swift"))
        if not any(part in (".build", ".swiftpm") for part in path.relative_to(pkg_dir).parts)
    ]


def _scan_file(
    pkg_name: str,
    swift_file: Path,
    forbidden_imports: set[str],
    forbidden_patterns: list[tuple[str, re.Pattern[str]]] | tuple[tuple[str, re.Pattern[str]], ...],
) -> list[dict[str, object]]:
    """Return import/pattern violations for one Swift file."""
    try:
        lines = swift_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return [
            {
                "package": pkg_name,
                "file": str(swift_file),
                "kind": "unreadable_file",
                "message": str(exc),
            }
        ]

    violations: list[dict[str, object]] = []
    for line_no, line in enumerate(lines, start=1):
        import_match = IMPORT_RE.match(line)
        if import_match:
            imported_module = import_match.group(1)
            if imported_module in forbidden_imports:
                violations.append(
                    {
                        "package": pkg_name,
                        "file": str(swift_file),
                        "line": line_no,
                        "kind": "forbidden_import",
                        "symbol": imported_module,
                        "message": f"Forbidden app-target import '{imported_module}'",
                    }
                )

        for label, pattern in forbidden_patterns:
            if pattern.search(line):
                violations.append(
                    {
                        "package": pkg_name,
                        "file": str(swift_file),
                        "line": line_no,
                        "kind": "forbidden_identifier",
                        "symbol": label,
                        "message": f"Forbidden identifier/domain '{label}' in package source",
                    }
                )
    return violations


def check_packages(
    root: Path = DEFAULT_ROOT,
    packages: tuple[str, ...] | list[str] = REQUIRED_PACKAGES,
    forbidden_imports: set[str] | None = None,
    forbidden_patterns: list[tuple[str, re.Pattern[str]]] | tuple[tuple[str, re.Pattern[str]], ...] = (),
) -> list[dict[str, object]]:
    """Inspect packages under ``root`` and return a list of boundary violation dicts.

    With no ``packages``, every package discovered under ``root`` is scanned. Packages
    named explicitly (``--require``) must also exist and carry a manifest, sources and
    tests; a discovered package is scanned as it is.
    """
    root = Path(root)
    required = tuple(packages)
    imports = FORBIDDEN_APP_IMPORTS if forbidden_imports is None else forbidden_imports
    patterns = tuple(forbidden_patterns)

    if required:
        targets: list[tuple[str, Path, bool]] = [(name, root / name, True) for name in required]
    else:
        targets = [(path.relative_to(root).as_posix(), path, False) for path in discover_packages(root)]

    violations: list[dict[str, object]] = []
    for pkg_name, pkg_dir, must_be_complete in targets:
        if not pkg_dir.is_dir():
            violations.append(
                {
                    "package": pkg_name,
                    "kind": "missing_package",
                    "message": f"Package directory {pkg_dir} does not exist",
                }
            )
            continue

        source_files = iter_package_source_files(pkg_dir)
        test_files = iter_package_test_files(pkg_dir)

        if must_be_complete:
            if not (pkg_dir / "Package.swift").is_file():
                violations.append(
                    {
                        "package": pkg_name,
                        "kind": "missing_manifest",
                        "message": f"Missing Package.swift in {pkg_dir}",
                    }
                )

            if not test_files:
                violations.append(
                    {
                        "package": pkg_name,
                        "kind": "missing_tests",
                        "message": f"No Swift test files found under {pkg_dir / 'Tests'}",
                    }
                )

            if not source_files:
                violations.append(
                    {
                        "package": pkg_name,
                        "kind": "missing_sources",
                        "message": f"No Swift source files found in {pkg_dir}",
                    }
                )

        for swift_file in source_files + test_files:
            violations.extend(_scan_file(pkg_name, swift_file, imports, patterns))

    return violations


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check SwiftPM package boundaries: required packages, forbidden imports, forbidden text."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=DEFAULT_ROOT,
        help="Directory holding the packages (default: current directory)",
    )
    parser.add_argument(
        "--require",
        action="append",
        default=[],
        metavar="NAME",
        help="Package that must exist and pass (repeatable; default: every discovered package)",
    )
    parser.add_argument(
        "--forbid-import",
        action="append",
        default=[],
        metavar="NAME",
        help="Module that package sources and tests must not import (repeatable)",
    )
    parser.add_argument(
        "--forbid-pattern",
        action="append",
        default=[],
        metavar="REGEX",
        help="Case-insensitive text pattern that package sources and tests must not contain (repeatable)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        patterns = compile_patterns(args.forbid_pattern)
    except re.error as exc:
        print(f"invalid --forbid-pattern: {exc}", file=sys.stderr)
        return 2

    root = Path(args.root)
    violations = check_packages(
        root=root,
        packages=tuple(args.require),
        forbidden_imports=set(args.forbid_import),
        forbidden_patterns=patterns,
    )
    if args.json:
        print(
            json.dumps(
                {
                    "ok": len(violations) == 0,
                    "root": str(root),
                    "packages": list(args.require)
                    or [p.relative_to(root).as_posix() for p in discover_packages(root)],
                    "violations": violations,
                },
                indent=2,
            )
        )
    else:
        if violations:
            print(f"FAIL: {len(violations)} package boundary violation(s) found:")
            for v in violations:
                loc = f"{v.get('file', v['package'])}:{v.get('line', '')}".rstrip(":")
                print(f"  - [{v['kind']}] {loc}: {v['message']}")
        else:
            print("OK: packages passed boundary checks.")

    return 0 if not violations else 1


if __name__ == "__main__":
    sys.exit(main())
