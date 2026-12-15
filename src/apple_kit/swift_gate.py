#!/usr/bin/env python3
"""apple-kit ``swift`` gate: build, lint and test portable SwiftPM packages.

The Apple-platform strategy is "test as much as possible on Linux, touch the Mac
only when irreducibly necessary" — i.e. only for compiling against Apple
frameworks, running the simulator, installing to device, and code-signing.
Everything else lives in portable Foundation-only SwiftPM packages (the ``*Core``
layer) that build and unit-test on any Linux box. The Mac-bound app/UI layer (the
"Shell") is a thin Xcode target that just conforms protocols to real frameworks
and draws pixels.

This module is the canonical gate for that portable surface. It:

  - discovers every SwiftPM package under apps/ (works on any branch, any new app)
  - builds + tests each in a Linux Swift toolchain
  - lints those packages for Apple-only framework imports (the architecture guard:
    a package we build on Linux is by definition the portable layer, so logic that
    needs SwiftUI/ARKit/HealthKit/… belongs in the Mac-only Shell, not here)

It runs ``swift`` natively when it is on PATH (e.g. inside a swift:6.0 CI
container) and otherwise wraps each package in ``docker run swift:6.0``. Set
``SWIFT_IMAGE`` to choose a different image (for example one that also carries
the dev headers your packages declare as ``.apt`` providers).
``--scratch-path`` keeps the build directory out of the mounted source tree so a
root-owned .build is never left behind on a mounted checkout.

Set ``SWIFT_GATE_EXCLUDE`` to a comma-separated list of repo-relative package
paths (``apps/ios/AppUI,apps/ios/Vendor/BinaryDep``) that the Linux gate must skip.

Usage:
    python -m apple_kit swift discover [--json]
    python -m apple_kit swift check      [PACKAGE ...] [--json] [--strict-complexity] [--max-cc 15]
    python -m apple_kit swift complexity [PATH ...]    [--max-cc 15] [--json] [--fail-over-ceiling]
    python -m apple_kit swift build      [PACKAGE ...] [--json]
    python -m apple_kit swift test       [PACKAGE ...] [--json]   # implies build
    python -m apple_kit swift all        [PACKAGE ...] [--json]   # check + test (the CI gate)

PACKAGE may be a package directory (containing Package.swift) or any path inside
one; with no PACKAGE, every discovered package is processed.

Exit status is non-zero if any selected package fails check, build, or test.
"""

from __future__ import annotations

import argparse
from bisect import bisect_right
import contextlib
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from apple_kit.receipt import Receipt

REPO_ROOT = Path(os.environ.get("SWIFT_REPO_ROOT") or Path.cwd()).resolve()
APPS_DIR = REPO_ROOT / "apps"
# Public upstream image: swift 6.0 with the Linux toolchain the packages need.
DEFAULT_IMAGE = os.environ.get("SWIFT_IMAGE", "swift:6.0")
DEFAULT_STEP_TIMEOUT = 1200.0
CONTAINER_APPS_DIR = "/apps"
CONTAINER_SCRATCH_DIR = "/tmp/sb"
# The one phrase the gate emits when neither swift nor docker is usable; the CLI maps a
# nonzero verb result carrying it (or rc 2) onto a blocked receipt instead of a failure.
BLOCKED_TOOLCHAIN_PHRASE = "swift/docker unavailable"

# Docker runs are capped so one runaway build cannot starve the host.
DOCKER_CPUS = os.environ.get("SWIFT_DOCKER_CPUS", "3")
DOCKER_MEMORY = os.environ.get("SWIFT_DOCKER_MEMORY", "4g")
# Caps parallel swift-frontend processes (each ~1 GB RSS). Unset keeps SwiftPM's
# default of one per core.
BUILD_JOBS = os.environ.get("SWIFT_BUILD_JOBS", "")

# Apple-only frameworks with no Linux toolchain. A SwiftPM package we build on
# Linux is, by construction, the portable layer — so an import of any of these is
# logic that belongs in the Mac-only Shell. Flagged even inside `#if canImport`
# guards: a guarded ARKit impl still means ARKit logic leaked into the core.
# Darwin / Glibc / Foundation / Dispatch are deliberately NOT here — guarding a
# Darwin-only syscall behind `#if canImport(Darwin)` is the portable pattern.
FORBIDDEN_FRAMEWORKS = {
    "SwiftUI",
    "UIKit",
    "AppKit",
    "WatchKit",
    "WatchConnectivity",
    "ARKit",
    "RealityKit",
    "RealityFoundation",
    "SceneKit",
    "SpriteKit",
    "HealthKit",
    "HealthKitUI",
    "CoreMotion",
    "CoreLocation",
    "CoreBluetooth",
    "CoreML",
    "CreateML",
    "Vision",
    "VisionKit",
    "NaturalLanguage",
    "AVFoundation",
    "AVKit",
    "MediaPlayer",
    "PhotosUI",
    "Photos",
    "Metal",
    "MetalKit",
    "CoreImage",
    "CoreGraphics",
    "CoreVideo",
    "QuartzCore",
    "MapKit",
    "Charts",
    "Combine",
    "CoreData",
    "CloudKit",
    "StoreKit",
    "WidgetKit",
    "ClockKit",
    "PassKit",
    "EventKit",
    "Contacts",
    "UserNotifications",
    "BackgroundTasks",
    "GameKit",
    "PencilKit",
}

ALLOW_MARKER = "swift-ci: allow-import"
ALLOW_SYNC_MAINACTOR_MARKER = "swift-ci: allow-sync-mainactor"
ALLOW_COMPLEXITY_MARKER = "swift-ci: allow-complexity"
ALLOW_SWIFT5_MODE_MARKER = "swift-ci: allow-swift5-mode"
ALLOW_UNSAFE_C_GLOBAL_MARKER = "swift-ci: allow-unsafe-c-global"
DEFAULT_MAX_COMPLEXITY = 15
MIN_SCRATCH_FREE_BYTES = 1024 * 1024 * 1024  # 1 GB
# Matches `import Foo`, `@preconcurrency import Foo`, `import class Foo.Bar`.
IMPORT_RE = re.compile(r"^\s*(?:@[\w()]+\s+)*import\s+(?:\w+\s+)?(\w+)")
_SWIFT_TOOLS_VERSION_RE = re.compile(r"//\s*swift-tools-version\s*:\s*(\d+)(?:\.(\d+))?")
_SWIFT_V5_SETTING_RES = (
    (re.compile(r"\.swiftLanguageMode\(\s*\.v5\s*\)"), "Target explicitly downgraded to .swiftLanguageMode(.v5)"),
    (
        re.compile(r"swiftLanguage(?:Modes|Versions)\s*:\s*\[[^\]]*\.v5\b", re.DOTALL),
        "Package declares Swift 5 language mode (.v5)",
    ),
    (
        re.compile(r"-strict-concurrency=(?:minimal|targeted)\b"),
        "Swift settings weaken strict concurrency checking",
    ),
)
_PROJECT_YML_SWIFT_VERSION_RE = re.compile(r'^\s*SWIFT_VERSION\s*:\s*["\']?([0-9]+(?:\.[0-9]+)?)["\']?')
_PROJECT_YML_STRICT_RE = re.compile(
    r'^\s*SWIFT_STRICT_CONCURRENCY\s*:\s*["\']?(minimal|targeted)["\']?',
    re.IGNORECASE,
)
_UNSAFE_C_GLOBAL_RE = re.compile(r"\bvm_(?:kernel_)?page_size\b")
_ESCAPE_HATCH_RE = re.compile(
    r"@unchecked\s+Sendable\b|\bnonisolated\s*\(\s*unsafe\s*\)|@preconcurrency\b"
)
_STATIC_REGEX_LET_RE = re.compile(
    r"\bstatic\s+let\b[^=\n]*=\s*(?:#+/[^/\n]+/#+|/(?![/*])[^/\n]+/)"
)
_SWIFT_DECL_RE = re.compile(
    r"(?<![.\w`])(func\s+(?:`[^`]+`|[A-Za-z_]\w*|[=+\-*/%&|^~?!<>]+)|init[?!]?)"
)
_SWIFT_BODY_STOP_RE = re.compile(
    r"(?<![.\w`])(?:func|init|deinit|var|let|subscript|associatedtype|typealias|"
    r"protocol|struct|class|enum|actor|extension|import)\b"
)
_SWIFT_DECISION_KW_RE = re.compile(r"(?<![#.\w`])(?:if|guard|for|while|repeat|case|catch)\b")
_SWIFT_BOOL_OP_RE = re.compile(r"&&|\|\|")
_SWIFT_NON_TERNARY_PREFIX_RE = re.compile(r"(?<![.\w])(?:try|as|init)$")
_SWIFT_SKIP_PARTS = {".build", ".swiftpm", "DerivedData", ".git"}


def _excluded_paths_from_env() -> set[str]:
    """Repo-relative package paths named by the comma-separated ``SWIFT_GATE_EXCLUDE``."""
    raw = os.environ.get("SWIFT_GATE_EXCLUDE", "")
    return {item.strip().strip("/") for item in raw.split(",") if item.strip()}


# Vendored binary/Apple dependencies built only via Xcode / macOS. Empty by
# default: apple-kit carries no repository-specific knowledge. Name your own in
# SWIFT_GATE_EXCLUDE, e.g. "apps/ios/Vendor/BinaryDep,apps/ios/AppUI".
VENDOR_EXCLUDED_PACKAGES: set[str] = set()
# First-party packages whose modules wrap Apple-only frameworks (SwiftUI/UIKit/
# Metal/MLX); most source files are #if-guarded off Linux, so SDK correctness
# belongs to the Mac gate.
APPLE_ONLY_PACKAGES: set[str] = set()
# Portable packages that also ship Apple-only #if-guarded subfiles (tested partially on Linux,
# full coverage requires the Mac gate).
HYBRID_APPLE_PACKAGES: set[str] = set()
# Packages excluded from Linux builds (Apple-only frameworks, UI modules, or binary xcframeworks),
# plus every package path named in SWIFT_GATE_EXCLUDE.
LINUX_EXCLUDED_PACKAGES = (
    APPLE_ONLY_PACKAGES | VENDOR_EXCLUDED_PACKAGES | _excluded_paths_from_env()
)


# --------------------------------------------------------------------------- #
# Discovery
# --------------------------------------------------------------------------- #
def discover_packages() -> list[Path]:
    """Every portable SwiftPM package directory under apps/, sorted, excluding build dirs."""
    if not APPS_DIR.exists():
        return []
    out = []
    for manifest in sorted(APPS_DIR.glob("**/Package.swift")):
        if any(part in (".build", ".swiftpm") for part in manifest.parts):
            continue
        pkg = manifest.parent
        if rel(pkg) in LINUX_EXCLUDED_PACKAGES:
            continue
        out.append(pkg)
    return out


def resolve_gate_packages(args_paths: list[str]) -> tuple[list[Path], list[str]]:
    """Resolve user-supplied paths to discovered packages (default: all).

    Returns the selected packages in order plus, for the gate, every raw target
    that matched no discovered package (the caller turns those into a blocked run).
    """
    pkgs = discover_packages()
    if not args_paths:
        return pkgs, []
    selected: list[Path] = []
    unmatched: list[str] = []
    for raw in args_paths:
        cand = Path(raw)
        target = (cand if cand.is_absolute() else REPO_ROOT / cand).resolve()
        matches = [target] if target in pkgs else [pkg for pkg in pkgs if target in pkg.parents]
        if not matches:
            # A source file belongs to the nearest enclosing package.
            matches = sorted((pkg for pkg in pkgs if pkg in target.parents),
                             key=lambda pkg: len(pkg.parts), reverse=True)[:1]
        if not matches and len(cand.parts) == 1:
            matches = [pkg for pkg in pkgs if pkg.name == raw]
        if not matches:
            unmatched.append(raw)
        for pkg in matches:
            if pkg not in selected:
                selected.append(pkg)
    return selected, unmatched


def select_packages(args_paths: list[str]) -> list[Path]:
    """Resolve user-supplied paths to discovered packages (default: all)."""
    selected, unmatched = resolve_gate_packages(args_paths)
    for raw in unmatched:
        print(f"warning: no SwiftPM package found for '{raw}'", file=sys.stderr)
    return selected


def rel(path: Path) -> str:
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


# --------------------------------------------------------------------------- #
# Lint: Apple-only import guard
# --------------------------------------------------------------------------- #
def lint_package(pkg_dir: Path) -> list[dict]:
    """Return a list of forbidden-import violations in a package's Swift sources."""
    violations: list[dict] = []
    roots = [pkg_dir / "Sources", pkg_dir / "Tests"]
    files: list[Path] = []
    for root in roots:
        if root.exists():
            files.extend(sorted(root.glob("**/*.swift")))
    for swift_file in files:
        if ".build" in swift_file.parts:
            continue
        try:
            lines = swift_file.read_text(errors="replace").splitlines()
        except OSError:
            continue
        for idx, line in enumerate(lines):
            m = IMPORT_RE.match(line)
            if not m:
                continue
            framework = m.group(1)
            if framework not in FORBIDDEN_FRAMEWORKS:
                continue
            context = line + (lines[idx - 1] if idx > 0 else "")
            if ALLOW_MARKER in context:
                continue
            violations.append({"file": rel(swift_file), "line": idx + 1, "framework": framework})
    return violations


# --------------------------------------------------------------------------- #
# Lint: Swift 6 Linux Synchronous @MainActor test guard
# --------------------------------------------------------------------------- #
def _strip_comment(line: str) -> str:
    """Strip // comment from a line."""
    idx = line.find("//")
    return line[:idx] if idx != -1 else line


def _has_sync_mainactor_suppression(lines: list[str], func_idx: int, block_start_idx: int) -> bool:
    """Return True if suppression marker is on the function line, decorators, or line before."""
    for i in range(block_start_idx, func_idx + 1):
        if ALLOW_SYNC_MAINACTOR_MARKER in lines[i]:
            return True
    if block_start_idx > 0 and ALLOW_SYNC_MAINACTOR_MARKER in lines[block_start_idx - 1]:
        return True
    return False


def _find_decorator_start(lines: list[str], start_idx: int) -> tuple[int, bool]:
    """Scan backward from start_idx to find the start of decorator attributes and if @MainActor is present."""
    idx = start_idx - 1
    has_main_actor = False
    block_start = start_idx
    while idx >= 0:
        raw_line = lines[idx]
        code = _strip_comment(raw_line).strip()
        if not code:
            if raw_line.strip().startswith("//") or raw_line.strip() == "":
                idx -= 1
                continue
            break
        if code.startswith("@"):
            block_start = idx
            if re.search(r"@MainActor\b", code):
                has_main_actor = True
            idx -= 1
        else:
            break
    code_self = _strip_comment(lines[start_idx])
    if re.search(r"@MainActor\b", code_self):
        has_main_actor = True
    return block_start, has_main_actor


def _is_xctest_class(class_header: str) -> bool:
    """Check if a class declaration subclasses XCTestCase."""
    m = re.search(r"\bclass\s+\w+[^:{]*:\s*([^{]+)", class_header)
    if not m:
        return False
    inheritance = m.group(1)
    return bool(re.search(r"\bXCTestCase\b", inheritance))


def _extract_signature(lines: list[str], func_idx: int) -> str:
    """Extract code from func_idx up to the opening brace '{'."""
    parts = []
    for line in lines[func_idx:]:
        code = _strip_comment(line)
        if "{" in code:
            parts.append(code.split("{", 1)[0])
            break
        parts.append(code)
    return " ".join(parts)


def _inspect_test_method(
    lines: list[str],
    idx: int,
    in_mainactor_class: bool,
    swift_file: Path,
) -> dict | None:
    line_code = _strip_comment(lines[idx])
    m = re.search(r"\bfunc\s+(test\w*)\s*\(", line_code)
    if not m:
        return None
    test_name = m.group(1)

    block_start, has_decorator_mainactor = _find_decorator_start(lines, idx)
    sig = _extract_signature(lines, idx)

    is_nonisolated = bool(re.search(r"\bnonisolated\b", sig)) or bool(
        re.search(r"\bnonisolated\b", " ".join(lines[block_start:idx]))
    )
    is_mainactor = (has_decorator_mainactor or in_mainactor_class) and not is_nonisolated
    if not is_mainactor:
        return None

    if re.search(r"\basync\b", sig):
        return None

    if _has_sync_mainactor_suppression(lines, idx, block_start):
        return None

    return {
        "file": rel(swift_file),
        "line": idx + 1,
        "method": test_name,
        "message": f"Synchronous @MainActor test method '{test_name}' will fail/skip on Linux; make it async or nonisolated",
    }


def _lint_test_file(swift_file: Path) -> list[dict]:
    try:
        content = swift_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    lines = content.splitlines()
    violations: list[dict] = []

    brace_depth = 0
    class_stack: list[tuple[int, bool]] = []
    pending_class_header: list[str] = []
    collecting_class = False

    for idx, raw_line in enumerate(lines):
        code = _strip_comment(raw_line)
        if not collecting_class and re.search(r"\bclass\s+\w+", code):
            collecting_class = True
            block_start, _ = _find_decorator_start(lines, idx)
            pending_class_header = list(lines[block_start : idx + 1])
        elif collecting_class:
            pending_class_header.append(raw_line)

        if re.search(r"\bfunc\s+test\w*\s*\(", code):
            in_mainactor_class = any(is_ma for _, is_ma in class_stack)
            v = _inspect_test_method(lines, idx, in_mainactor_class, swift_file)
            if v:
                violations.append(v)

        code_no_strings = re.sub(r'"(?:\\.|[^"\\])*"', '""', code)
        open_count = code_no_strings.count("{")
        close_count = code_no_strings.count("}")

        if collecting_class and "{" in code:
            collecting_class = False
            full_header = " ".join(pending_class_header)
            is_ma = bool(re.search(r"@MainActor\b", full_header)) and _is_xctest_class(full_header)
            class_stack.append((brace_depth + 1, is_ma))
            pending_class_header = []

        brace_depth += open_count - close_count
        while class_stack and brace_depth < class_stack[-1][0]:
            class_stack.pop()

    return violations


def check_sync_mainactor_tests(package_dir: Path) -> list[dict]:
    """Scan Tests/**/*.swift for synchronous @MainActor test methods."""
    tests_dir = package_dir / "Tests"
    if not tests_dir.exists():
        return []
    violations: list[dict] = []
    for swift_file in sorted(tests_dir.glob("**/*.swift")):
        if ".build" in swift_file.parts:
            continue
        violations.extend(_lint_test_file(swift_file))
    return violations


# --------------------------------------------------------------------------- #
# Lint: Swift Lexical Cyclomatic Complexity Analyzer
# --------------------------------------------------------------------------- #
def _scan_line_comment(source: str, idx: int, out: list[str]) -> int:
    """Replace a // line comment with spaces up to newline."""
    n = len(source)
    while idx < n and source[idx] != "\n":
        out.append(" ")
        idx += 1
    return idx


def _scan_block_comment(source: str, idx: int, out: list[str]) -> int:
    """Replace a /* ... */ block comment (supporting nested Swift comments) with spaces/newlines."""
    n = len(source)
    depth = 1
    out.extend((" ", " "))
    idx += 2
    while idx < n and depth > 0:
        pair = source[idx : idx + 2]
        if pair == "/*":
            depth += 1
            out.extend((" ", " "))
            idx += 2
        elif pair == "*/":
            depth -= 1
            out.extend((" ", " "))
            idx += 2
        else:
            out.append("\n" if source[idx] == "\n" else " ")
            idx += 1
    return idx


def _scan_raw_string_body(
    source: str, idx: int, hashes: int, is_multiline: bool, out: list[str]
) -> int:
    """Blank out the body of a Swift raw string literal (#"..."# or #\"\"\"...\"\"\"#)."""
    n = len(source)
    close_delim = ('"""' if is_multiline else '"') + ("#" * hashes)
    escape_prefix = "\\" + ("#" * hashes)
    out.append('"')
    out.extend([" "] * (len(close_delim) - 1))
    while idx < n:
        if source.startswith(escape_prefix, idx) and idx + len(escape_prefix) < n:
            esc_end = idx + len(escape_prefix) + 1
            for ch in source[idx:esc_end]:
                out.append("\n" if ch == "\n" else " ")
            idx = esc_end
        elif source.startswith(close_delim, idx):
            out.extend([" "] * (len(close_delim) - 1))
            out.append('"')
            return idx + len(close_delim)
        elif not is_multiline and source[idx] == "\n":
            return idx
        else:
            out.append("\n" if source[idx] == "\n" else " ")
            idx += 1
    return idx


def _try_scan_raw_string(source: str, idx: int, out: list[str]) -> int | None:
    """Attempt to scan a `#`-delimited Swift raw string starting at `idx`."""
    n = len(source)
    j = idx
    while j < n and source[j] == "#":
        j += 1
    hashes = j - idx
    if j >= n or source[j] != '"':
        return None
    is_multi = source.startswith('"""', j)
    body_idx = j + (3 if is_multi else 1)
    return _scan_raw_string_body(source, body_idx, hashes, is_multi, out)


def _scan_multiline_string(source: str, idx: int, out: list[str]) -> int:
    """Blank out a Swift multiline `\"\"\"...\"\"\"` string literal while preserving line numbers."""
    n = len(source)
    out.extend(('"', " ", " "))
    idx += 3
    while idx < n:
        if source[idx] == "\\" and idx + 1 < n:
            out.append(" ")
            out.append("\n" if source[idx + 1] == "\n" else " ")
            idx += 2
        elif source.startswith('"""', idx):
            out.extend((" ", " ", '"'))
            return idx + 3
        else:
            out.append("\n" if source[idx] == "\n" else " ")
            idx += 1
    return idx


def _scan_single_line_string(source: str, idx: int, out: list[str]) -> int:
    """Blank out a single-line `"..."` string literal while preserving outer quotes."""
    n = len(source)
    out.append('"')
    idx += 1
    while idx < n and source[idx] != "\n":
        if source[idx] == "\\" and idx + 1 < n:
            out.extend((" ", " "))
            idx += 2
        elif source[idx] == '"':
            out.append('"')
            return idx + 1
        else:
            out.append(" ")
            idx += 1
    return idx


def strip_swift_comments_and_strings(source: str) -> str:
    """Strip Swift line/nested-block comments and string literals, preserving line offsets."""
    out: list[str] = []
    idx = 0
    n = len(source)
    while idx < n:
        pair = source[idx : idx + 2]
        if pair == "//":
            idx = _scan_line_comment(source, idx, out)
        elif pair == "/*":
            idx = _scan_block_comment(source, idx, out)
        elif source[idx] == "#":
            next_idx = _try_scan_raw_string(source, idx, out)
            if next_idx is not None:
                idx = next_idx
            else:
                out.append("#")
                idx += 1
        elif source.startswith('"""', idx):
            idx = _scan_multiline_string(source, idx, out)
        elif source[idx] == '"':
            idx = _scan_single_line_string(source, idx, out)
        else:
            out.append(source[idx])
            idx += 1
    return "".join(out)


def _skip_whitespace(text: str, idx: int) -> int:
    n = len(text)
    while idx < n and text[idx].isspace():
        idx += 1
    return idx


def _skip_balanced(
    text: str, idx: int, open_ch: str, close_ch: str, abort_chars: str = ""
) -> int | None:
    """Advance past balanced `open_ch ... close_ch` starting at `idx`, or None if unclosed."""
    n = len(text)
    if idx >= n or text[idx] != open_ch:
        return None
    depth = 1
    idx += 1
    while idx < n and depth > 0:
        ch = text[idx]
        if abort_chars and ch in abort_chars:
            return None
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
        idx += 1
    return idx if depth == 0 else None


def _find_func_body_open(clean: str, idx: int) -> int | None:
    """Locate the opening `{` of a Swift func/init body, returning None for protocol decls."""
    n = len(clean)
    depth = 0
    while idx < n:
        ch = clean[idx]
        if depth == 0:
            if ch == "{":
                return idx
            if ch in ";}":
                return None
            if (ch.isalpha() or ch == "_") and _SWIFT_BODY_STOP_RE.match(clean, idx):
                return None
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(0, depth - 1)
        idx += 1
    return None


def _parse_decl_span(clean: str, match: re.Match[str]) -> dict[str, Any] | None:
    """Parse a matched `func` or `init` token into its signature and `{ ... }` body span."""
    raw_head = " ".join(match.group(1).split())
    name = raw_head[5:].strip() if raw_head.startswith("func ") else raw_head
    pos = _skip_whitespace(clean, match.end())
    if pos < len(clean) and clean[pos] == "<":
        after_generics = _skip_balanced(clean, pos, "<", ">", abort_chars="{};")
        if after_generics is None:
            return None
        pos = _skip_whitespace(clean, after_generics)
    after_params = _skip_balanced(clean, pos, "(", ")")
    if after_params is None:
        return None
    body_open = _find_func_body_open(clean, after_params)
    if body_open is None:
        return None
    body_close = _skip_balanced(clean, body_open, "{", "}")
    if body_close is None:
        return None
    sig = " ".join(clean[match.start() : body_open].split())
    return {
        "name": name,
        "signature": sig,
        "decl_start": match.start(),
        "body_open": body_open,
        "body_close": body_close,
    }


def _can_start_ternary(clean: str, idx: int) -> bool:
    """Return True if `clean[idx]` is a candidate ternary `?` (excluding `??`, `?.`, `T?`, `try?`, `as?`)."""
    n = len(clean)
    if clean[idx] != "?":
        return False
    if (idx > 0 and clean[idx - 1] == "?") or (idx + 1 < n and clean[idx + 1] in "?."):
        return False
    if idx > 0 and clean[idx - 1].isspace():
        return True
    if idx + 1 < n and (clean[idx + 1].isalnum() or clean[idx + 1] in '_"\''):
        prefix = clean[max(0, idx - 6) : idx]
        return not bool(_SWIFT_NON_TERNARY_PREFIX_RE.search(prefix))
    return False


def _is_standalone_equals(clean: str, idx: int) -> bool:
    """Return True if `clean[idx]` is an assignment `=` rather than `==`, `!=`, `<=`, `>=`."""
    if clean[idx] != "=":
        return False
    prev_ch = clean[idx - 1] if idx > 0 else ""
    next_ch = clean[idx + 1] if idx + 1 < len(clean) else ""
    return prev_ch not in "=!<>+-*/%&|^~" and next_ch not in "=>"


def _check_depth_zero_ternary_char(clean: str, pos: int, saw_expr: bool) -> bool | None:
    """Check a depth-0 character while scanning for a ternary `:`; None means keep scanning."""
    ch = clean[pos]
    if ch == ":":
        return saw_expr
    if ch in ";{}),]" or _is_standalone_equals(clean, pos):
        return False
    if (ch.isalpha() or ch == "_") and _SWIFT_BODY_STOP_RE.match(clean, pos):
        return False
    return None


def _has_matching_ternary_colon(clean: str, start_idx: int) -> bool:
    """Scan forward from after `?` to verify a non-empty then-branch and matching `:`."""
    n = len(clean)
    depth = 0
    saw_expr = False
    pos = start_idx
    while pos < n:
        ch = clean[pos]
        if depth == 0:
            verdict = _check_depth_zero_ternary_char(clean, pos, saw_expr)
            if verdict is not None:
                return verdict
        if ch in "([":
            depth += 1
            saw_expr = True
        elif ch in ")]":
            depth -= 1
        elif not ch.isspace():
            saw_expr = True
        pos += 1
    return False


def _count_ternary_ops(body: str) -> int:
    """Count ternary `? :` operators in stripped Swift code."""
    count = 0
    pos = body.find("?")
    while pos != -1:
        if _can_start_ternary(body, pos) and _has_matching_ternary_colon(body, pos + 1):
            count += 1
        pos = body.find("?", pos + 1)
    return count


def _blank_nested_bodies(
    clean: str, body_open: int, body_close: int, all_spans: list[dict[str, Any]]
) -> str:
    """Blank nested `func`/`init` declarations inside an outer body to avoid double-counting."""
    base = body_open + 1
    inner_end = body_close - 1
    chars = list(clean[base:inner_end])
    for other in all_spans:
        if body_open < other["decl_start"] and other["body_close"] <= inner_end:
            rel_lo = other["decl_start"] - base
            rel_hi = other["body_close"] - base
            for k in range(rel_lo, rel_hi):
                if chars[k] != "\n":
                    chars[k] = " "
    return "".join(chars)


def _count_swift_decisions(body: str) -> int:
    """Count cyclomatic decision points in a stripped Swift function body."""
    return (
        len(_SWIFT_DECISION_KW_RE.findall(body))
        + len(_SWIFT_BOOL_OP_RE.findall(body))
        + _count_ternary_ops(body)
    )


def _has_complexity_suppression(
    raw_lines: list[str], decl_line_idx: int, body_line_idx: int
) -> bool:
    """Return True if `// swift-ci: allow-complexity` appears on preceding, attribute, or signature lines."""
    if not raw_lines:
        return False
    block_start, _ = _find_decorator_start(raw_lines, decl_line_idx)
    lo = max(0, block_start - 1)
    hi = min(len(raw_lines) - 1, body_line_idx)
    return any(ALLOW_COMPLEXITY_MARKER in raw_lines[i] for i in range(lo, hi + 1))


def analyze_swift_source(
    source: str,
    file_label: str = "<memory>",
    max_cc: int = DEFAULT_MAX_COMPLEXITY,
) -> list[dict[str, Any]]:
    """Analyze Swift source code and return per-function cyclomatic complexity records."""
    clean = strip_swift_comments_and_strings(source)
    raw_lines = source.splitlines()
    line_starts = [0] + [i + 1 for i, ch in enumerate(clean) if ch == "\n"]
    spans = [
        span
        for m in _SWIFT_DECL_RE.finditer(clean)
        if (span := _parse_decl_span(clean, m)) is not None
    ]
    results: list[dict[str, Any]] = []
    for span in spans:
        decl_line = bisect_right(line_starts, span["decl_start"])
        body_open_line = bisect_right(line_starts, span["body_open"])
        end_line = bisect_right(line_starts, max(span["decl_start"], span["body_close"] - 1))
        own_body = _blank_nested_bodies(clean, span["body_open"], span["body_close"], spans)
        decisions = _count_swift_decisions(own_body)
        cc = 1 + decisions
        suppressed = _has_complexity_suppression(raw_lines, decl_line - 1, body_open_line - 1)
        results.append(
            {
                "file": file_label,
                "name": span["name"],
                "signature": span["signature"],
                "line": decl_line,
                "end_line": end_line,
                "cyclomatic": cc,
                "decisions": decisions,
                "exceeds_ceiling": cc > max_cc,
                "suppressed": suppressed,
            }
        )
    return results


def analyze_swift_file(
    swift_file: Path, max_cc: int = DEFAULT_MAX_COMPLEXITY
) -> list[dict[str, Any]]:
    """Read a Swift file and return per-function cyclomatic complexity records."""
    try:
        content = swift_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return analyze_swift_source(content, file_label=rel(swift_file), max_cc=max_cc)


def _should_skip_swift_path(swift_file: Path, allow_vendor: bool) -> bool:
    if any(part in _SWIFT_SKIP_PARTS for part in swift_file.parts):
        return True
    if not allow_vendor and "Vendor" in swift_file.parts:
        return True
    return False


def _expand_complexity_target(target: Path) -> list[Path]:
    """Expand one file, SwiftPM package, or directory into sorted `.swift` paths."""
    allow_vendor = "Vendor" in target.parts
    if target.is_file():
        return [target] if target.suffix == ".swift" else []
    if not target.is_dir():
        return []
    if (target / "Package.swift").is_file():
        roots = [r for r in (target / "Sources", target / "Tests") if r.exists()]
    else:
        roots = [target]
    found: list[Path] = []
    for root in roots:
        for sf in sorted(root.glob("**/*.swift")):
            if not _should_skip_swift_path(sf, allow_vendor=allow_vendor):
                found.append(sf)
    return found


def collect_swift_files(paths: list[str]) -> list[Path]:
    """Collect deduplicated Swift files from user-supplied files, packages, or directories."""
    raw_targets = paths if paths else ([str(APPS_DIR)] if APPS_DIR.exists() else [])
    seen: set[Path] = set()
    ordered: list[Path] = []
    for raw in raw_targets:
        cand = Path(raw)
        target = (cand if cand.is_absolute() else REPO_ROOT / cand).resolve()
        if not target.exists():
            print(f"warning: Swift path not found: '{raw}'", file=sys.stderr)
            continue
        for sf in _expand_complexity_target(target):
            resolved = sf.resolve()
            if resolved not in seen:
                seen.add(resolved)
                ordered.append(sf)
    return ordered


def _percentile(sorted_values: list[int], q: float) -> float:
    """Compute linear-interpolated percentile `q` in [0, 1] on pre-sorted values."""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    pos = (len(sorted_values) - 1) * q
    lo = int(pos)
    hi = min(len(sorted_values) - 1, lo + 1)
    frac = pos - lo
    return round(sorted_values[lo] + frac * (sorted_values[hi] - sorted_values[lo]), 1)


def _partition_complexity_records(
    all_funcs: list[dict[str, Any]],
) -> tuple[list[int], list[int], list[dict[str, Any]], list[dict[str, Any]]]:
    active_ccs: list[int] = []
    all_ccs: list[int] = []
    violations: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []
    for item in all_funcs:
        cc = item["cyclomatic"]
        all_ccs.append(cc)
        if item["suppressed"]:
            if item["exceeds_ceiling"]:
                suppressed.append(item)
        else:
            active_ccs.append(cc)
            if item["exceeds_ceiling"]:
                violations.append(item)
    sort_key = lambda f: (-f["cyclomatic"], f["file"], f["line"])
    violations.sort(key=sort_key)
    suppressed.sort(key=sort_key)
    active_ccs.sort()
    all_ccs.sort()
    return active_ccs, all_ccs, violations, suppressed


def summarize_swift_complexity(
    paths: list[str], max_cc: int = DEFAULT_MAX_COMPLEXITY
) -> dict[str, Any]:
    """Scan Swift paths and compute aggregate metrics, P95, and ranked hotspots > max_cc."""
    files = collect_swift_files(paths)
    all_funcs: list[dict[str, Any]] = []
    for sf in files:
        all_funcs.extend(analyze_swift_file(sf, max_cc=max_cc))

    active_ccs, all_ccs, violations, suppressed = _partition_complexity_records(all_funcs)
    mean_cc = round(sum(all_ccs) / len(all_ccs), 2) if all_ccs else 0.0
    total_decisions = 0
    for item in all_funcs:
        total_decisions += item["decisions"]
    return {
        "ok": len(violations) == 0,
        "max_cc_ceiling": max_cc,
        "files_scanned": len(files),
        "functions_count": len(all_funcs),
        "total_decisions": total_decisions,
        "max_cc": active_ccs[-1] if active_ccs else 0,
        "raw_max_cc": all_ccs[-1] if all_ccs else 0,
        "mean_cc": mean_cc,
        "p95_cc": _percentile(active_ccs, 0.95),
        "suppressed_count": len(suppressed),
        "violations": violations,
        "suppressed": suppressed,
    }


def check_package_complexity(
    pkg_dir: Path, max_cc: int = DEFAULT_MAX_COMPLEXITY
) -> list[dict[str, Any]]:
    """Return unsuppressed cyclomatic complexity hotspots (> max_cc) in a package's Sources/."""
    sources_dir = pkg_dir / "Sources"
    if not sources_dir.exists():
        return []
    hotspots: list[dict[str, Any]] = []
    for sf in sorted(sources_dir.glob("**/*.swift")):
        if _should_skip_swift_path(sf, allow_vendor=False):
            continue
        for item in analyze_swift_file(sf, max_cc=max_cc):
            if item["exceeds_ceiling"] and not item["suppressed"]:
                hotspots.append(item)
    hotspots.sort(key=lambda f: (-f["cyclomatic"], f["file"], f["line"]))
    return hotspots


# --------------------------------------------------------------------------- #
# Build / test execution (native or docker)
# --------------------------------------------------------------------------- #
def use_native(args) -> bool:
    if args.native:
        return True
    if args.docker:
        return False
    return shutil.which("swift") is not None


def _swift_steps(mode: str, scratch: str | None = None) -> list[list[str]]:
    common = ["--scratch-path", scratch] if scratch else []
    if BUILD_JOBS:
        common += ["--jobs", BUILD_JOBS]
    if mode == "build":
        return [["swift", "build", *common]]
    # test implies build
    return [["swift", "build", *common], ["swift", "test", *common]]


def generate_container_name(pkg_name: str) -> str:
    clean_pkg = re.sub(r"[^a-zA-Z0-9_.-]", "-", pkg_name)
    rand = secrets.token_hex(4)
    return f"swiftci-{clean_pkg}-{os.getpid()}-{rand}"


def _decode_output(data: str | bytes | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return str(data)


def _format_timeout_message(output: str, step_timeout: float) -> str:
    lines = output.strip().splitlines()[-60:]
    tail = "\n".join(lines)
    t_val = int(step_timeout) if step_timeout == int(step_timeout) else step_timeout
    timeout_line = f"TIMEOUT after {t_val} s"
    return f"{tail}\n{timeout_line}" if tail else timeout_line


def get_default_step_timeout() -> float:
    env_val = os.environ.get("SWIFT_GATE_STEP_TIMEOUT")
    if env_val:
        try:
            return float(env_val)
        except ValueError:
            pass
    return DEFAULT_STEP_TIMEOUT


def resolve_step_timeout(timeout: float | None = None) -> float:
    """Resolve wall-clock step timeout from explicit arg, env var, or default (1200s)."""
    if timeout is not None:
        return float(timeout)
    return get_default_step_timeout()


def find_apps_ancestor(pkg_dir: Path) -> Path | None:
    """Return the nearest ancestor directory named 'apps', or None."""
    resolved = pkg_dir.resolve()
    for parent in resolved.parents:
        if parent.name == "apps":
            return parent
    return None


def get_default_cache_dir(pkg_dir: Path) -> Path:
    """Default build cache directory: $FAST_TMP/swiftci-cache/<sha1>, falling back to /tmp/swiftci-cache/<sha1>."""
    try:
        resolved = pkg_dir.resolve()
    except (OSError, AssertionError):
        resolved = pkg_dir
    pkg_hash = hashlib.sha1(str(resolved).encode("utf-8")).hexdigest()
    fast_tmp = os.environ.get("FAST_TMP")
    base = Path(fast_tmp) if fast_tmp else Path("/tmp")
    return base / "swiftci-cache" / pkg_hash


def _tree_suffix(apps_ancestor: Path) -> str:
    """Per-checkout cache suffix, opt-in via KIT_SWIFT_SCRATCH_PER_TREE=1.

    The default slug is the package's path under apps/, so every worktree and clone of
    the repository shares one scratch directory per package. Builds are serialised, but
    alternating between trees left stale objects behind (wrong test values and
    `free(): invalid pointer`, observed 2026-11-09 with several clones building one
    package). Callers that build the same package from more than one tree set the
    variable and get one cache per checkout.
    """
    if os.environ.get("KIT_SWIFT_SCRATCH_PER_TREE") != "1":
        return ""
    digest = hashlib.sha1(str(apps_ancestor.resolve()).encode()).hexdigest()[:8]
    return f"-t{digest}"


def _get_package_slug(package_dir: Path) -> str:
    """Disambiguate packages by relative path under apps/ or package name (e.g. ios-MyCore)."""
    apps_ancestor = find_apps_ancestor(package_dir)
    if apps_ancestor is not None:
        try:
            rel_path = package_dir.resolve().relative_to(apps_ancestor.resolve())
            parts = [re.sub(r"[^a-zA-Z0-9_.-]", "-", p) for p in rel_path.parts if p]
            slug = "-".join(parts)
            if slug and slug != ".":
                return slug + _tree_suffix(apps_ancestor)
        except (ValueError, OSError):
            pass
    return re.sub(r"[^a-zA-Z0-9_.-]", "-", package_dir.name)


def _get_scratch_root_candidates() -> list[Path]:
    if os.environ.get("KIT_SWIFT_SCRATCH_ROOT"):
        return [Path(os.environ["KIT_SWIFT_SCRATCH_ROOT"])]
    candidates = []
    hot_tmp = os.environ.get("HOT_TMP")
    if hot_tmp:
        candidates.append(Path(hot_tmp) / "swift-scratch")
    candidates.append(Path("/dev/shm/kit/swift-scratch"))
    return candidates


def _check_scratch_root_candidate(root: Path, slug: str) -> Path | None:
    check_path = root
    while not check_path.exists() and check_path.parent != check_path:
        check_path = check_path.parent
    if not check_path.exists():
        return None
    try:
        usage = shutil.disk_usage(check_path)
        if usage.free < MIN_SCRATCH_FREE_BYTES:
            return None
    except OSError:
        return None

    scratch_dir = root / slug
    try:
        scratch_dir.mkdir(parents=True, exist_ok=True)
        if not os.access(scratch_dir, os.W_OK):
            return None
        # One spelling per physical directory. The scratch root is mounted into the
        # container at its host path and clang records that path in the module cache,
        # so `$HOT_TMP/swift-scratch` and `/dev/shm/kit/swift-scratch` (the same
        # symlinked directory) invalidated each other's PCH files and failed builds
        # that had nothing wrong with them (measured 2026-11-09, five packages).
        return scratch_dir.resolve()
    except OSError:
        return None


STALE_MODULE_CACHE_MARKER = "PCH was compiled with module cache path"


def _purge_scratch(scratch_dir: Path) -> None:
    """Empty one package's scratch directory so the next build starts cold."""
    shutil.rmtree(scratch_dir, ignore_errors=True)
    scratch_dir.mkdir(parents=True, exist_ok=True)


def _resolve_scratch_path(package_dir: Path, no_scratch_cache: bool = False) -> Path | None:
    """Resolve a writable RAM-disk scratch path with >= 1 GB free space for package_dir."""
    if no_scratch_cache or os.environ.get("KIT_SWIFT_NO_SCRATCH") == "1":
        return None

    slug = _get_package_slug(package_dir)
    for root in _get_scratch_root_candidates():
        scratch_dir = _check_scratch_root_candidate(root, slug)
        if scratch_dir is not None:
            return scratch_dir
    return None


def _run_native_step_popen(
    argv: list[str], pkg_dir: Path, step_timeout: float, quiet: bool
) -> tuple[bool, str]:
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(pkg_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=step_timeout)
            out = (stdout or "") + (stderr or "")
            return proc.returncode == 0, out
        except subprocess.TimeoutExpired as exc:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            out = _decode_output(exc.stdout) + _decode_output(exc.stderr)
            msg = _format_timeout_message(out, step_timeout)
            if not quiet:
                print(msg)
            return False, msg
    except OSError as err:
        return False, f"{BLOCKED_TOOLCHAIN_PHRASE}: failed to run {argv[0]}: {err}"


def _run_native_step_runner(
    argv: list[str], pkg_dir: Path, step_timeout: float, quiet: bool, runner: Any
) -> tuple[bool, str]:
    try:
        proc = runner(
            argv,
            cwd=str(pkg_dir),
            capture_output=True,
            text=True,
            check=False,
            timeout=step_timeout,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        return proc.returncode == 0, out
    except subprocess.TimeoutExpired as exc:
        out = _decode_output(exc.stdout) + _decode_output(exc.stderr)
        msg = _format_timeout_message(out, step_timeout)
        if not quiet:
            print(msg)
        return False, msg


def run_native(
    pkg_dir: Path,
    mode: str,
    timeout: float | None = None,
    quiet: bool = False,
    no_scratch_cache: bool = False,
    *,
    runner: Any = None,
    scratch_dir: Path | None = None,
) -> tuple[bool, str]:
    if scratch_dir is None:
        scratch_dir = _resolve_scratch_path(pkg_dir, no_scratch_cache=no_scratch_cache)
    scratch = str(scratch_dir) if scratch_dir is not None else None
    chunks: list[str] = []
    step_timeout = resolve_step_timeout(timeout)
    steps = _swift_steps(mode, scratch)

    for argv in steps:
        if runner is not None:
            ok, out = _run_native_step_runner(argv, pkg_dir, step_timeout, quiet, runner)
        else:
            ok, out = _run_native_step_popen(argv, pkg_dir, step_timeout, quiet)
        chunks.append(out)
        if not ok:
            return False, "".join(chunks)

    return True, "".join(chunks)


def build_docker_argv(
    pkg_dir: Path,
    mode: str,
    cache_dir: Path | None = None,
    mount_dir: Path | None = None,
    image: str = DEFAULT_IMAGE,
    uid: int = 1000,
    gid: int = 1000,
    *,
    container_name: str | None = None,
    cgroup_parent: str | None = None,
    scratch_dir: Path | None = None,
    scratch_root: Path | None = None,
) -> list[str]:
    """Pure function constructing the `docker run` command line for building/testing a package."""
    if container_name is None:
        container_name = generate_container_name(pkg_dir.name)

    if mount_dir is not None:
        rel_pkg = pkg_dir.relative_to(mount_dir).as_posix()
        workdir = f"{CONTAINER_APPS_DIR}/{rel_pkg}" if rel_pkg != "." else CONTAINER_APPS_DIR
        mount_source = str(mount_dir)
    else:
        mount_source = str(pkg_dir)
        workdir = CONTAINER_APPS_DIR

    if scratch_dir is not None:
        actual_scratch_root = scratch_root if scratch_root is not None else scratch_dir.parent
        scratch_mount = f"{actual_scratch_root}:{actual_scratch_root}"
        steps = _swift_steps(mode, str(scratch_dir))
    else:
        actual_cache = cache_dir if cache_dir is not None else get_default_cache_dir(pkg_dir)
        cache_str = str(actual_cache)
        scratch_mount = f"{cache_str}:{CONTAINER_SCRATCH_DIR}"
        steps = _swift_steps(mode, CONTAINER_SCRATCH_DIR)

    joined = " && ".join(" ".join(step) for step in steps)

    cmd = [
        "docker",
        "run",
        "--name",
        container_name,
        "--rm",
        f"--cpus={DOCKER_CPUS}",
        f"--memory={DOCKER_MEMORY}",
        f"--memory-swap={DOCKER_MEMORY}",
    ]
    if cgroup_parent is not None:
        cmd.append(f"--cgroup-parent={cgroup_parent}")
    cmd += [
        "--user",
        f"{uid}:{gid}",
        "-e",
        "HOME=/tmp",
        "-v",
        f"{mount_source}:{CONTAINER_APPS_DIR}",
        "-v",
        scratch_mount,
        "-w",
        workdir,
        image,
        "bash",
        "-lc",
        joined,
    ]
    return cmd


class CacheUnavailable(RuntimeError):
    """The host cannot create the requested Docker build cache."""


def _resolve_docker_cache_and_scratch(
    resolved_pkg: Path,
    cache_dir: Path | None,
    no_scratch_cache: bool,
    scratch_dir: Path | None,
) -> tuple[Path | None, Path | None, Path | None]:
    if cache_dir is not None:
        resolved_cache = cache_dir.resolve()
        try:
            resolved_cache.mkdir(parents=True, exist_ok=True)
        except OSError as err:
            raise CacheUnavailable(
                f"Failed to create cache directory '{resolved_cache}': {err}"
            ) from err
        return resolved_cache, None, None

    scratch_dir_to_use = scratch_dir or _resolve_scratch_path(
        resolved_pkg, no_scratch_cache=no_scratch_cache
    )
    if scratch_dir_to_use is not None:
        return None, scratch_dir_to_use, scratch_dir_to_use.parent

    resolved_cache = get_default_cache_dir(resolved_pkg)
    try:
        resolved_cache.mkdir(parents=True, exist_ok=True)
    except OSError as err:
        raise CacheUnavailable(f"Failed to create cache directory '{resolved_cache}': {err}") from err
    return resolved_cache, None, None


def run_docker(
    pkg_dir: Path,
    mode: str,
    image: str = DEFAULT_IMAGE,
    cache_dir: Path | None = None,
    timeout: float | None = None,
    quiet: bool = False,
    no_scratch_cache: bool = False,
    *,
    runner: Any = None,
    scratch_dir: Path | None = None,
) -> tuple[bool, str]:
    resolved_pkg = pkg_dir.resolve()
    mount_dir = find_apps_ancestor(resolved_pkg)
    resolved_cache, scratch_dir_to_use, scratch_root_to_use = _resolve_docker_cache_and_scratch(
        resolved_pkg, cache_dir, no_scratch_cache, scratch_dir
    )

    uid = os.getuid() if hasattr(os, "getuid") else 1000
    gid = os.getgid() if hasattr(os, "getgid") else 1000

    container_name = generate_container_name(resolved_pkg.name)
    cmd = build_docker_argv(
        pkg_dir=resolved_pkg,
        mode=mode,
        cache_dir=resolved_cache,
        mount_dir=mount_dir,
        image=image,
        uid=uid,
        gid=gid,
        container_name=container_name,
        scratch_dir=scratch_dir_to_use,
        scratch_root=scratch_root_to_use,
    )
    step_timeout = resolve_step_timeout(timeout)
    run_fn = runner if runner is not None else subprocess.run

    ok, output = _run_docker_locked(run_fn, cmd, container_name, step_timeout, quiet)
    if not ok and scratch_dir_to_use is not None and STALE_MODULE_CACHE_MARKER in output:
        # A cache built under another path spelling can never succeed again;
        # rebuild it once from clean instead of reporting a code failure.
        print(
            f"swift: stale module cache in {scratch_dir_to_use}; purging and rebuilding once",
            file=sys.stderr,
        )
        _purge_scratch(scratch_dir_to_use)
        retry_name = generate_container_name(resolved_pkg.name)
        retry_cmd = [retry_name if arg == container_name else arg for arg in cmd]
        ok, output = _run_docker_locked(run_fn, retry_cmd, retry_name, step_timeout, quiet)
    return ok, output


def _run_docker_locked(run_fn, cmd, container_name, step_timeout, quiet) -> tuple[bool, str]:
    try:
        proc = run_fn(cmd, capture_output=True, text=True, check=False, timeout=step_timeout)
        return proc.returncode == 0, (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired as exc:
        run_fn(["docker", "kill", container_name], capture_output=True, check=False)
        msg = _format_timeout_message(_decode_output(exc.stdout) + _decode_output(exc.stderr), step_timeout)
        if not quiet:
            print(msg)
        return False, msg


def run_mode(
    pkg_dir: Path,
    mode: str,
    native: bool,
    image: str,
    cache_dir: Path | None = None,
    timeout: float | None = None,
    quiet: bool = False,
    no_scratch_cache: bool = False,
) -> dict:
    start = time.monotonic()
    ok, output = (
        run_native(
            pkg_dir,
            mode,
            timeout=timeout,
            quiet=quiet,
            no_scratch_cache=no_scratch_cache,
        )
        if native
        else run_docker(
            pkg_dir,
            mode,
            image,
            cache_dir=cache_dir,
            timeout=timeout,
            quiet=quiet,
            no_scratch_cache=no_scratch_cache,
        )
    )
    return {
        "ok": ok,
        "duration_s": round(time.monotonic() - start, 1),
        "output": output,
    }


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def _rel_to(path: Path, root: Path | None = None) -> str:
    if root is not None:
        try:
            return str(path.resolve().relative_to(root.resolve()))
        except ValueError:
            pass
    return rel(path)


def _has_marker(raw_lines: list[str], line_no: int, marker: str) -> bool:
    idx = line_no - 1
    if 0 <= idx < len(raw_lines) and marker in raw_lines[idx]:
        return True
    if idx - 1 >= 0 and marker in raw_lines[idx - 1]:
        return True
    return False


def check_swift6_package_manifest(
    manifest_path: Path, repo_root: Path | None = None
) -> list[dict[str, Any]]:
    """Verify Package.swift uses swift-tools-version >= 6.0 and no unwaived Swift 5 downgrades."""
    try:
        raw_text = manifest_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    raw_lines = raw_text.splitlines()
    file_label = _rel_to(manifest_path, repo_root)
    violations: list[dict[str, Any]] = []

    first_idx, first_line = next(
        ((i, ln) for i, ln in enumerate(raw_lines) if ln.strip()), (0, "")
    )
    if not any(ALLOW_SWIFT5_MODE_MARKER in ln for ln in raw_lines[:3]):
        m = _SWIFT_TOOLS_VERSION_RE.match(first_line.strip())
        if not m or int(m.group(1)) < 6:
            violations.append(
                {
                    "file": file_label,
                    "line": first_idx + 1,
                    "kind": "manifest_tools_version",
                    "message": "Package.swift must declare `// swift-tools-version: 6.0` (or newer)",
                }
            )

    clean = strip_swift_comments_and_strings(raw_text)
    for pattern, msg in _SWIFT_V5_SETTING_RES:
        for match in pattern.finditer(clean):
            line_no = clean[: match.start()].count("\n") + 1
            if not _has_marker(raw_lines, line_no, ALLOW_SWIFT5_MODE_MARKER):
                violations.append(
                    {
                        "file": file_label,
                        "line": line_no,
                        "kind": "manifest_swift5_downgrade",
                        "message": msg,
                    }
                )
    return violations


def check_swift6_project_yml(
    project_yml: Path, repo_root: Path | None = None
) -> list[dict[str, Any]]:
    """Verify XcodeGen project.yml enforces SWIFT_VERSION >= 6.0 and no strict-concurrency downgrade."""
    try:
        raw_lines = project_yml.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    file_label = _rel_to(project_yml, repo_root)
    violations: list[dict[str, Any]] = []
    saw_swift_version = False

    for idx, raw in enumerate(raw_lines, start=1):
        code = raw.split("#", 1)[0]
        if not code.strip():
            continue
        m_ver = _PROJECT_YML_SWIFT_VERSION_RE.match(code)
        if m_ver:
            saw_swift_version = True
            major = int(m_ver.group(1).split(".", 1)[0])
            if major < 6 and not _has_marker(raw_lines, idx, ALLOW_SWIFT5_MODE_MARKER):
                violations.append(
                    {
                        "file": file_label,
                        "line": idx,
                        "kind": "manifest_swift_version",
                        "message": f"SWIFT_VERSION must be >= 6.0 (found {m_ver.group(1)})",
                    }
                )
        m_strict = _PROJECT_YML_STRICT_RE.match(code)
        if m_strict and not _has_marker(raw_lines, idx, ALLOW_SWIFT5_MODE_MARKER):
            violations.append(
                {
                    "file": file_label,
                    "line": idx,
                    "kind": "manifest_strict_concurrency",
                    "message": f"SWIFT_STRICT_CONCURRENCY must not downgrade to '{m_strict.group(1)}'",
                }
            )

    if not saw_swift_version and not any(ALLOW_SWIFT5_MODE_MARKER in ln for ln in raw_lines[:3]):
        violations.append(
            {
                "file": file_label,
                "line": 1,
                "kind": "manifest_swift_version",
                "message": "project.yml must declare `SWIFT_VERSION: 6.0`",
            }
        )
    return violations


def check_repo_manifests(repo_root: Path | None = None) -> list[dict[str, Any]]:
    """Audit all non-vendor Package.swift and project.yml manifests under apps/ and clients/."""
    root = (repo_root if repo_root is not None else REPO_ROOT).resolve()
    violations: list[dict[str, Any]] = []
    skip_parts = _SWIFT_SKIP_PARTS | {"Vendor"}
    for subdir in ("apps", "clients"):
        base = root / subdir
        if not base.is_dir():
            continue
        for fname, checker in (
            ("Package.swift", check_swift6_package_manifest),
            ("project.yml", check_swift6_project_yml),
        ):
            for path in sorted(base.rglob(fname)):
                rel_parts = path.relative_to(root).parts
                if any(part in skip_parts for part in rel_parts):
                    continue
                violations.extend(checker(path, repo_root=root))
    return violations


def check_unsafe_c_globals_file(
    swift_file: Path, repo_root: Path | None = None
) -> list[dict[str, Any]]:
    """Flag non-concurrency-safe Darwin C globals like vm_kernel_page_size."""
    try:
        raw_text = swift_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    raw_lines = raw_text.splitlines()
    clean_lines = strip_swift_comments_and_strings(raw_text).splitlines()
    file_label = _rel_to(swift_file, repo_root)
    violations: list[dict[str, Any]] = []
    for idx, cline in enumerate(clean_lines, start=1):
        match = _UNSAFE_C_GLOBAL_RE.search(cline)
        if not match or _has_marker(raw_lines, idx, ALLOW_UNSAFE_C_GLOBAL_MARKER):
            continue
        violations.append(
            {
                "file": file_label,
                "line": idx,
                "kind": "unsafe_c_global",
                "symbol": match.group(0),
                "message": (
                    f"'{match.group(0)}' is non-Sendable/nonisolated-unsafe under Swift 6 on Darwin; "
                    "use `host_page_size(mach_host_self(), &rawPageSize)`"
                ),
            }
        )
    return violations


def check_package_unsafe_c_globals(
    pkg_dir: Path, repo_root: Path | None = None
) -> list[dict[str, Any]]:
    """Scan Sources/ and Tests/ of a SwiftPM package for unsafe Darwin C globals."""
    violations: list[dict[str, Any]] = []
    for root_name in ("Sources", "Tests"):
        root = pkg_dir / root_name
        if not root.exists():
            continue
        for swift_file in sorted(root.glob("**/*.swift")):
            if _should_skip_swift_path(swift_file, allow_vendor=False):
                continue
            violations.extend(check_unsafe_c_globals_file(swift_file, repo_root=repo_root))
    return violations


def parse_added_diff_lines(diff_text: str) -> dict[str, list[tuple[int, str]]]:
    """Parse unified git diff text into {rel_path: [(new_lineno, added_line), ...]}."""
    files: dict[str, list[tuple[int, str]]] = {}
    path: str | None = None
    new_ln = 0
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            path = line[6:]
            files.setdefault(path, [])
        elif line.startswith("+++ "):
            path = None
        elif line.startswith("@@"):
            m = re.search(r"\+(\d+)(?:,(\d+))?", line)
            new_ln = int(m.group(1)) if m else 0
        elif path is None:
            continue
        elif line.startswith("+") and not line.startswith("+++"):
            files[path].append((new_ln, line[1:]))
            new_ln += 1
        elif line.startswith(" "):
            new_ln += 1
    return {p: rows for p, rows in files.items() if rows}


def _changed_diff_paths(diff_text: str) -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            p = line[6:]
            if p not in seen:
                seen.add(p)
                paths.append(p)
    return paths


def _has_escape_hatch_justification(
    raw_line: str, line_no: int, file_lines: list[str] | None, diff_map: dict[int, str]
) -> bool:
    if "//" in raw_line and raw_line.split("//", 1)[1].strip():
        return True
    for offset in (1, 2, 3):
        ln = line_no - offset
        if ln < 1:
            break
        if file_lines is not None and ln <= len(file_lines):
            prev = file_lines[ln - 1]
        else:
            prev = diff_map.get(ln, "")
        s = prev.strip()
        if s.startswith("//") and s.lstrip("/").strip():
            return True
        if s.endswith("*/"):
            return True
        if s == "" or s.startswith("@"):
            continue
        break
    return False


def _window_text(
    line_no: int, span: int, file_lines: list[str] | None, diff_map: dict[int, str]
) -> str:
    parts: list[str] = []
    for ln in range(line_no, line_no + span + 1):
        if file_lines is not None and ln <= len(file_lines):
            parts.append(file_lines[ln - 1])
        elif ln in diff_map:
            parts.append(diff_map[ln])
    return "\n".join(parts)


def _check_swift_diff_file(
    rel_path: str,
    added_lines: list[tuple[int, str]],
    root: Path,
    blocking: list[dict[str, Any]],
    advisory: list[dict[str, Any]],
) -> None:
    full_path = root / rel_path
    file_lines: list[str] | None = None
    clean_file_lines: list[str] | None = None
    if full_path.is_file():
        raw_text = full_path.read_text(encoding="utf-8", errors="replace")
        file_lines = raw_text.splitlines()
        clean_file_lines = strip_swift_comments_and_strings(raw_text).splitlines()
        file_has_mainactor = any("@MainActor" in ln for ln in clean_file_lines)
    else:
        file_has_mainactor = any("@MainActor" in _strip_comment(t) for _, t in added_lines)

    diff_map = {ln: txt for ln, txt in added_lines}
    for ln, raw_line in added_lines:
        clean_line = (
            clean_file_lines[ln - 1]
            if clean_file_lines is not None and 1 <= ln <= len(clean_file_lines)
            else strip_swift_comments_and_strings(raw_line)
        )
        if not clean_line.strip():
            continue

        m_c = _UNSAFE_C_GLOBAL_RE.search(clean_line)
        if m_c and ALLOW_UNSAFE_C_GLOBAL_MARKER not in raw_line:
            prev_raw = (
                file_lines[ln - 2]
                if file_lines is not None and 2 <= ln <= len(file_lines) + 1
                else diff_map.get(ln - 1, "")
            )
            if ALLOW_UNSAFE_C_GLOBAL_MARKER not in prev_raw:
                blocking.append(
                    {
                        "file": rel_path,
                        "line": ln,
                        "kind": "swift6-unsafe-c-global",
                        "message": f"'{m_c.group(0)}' is rejected in Swift 6 on Darwin; use host_page_size()",
                        "evidence": raw_line.strip(),
                    }
                )

        m_esc = _ESCAPE_HATCH_RE.search(clean_line)
        if m_esc and not _has_escape_hatch_justification(raw_line, ln, file_lines, diff_map):
            blocking.append(
                {
                    "file": rel_path,
                    "line": ln,
                    "kind": "swift6-escape-hatch-unjustified",
                    "message": (
                        f"New `{m_esc.group(0)}` requires an inline or preceding-line comment "
                        "explaining the synchronising lock or isolation invariant"
                    ),
                    "evidence": raw_line.strip(),
                }
            )

        if _STATIC_REGEX_LET_RE.search(clean_line):
            advisory.append(
                {
                    "file": rel_path,
                    "line": ln,
                    "kind": "swift6-regex-static-let",
                    "message": "`static let` Regex literal is non-Sendable in Swift 6; inline the literal or wrap cleanly",
                    "evidence": raw_line.strip(),
                }
            )
        if file_has_mainactor and re.search(r"\bTask\.detached\b", clean_line):
            win = _window_text(ln, 5, file_lines, diff_map)
            if re.search(r"\bself\.", win):
                advisory.append(
                    {
                        "file": rel_path,
                        "line": ln,
                        "kind": "swift6-task-detached-self",
                        "message": "`Task.detached` inside @MainActor type references `self.`; isolate work or hop via `Task { @MainActor in ... }`",
                        "evidence": raw_line.strip(),
                    }
                )
        if file_has_mainactor and re.search(r"\bdeinit\s*\{", clean_line):
            win = _window_text(ln, 8, file_lines, diff_map)
            if re.search(r"\bTask\s*\{\s*@MainActor\b|\bself\.", win):
                advisory.append(
                    {
                        "file": rel_path,
                        "line": ln,
                        "kind": "swift6-mainactor-deinit",
                        "message": "Nonisolated `deinit` in @MainActor type referencing `self.` or `Task { @MainActor }` risks Swift 6 isolation errors",
                        "evidence": raw_line.strip(),
                    }
                )


def check_swift6_diff(diff_text: str, repo_root: Path | None = None) -> dict[str, list[dict[str, Any]]]:
    """Run Swift 6 manifest, unsafe C global, escape-hatch ratchet, and advisory Shell checks on a diff."""
    root = (repo_root if repo_root is not None else REPO_ROOT).resolve()
    blocking: list[dict[str, Any]] = []
    advisory: list[dict[str, Any]] = []
    skip_parts = _SWIFT_SKIP_PARTS | {"Vendor"}

    for rel_path in _changed_diff_paths(diff_text):
        parts = Path(rel_path).parts
        if any(part in skip_parts for part in parts):
            continue
        if rel_path.startswith(("apps/", "clients/")):
            full = root / rel_path
            if full.name == "Package.swift" and full.is_file():
                blocking.extend(check_swift6_package_manifest(full, repo_root=root))
            elif full.name == "project.yml" and full.is_file():
                blocking.extend(check_swift6_project_yml(full, repo_root=root))

    added_by_file = parse_added_diff_lines(diff_text)
    for rel_path, added_lines in added_by_file.items():
        parts = Path(rel_path).parts
        if any(part in skip_parts for part in parts):
            continue
        if not rel_path.endswith(".swift") or Path(rel_path).name == "Package.swift":
            continue
        _check_swift_diff_file(rel_path, added_lines, root, blocking, advisory)

    return {"blocking": blocking, "advisory": advisory}


def cmd_discover(args) -> int:
    pkgs = discover_packages()
    if args.json:
        apple_only = sorted(
            p for p in APPLE_ONLY_PACKAGES if (REPO_ROOT / p / "Package.swift").is_file()
        )
        hybrid_apple = sorted(
            p for p in HYBRID_APPLE_PACKAGES if (REPO_ROOT / p / "Package.swift").is_file()
        )
        print(
            json.dumps(
                {
                    "packages": [rel(p) for p in pkgs],
                    "apple_only": apple_only,
                    "hybrid_apple": hybrid_apple,
                },
                indent=2,
            )
        )
    else:
        if not pkgs:
            print("No SwiftPM packages found under apps/.")
        for pkg in pkgs:
            print(rel(pkg))
    return 0


def _print_check_findings(
    import_violations: list[dict],
    sync_test_violations: list[dict],
    manifest_violations: list[dict],
    unsafe_c_violations: list[dict],
    complexity_hotspots: list[dict],
    strict_complexity: bool,
    max_cc: int,
) -> None:
    if import_violations:
        print("  ✗ Apple-only imports in a Linux/portable package:")
        for v in import_violations:
            print(f"      {v['file']}:{v['line']}  import {v['framework']}")
        print(f"    (intentional? add a `// {ALLOW_MARKER}` comment)")
    if sync_test_violations:
        print("  ✗ Synchronous @MainActor test methods (fails on Linux):")
        for v in sync_test_violations:
            print(f"      {v['file']}:{v['line']}  {v['method']} (must be async or nonisolated)")
        print(f"    (intentional? add a `// {ALLOW_SYNC_MAINACTOR_MARKER}` comment)")
    if manifest_violations:
        print("  ✗ Swift 6 manifest violations:")
        for v in manifest_violations:
            print(f"      {v['file']}:{v['line']}  {v['message']}")
        print(f"    (intentional? add a `// {ALLOW_SWIFT5_MODE_MARKER}` comment)")
    if unsafe_c_violations:
        print("  ✗ Non-Sendable Darwin C globals:")
        for v in unsafe_c_violations:
            print(f"      {v['file']}:{v['line']}  {v['message']}")
        print(f"    (intentional? add a `// {ALLOW_UNSAFE_C_GLOBAL_MARKER}` comment)")
    if complexity_hotspots:
        icon = "✗" if strict_complexity else "!"
        mode_note = "strict failure" if strict_complexity else "informational warning"
        print(f"  {icon} Cyclomatic complexity hotspots (> {max_cc}, {mode_note}):")
        for h in complexity_hotspots[:10]:
            print(f"      {h['file']}:{h['line']}  {h['name']} (CC={h['cyclomatic']})")
        print(f"    (quarantine? add a `// {ALLOW_COMPLEXITY_MARKER}` comment)")


def _do_check(
    pkg: Path,
    entry: dict,
    quiet: bool,
    *,
    strict_complexity: bool = False,
    max_cc: int = DEFAULT_MAX_COMPLEXITY,
) -> bool:
    import_violations = lint_package(pkg)
    sync_test_violations = check_sync_mainactor_tests(pkg)
    manifest_path = pkg / "Package.swift"
    manifest_violations = (
        check_swift6_package_manifest(manifest_path) if manifest_path.is_file() else []
    )
    unsafe_c_violations = check_package_unsafe_c_globals(pkg)
    complexity_hotspots = check_package_complexity(pkg, max_cc=max_cc)
    violations = (
        import_violations
        + sync_test_violations
        + manifest_violations
        + unsafe_c_violations
    )
    if strict_complexity:
        violations = violations + complexity_hotspots
    entry["check"] = {
        "ok": not violations,
        "violations": violations,
        "complexity_warnings": complexity_hotspots,
    }
    if not quiet:
        _print_check_findings(
            import_violations,
            sync_test_violations,
            manifest_violations,
            unsafe_c_violations,
            complexity_hotspots,
            strict_complexity,
            max_cc,
        )
        if not violations and not complexity_hotspots:
            print("  ✓ import, manifest, complexity & test guards clean")
        elif not violations:
            print("  ✓ import, manifest & test guards clean")
    return not violations


def _do_run(
    pkg: Path,
    entry: dict,
    mode: str,
    native: bool,
    image: str,
    quiet: bool,
    cache_dir: Path | None = None,
    timeout: float | None = None,
    no_scratch_cache: bool = False,
) -> bool:
    r = run_mode(
        pkg,
        mode,
        native,
        image,
        cache_dir=cache_dir,
        timeout=timeout,
        quiet=quiet,
        no_scratch_cache=no_scratch_cache,
    )
    label = "build+test" if mode == "test" else "build"
    entry[mode] = {"ok": r["ok"], "duration_s": r["duration_s"]}
    if not quiet:
        print(f"  {'✓' if r['ok'] else '✗'} {label} ({r['duration_s']}s)")
        if not r["ok"] and "TIMEOUT after" not in r["output"]:
            print(_indent(r["output"]))
    return r["ok"]


def _resolve_pkg_cache(pkg: Path, pkgs_count: int, cache_dir_arg: Path | None) -> Path | None:
    if cache_dir_arg is None:
        return None
    resolved_cache_arg = cache_dir_arg.resolve()
    if pkgs_count > 1:
        pkg_hash = hashlib.sha1(str(pkg.resolve()).encode("utf-8")).hexdigest()
        return resolved_cache_arg / pkg_hash
    return resolved_cache_arg


def _run_package_steps(
    pkg: Path,
    entry: dict,
    args: Any,
    *,
    do_check: bool,
    do_build: bool,
    do_test: bool,
    native: bool,
    pkg_cache: Path | None,
    step_timeout: float,
) -> bool:
    ok = True
    quiet = args.json
    no_scratch_cache = getattr(args, "no_scratch_cache", False)
    if do_check:
        ok &= _do_check(
            pkg,
            entry,
            quiet,
            strict_complexity=getattr(args, "strict_complexity", False),
            max_cc=getattr(args, "max_cc", DEFAULT_MAX_COMPLEXITY),
        )
    run_kind = "test" if do_test else ("build" if do_build else "")
    if run_kind:
        ok &= _do_run(
            pkg,
            entry,
            run_kind,
            native,
            args.image,
            quiet,
            cache_dir=pkg_cache,
            timeout=step_timeout,
            no_scratch_cache=no_scratch_cache,
        )
    return ok


def _run_gate(args, do_check: bool, do_build: bool, do_test: bool) -> int:
    pkgs, unmatched = resolve_gate_packages(args.packages)
    quiet = args.json
    native = use_native(args)
    image = args.image
    cache_dir_arg: Path | None = getattr(args, "cache_dir", None)
    step_timeout = resolve_step_timeout(getattr(args, "step_timeout", None))
    results: list[dict] = []
    overall_ok = True

    # An unmatchable named target is not a green gate: nothing was checked, built
    # or tested, so the run is blocked until the path is fixed (never a false pass).
    if unmatched:
        for raw in unmatched:
            print(f"error: no SwiftPM package found for '{raw}'", file=sys.stderr)
        return 2
    # Gating everything with no package discovered means nothing ran, either.
    if not pkgs:
        print(
            f"No SwiftPM packages found under {rel(APPS_DIR)} — nothing to check, build or test.",
            file=sys.stderr,
        )
        return 2

    for pkg in pkgs:
        entry: dict = {"path": rel(pkg), "name": pkg.name}
        if not quiet:
            mode_via = "static checks"
            if do_build or do_test:
                mode_via = "native swift" if native else f"docker {image}"
            print(f"\n=== {rel(pkg)} ({mode_via}) ===")
        pkg_cache = _resolve_pkg_cache(pkg, len(pkgs), cache_dir_arg)
        overall_ok &= _run_package_steps(
            pkg,
            entry,
            args,
            do_check=do_check,
            do_build=do_build,
            do_test=do_test,
            native=native,
            pkg_cache=pkg_cache,
            step_timeout=step_timeout,
        )
        results.append(entry)

    repo_manifest_violations: list[dict[str, Any]] = []
    if do_check and not args.packages:
        repo_manifest_violations = check_repo_manifests()
        if repo_manifest_violations:
            overall_ok = False
            if not quiet:
                print("\n=== repo manifests (Swift 6) ===")
                for v in repo_manifest_violations:
                    print(f"  ✗ {v['file']}:{v['line']}  {v['message']}")

    if quiet:
        payload: dict[str, Any] = {
            "image": image,
            "native": native,
            "ok": overall_ok,
            "packages": results,
        }
        if repo_manifest_violations:
            payload["repo_manifests"] = repo_manifest_violations
        print(json.dumps(payload, indent=2))
    else:
        print(f"\n{'PASS' if overall_ok else 'FAIL'} — {len(pkgs)} package(s)")
    return 0 if overall_ok else 1


def _indent(text: str, prefix: str = "    | ") -> str:
    tail = text.strip().splitlines()[-60:]  # last 60 lines is plenty for triage
    return "\n".join(prefix + line for line in tail)


def _print_complexity_summary(summary: dict[str, Any]) -> None:
    max_cc = summary["max_cc_ceiling"]
    violations = summary["violations"]
    status = "PASS" if summary["ok"] else f"HOTSPOTS ({len(violations)} > {max_cc})"
    print(f"=== Swift Cyclomatic Complexity ({status}) ===")
    print(
        f"  Files scanned: {summary['files_scanned']} | "
        f"Functions: {summary['functions_count']} | "
        f"Max CC: {summary['max_cc']} | "
        f"Mean CC: {summary['mean_cc']} | "
        f"P95 CC: {summary['p95_cc']}"
    )
    if summary["suppressed_count"]:
        print(f"  Quarantined ({ALLOW_COMPLEXITY_MARKER}): {summary['suppressed_count']}")
    if violations:
        print(f"  Ranked hotspots exceeding CC <= {max_cc}:")
        for idx, item in enumerate(violations, start=1):
            print(
                f"    {idx:>2}. CC={item['cyclomatic']:<3} "
                f"{item['file']}:{item['line']}  {item['name']}"
            )
    else:
        print(f"  ✓ All active functions satisfy CC <= {max_cc}")


def cmd_complexity(args) -> int:
    summary = summarize_swift_complexity(args.paths, max_cc=args.max_cc)
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        _print_complexity_summary(summary)
    if args.fail_over_ceiling and not summary["ok"]:
        return 1
    return 0


def _scan_repo_unsafe_c_globals(repo_root: Path) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    skip_parts = _SWIFT_SKIP_PARTS | {"Vendor"}
    for subdir in ("apps", "clients"):
        base = repo_root / subdir
        if not base.is_dir():
            continue
        for swift_file in sorted(base.rglob("*.swift")):
            rel_parts = swift_file.relative_to(repo_root).parts
            if any(part in skip_parts for part in rel_parts):
                continue
            violations.extend(check_unsafe_c_globals_file(swift_file, repo_root=repo_root))
    return violations


def cmd_guard(args) -> int:
    root = REPO_ROOT.resolve()
    if args.staged or args.range:
        diff_cmd = ["git", "-C", str(root), "diff", "-U0"]
        diff_cmd.append("--cached" if args.staged else args.range)
        proc = subprocess.run(
            diff_cmd, capture_output=True, text=True, errors="replace", check=False
        )
        if proc.returncode != 0:
            print(f"git diff failed: {proc.stderr.strip()}", file=sys.stderr)
            return 2
        res = check_swift6_diff(proc.stdout, repo_root=root)
        blocking = res["blocking"]
        advisory = res["advisory"]
    else:
        blocking = check_repo_manifests(root) + _scan_repo_unsafe_c_globals(root)
        advisory = []

    ok = not blocking and not (args.strict_advisory and advisory)
    if args.json:
        print(json.dumps({"ok": ok, "blocking": blocking, "advisory": advisory}, indent=2))
    else:
        if blocking:
            print(f"✗ Swift 6 blocking guard failures ({len(blocking)}):")
            for item in blocking:
                print(f"    {item['file']}:{item['line']} [{item['kind']}] {item['message']}")
        if advisory:
            print(f"! Swift 6 advisory findings ({len(advisory)}):")
            for item in advisory:
                print(f"    {item['file']}:{item['line']} [{item['kind']}] {item['message']}")
        if not blocking and not advisory:
            print("✓ Swift 6 guards clean")
    return 0 if ok else 1


def cmd_check(args) -> int:
    return _run_gate(args, do_check=True, do_build=False, do_test=False)


def cmd_build(args) -> int:
    return _run_gate(args, do_check=False, do_build=True, do_test=False)


def cmd_test(args) -> int:
    return _run_gate(args, do_check=False, do_build=False, do_test=True)


def cmd_all(args) -> int:
    return _run_gate(args, do_check=True, do_build=False, do_test=True)


def cmd_boundaries(args) -> int:
    """Run the configurable package boundary checker (``apple swift boundaries``)."""
    from apple_kit import boundaries

    argv: list[str] = []
    if getattr(args, "root", None) is not None:
        argv += ["--root", str(args.root)]
    for name in getattr(args, "require", None) or []:
        argv += ["--require", name]
    for name in getattr(args, "forbid_import", None) or []:
        argv += ["--forbid-import", name]
    for pattern in getattr(args, "forbid_pattern", None) or []:
        argv += ["--forbid-pattern", pattern]
    if getattr(args, "json", False):
        argv.append("--json")
    return boundaries.main(argv)


# --------------------------------------------------------------------------- #
# Receipts: the ``apple swift`` group maps a verb's return code onto a Receipt
# --------------------------------------------------------------------------- #
def _stage_status(rc: int, output: str = "") -> str:
    """Map a verb's return code onto a receipt stage status.

    ``blocked`` is reserved for an environmental problem the gate diagnosed itself
    (rc 2, or the exact "swift/docker unavailable" phrase); a real compile error that
    merely contains the word "unavailable" is a failure.
    """
    if rc == 0:
        return "passed"
    if rc == 2 or BLOCKED_TOOLCHAIN_PHRASE in output:
        return "blocked"
    return "failed"


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _handler_for(verb: str, fn) -> Any:
    """Wrap a ``cmd_*`` function so the CLI gets a Receipt with the verb's output."""

    def handler(ns) -> Receipt:
        receipt = Receipt(command=f"swift {verb}")
        out, err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = fn(ns)
        except CacheUnavailable as exc:
            receipt.context["stdout"] = out.getvalue() + err.getvalue()
            receipt.add(verb, "blocked", str(exc))
            return receipt
        except FileNotFoundError as exc:
            output = out.getvalue() + err.getvalue()
            receipt.context["stdout"] = output
            receipt.add(verb, "blocked", f"{BLOCKED_TOOLCHAIN_PHRASE}: {exc}")
            return receipt
        output = out.getvalue() + err.getvalue()
        receipt.context["stdout"] = output
        status = _stage_status(rc, output)
        receipt.add(verb, status, _last_line(output) or f"rc={rc}")
        return receipt

    return handler


GATE_VERBS = (
    ("check", cmd_check, "lint Apple-only imports and Swift guards (no build)"),
    ("build", cmd_build, "swift build"),
    ("test", cmd_test, "swift build + swift test"),
    ("all", cmd_all, "check + build + test (the CI gate)"),
)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _add_common(p: argparse.ArgumentParser, with_packages: bool = True) -> None:
    if with_packages:
        p.add_argument("packages", nargs="*", help="package dirs/paths (default: all)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument(
        "--image", default=DEFAULT_IMAGE, help=f"Swift docker image (default: {DEFAULT_IMAGE})"
    )
    p.add_argument("--native", action="store_true", help="force native swift (no docker)")
    p.add_argument("--docker", action="store_true", help="force docker (ignore native swift)")
    p.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="persistent build cache directory (overrides default $FAST_TMP/swiftci-cache/<sha1>)",
    )
    p.add_argument(
        "--step-timeout",
        type=float,
        default=None,
        help="per-step wall-clock timeout in seconds (default: 1200 or SWIFT_GATE_STEP_TIMEOUT)",
    )
    p.add_argument(
        "--no-scratch-cache",
        action="store_true",
        help="disable RAM-disk scratch cache (--scratch-path)",
    )
    p.add_argument(
        "--max-cc",
        type=int,
        default=DEFAULT_MAX_COMPLEXITY,
        help=f"cyclomatic complexity ceiling (default: {DEFAULT_MAX_COMPLEXITY})",
    )
    p.add_argument(
        "--strict-complexity",
        action="store_true",
        help="fail check when any Swift function exceeds --max-cc",
    )


def _add_discover(p: argparse.ArgumentParser) -> None:
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_discover, handler=_handler_for("discover", cmd_discover))


def _add_complexity(p: argparse.ArgumentParser) -> None:
    p.add_argument("paths", nargs="*", metavar="PATH", help="Swift files or directories")
    p.add_argument(
        "--max-cc",
        type=int,
        default=DEFAULT_MAX_COMPLEXITY,
        help=f"cyclomatic complexity ceiling (default: {DEFAULT_MAX_COMPLEXITY})",
    )
    p.add_argument("--json", action="store_true", help="machine-readable JSON summary")
    p.add_argument(
        "--fail-over-ceiling",
        action="store_true",
        help="exit non-zero if any unsuppressed function exceeds --max-cc",
    )
    p.set_defaults(func=cmd_complexity, handler=_handler_for("complexity", cmd_complexity))


def _add_guard(p: argparse.ArgumentParser) -> None:
    guard_src = p.add_mutually_exclusive_group()
    guard_src.add_argument("--staged", action="store_true", help="inspect staged git diff")
    guard_src.add_argument("--range", help="inspect git diff range (e.g. origin/main...HEAD)")
    p.add_argument(
        "--strict-advisory",
        action="store_true",
        help="exit non-zero on advisory Swift 6 findings too",
    )
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=cmd_guard, handler=_handler_for("guard", cmd_guard))


def _add_gate_verb(p: argparse.ArgumentParser, name: str, fn) -> None:
    _add_common(p)
    p.set_defaults(func=fn, handler=_handler_for(name, fn))


def _add_boundaries(p: argparse.ArgumentParser) -> None:
    p.add_argument("--root", type=Path, default=None, help="directory holding the packages (default: cwd)")
    p.add_argument("--require", action="append", default=[], metavar="NAME",
                   help="package that must exist and pass (repeatable; default: all discovered)")
    p.add_argument("--forbid-import", action="append", default=[], metavar="NAME",
                   help="module a package source/test file must not import (repeatable)")
    p.add_argument("--forbid-pattern", action="append", default=[], metavar="REGEX",
                   help="case-insensitive text pattern a package file must not contain (repeatable)")
    p.add_argument("--json", action="store_true", help="machine-readable JSON report")
    p.set_defaults(func=cmd_boundaries, handler=_handler_for("boundaries", cmd_boundaries))


# --------------------------------------------------------------------------- #
# CLI: flat standalone parser, receipt-emitting group for ``apple swift``
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Linux build/test/lint gate for SwiftPM packages under apps/."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    _add_discover(sub.add_parser("discover", help="list discovered SwiftPM packages"))
    _add_complexity(
        sub.add_parser(
            "complexity",
            help="scan Swift files/directories/packages for cyclomatic complexity hotspots",
        )
    )
    _add_guard(
        sub.add_parser(
            "guard",
            help="run Swift 6 manifest, unsafe C global, and diff concurrency guards",
        )
    )
    for name, fn, helptext in GATE_VERBS:
        _add_gate_verb(sub.add_parser(name, help=helptext), name, fn)
    _add_boundaries(
        sub.add_parser("boundaries", help="check package boundary hygiene (imports, patterns)")
    )

    return parser


def register(subparsers) -> None:
    """Register the ``swift`` group; every verb handler returns a :class:`Receipt`."""
    group = subparsers.add_parser("swift", help="gate Swift source: imports, complexity, build, test")
    verbs = group.add_subparsers(dest="verb", required=True)

    _add_discover(verbs.add_parser("discover", help="list discovered SwiftPM packages"))
    _add_complexity(
        verbs.add_parser(
            "complexity",
            help="scan Swift files/directories/packages for cyclomatic complexity hotspots",
        )
    )
    _add_guard(
        verbs.add_parser(
            "guard",
            help="run Swift 6 manifest, unsafe C global, and diff concurrency guards",
        )
    )
    for name, fn, helptext in GATE_VERBS:
        _add_gate_verb(verbs.add_parser(name, help=helptext), name, fn)
    _add_boundaries(
        verbs.add_parser("boundaries", help="check package boundary hygiene (imports, patterns)")
    )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
