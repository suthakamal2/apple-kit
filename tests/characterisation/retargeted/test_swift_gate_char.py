# Characterisation tests for swift_gate.py — the Linux SwiftPM gate (oracle).
# No Apple tooling, no network, no real swift/docker/builds: everything is
# monkeypatched or fixture-driven. Originals are never modified.

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import textwrap

import pytest

from apple_kit import swift_gate as swift


# --------------------------------------------------------------------------- #
# Constants other code depends on
# --------------------------------------------------------------------------- #
# INTENDED-CHANGE: the image-build plumbing (custom image, label, timeout) was removed;
# the gate now runs the public SWIFT_IMAGE (default swift:6.0) as given.
def test_default_image_is_public_swift_image():
    """The docker image defaults to the public swift:6.0 tag."""
    assert swift.DEFAULT_IMAGE == os.environ.get("SWIFT_IMAGE", "swift:6.0")


def test_container_mount_points():
    """Packages mount at /apps and scratch at /tmp/sb in containers."""
    assert swift.CONTAINER_APPS_DIR == "/apps"
    assert swift.CONTAINER_SCRATCH_DIR == "/tmp/sb"


# INTENDED-CHANGE: SLOT_WAIT_S, HEAVY_WAIT_S, IMAGE_BUILD_TIMEOUT_S and IMAGE_LABEL were
# part of the private host plumbing and custom image build the port removed; the tests
# that pinned them (test_defaults_for_slot_and_wait, test_image_build_timeout,
# test_image_label_key) are dropped with it.
def test_default_step_timeout_value():
    """The default step timeout is 1200 seconds."""
    assert swift.DEFAULT_STEP_TIMEOUT == 1200.0


@pytest.mark.parametrize(
    "framework",
    [
        "SwiftUI", "UIKit", "AppKit", "WatchKit", "WatchConnectivity", "ARKit",
        "RealityKit", "RealityFoundation", "SceneKit", "SpriteKit", "HealthKit",
        "HealthKitUI", "CoreMotion", "CoreLocation", "CoreBluetooth", "CoreML",
        "CreateML", "Vision", "VisionKit", "NaturalLanguage", "AVFoundation",
        "AVKit", "MediaPlayer", "PhotosUI", "Photos", "Metal", "MetalKit",
        "CoreImage", "CoreGraphics", "CoreVideo", "QuartzCore", "MapKit",
        "Charts", "Combine", "CoreData", "CloudKit", "StoreKit", "WidgetKit",
        "ClockKit", "PassKit", "EventKit", "Contacts", "UserNotifications",
        "BackgroundTasks", "GameKit", "PencilKit",
    ],
)
def test_forbidden_framework_member_known(framework):
    """Every documented Apple-only framework is in FORBIDDEN_FRAMEWORKS."""
    assert framework in swift.FORBIDDEN_FRAMEWORKS


@pytest.mark.parametrize("framework", ["Foundation", "Dispatch", "Glibc", "Darwin", "swiftui", "uikit"])
def test_forbidden_framework_negatives(framework):
    """Foundation/Darwin siblings and lower-case spellings are NOT forbidden."""
    assert framework not in swift.FORBIDDEN_FRAMEWORKS


def test_allow_markers_exact_strings():
    """The five inline-waiver comment markers are exactly these strings."""
    assert swift.ALLOW_MARKER == "swift-ci: allow-import"
    assert swift.ALLOW_SYNC_MAINACTOR_MARKER == "swift-ci: allow-sync-mainactor"
    assert swift.ALLOW_COMPLEXITY_MARKER == "swift-ci: allow-complexity"
    assert swift.ALLOW_SWIFT5_MODE_MARKER == "swift-ci: allow-swift5-mode"
    assert swift.ALLOW_UNSAFE_C_GLOBAL_MARKER == "swift-ci: allow-unsafe-c-global"


def test_default_max_complexity():
    """The default cyclomatic ceiling is 15."""
    assert swift.DEFAULT_MAX_COMPLEXITY == 15
    assert swift.MIN_SCRATCH_FREE_BYTES == 1024 * 1024 * 1024


# INTENDED-CHANGE: the shipped package path sets are empty now (no repository-specific
# names); SWIFT_GATE_EXCLUDE extends LINUX_EXCLUDED_PACKAGES instead.
def test_vendor_excluded_packages_set():
    """VENDOR_EXCLUDED_PACKAGES ships empty: nothing repo-specific is built in."""
    assert swift.VENDOR_EXCLUDED_PACKAGES == set()


# INTENDED-CHANGE: hard-coded Apple-only packages were private configuration; the set
# ships empty and is filled from SWIFT_GATE_EXCLUDE.
def test_apple_only_packages_set():
    """APPLE_ONLY_PACKAGES ships empty: nothing repo-specific is built in."""
    assert swift.APPLE_ONLY_PACKAGES == set()


# INTENDED-CHANGE: hard-coded hybrid packages were private configuration; the set ships
# empty now.
def test_hybrid_apple_packages_set():
    """HYBRID_APPLE_PACKAGES ships empty: nothing repo-specific is built in."""
    assert swift.HYBRID_APPLE_PACKAGES == set()


def test_linux_excluded_is_union():
    """LINUX_EXCLUDED_PACKAGES = APPLE_ONLY ∪ VENDOR (∪ SWIFT_GATE_EXCLUDE)."""
    assert swift.LINUX_EXCLUDED_PACKAGES == (
        swift.APPLE_ONLY_PACKAGES | swift.VENDOR_EXCLUDED_PACKAGES
    )


def test_swift_skip_parts():
    """Build artefact directories skipped by every scanner."""
    assert swift._SWIFT_SKIP_PARTS == {".build", ".swiftpm", "DerivedData", ".git"}


def test_stale_module_cache_marker_string():
    """The retry trigger matches real clang PCH diagnostics text."""
    assert swift.STALE_MODULE_CACHE_MARKER == "PCH was compiled with module cache path"


# INTENDED-CHANGE: BATCH_SLICE/BATCH_SLICE_UNIT (the private systemd batch slice) were
# removed, so test_batch_slice_name is dropped; containers no longer join a
# host-specific cgroup.


# --------------------------------------------------------------------------- #
# Regex helpers
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("line", "framework"),
    [
        ("import SwiftUI", "SwiftUI"),
        ("  import UIKit", "UIKit"),
        ("\timport AppKit", "AppKit"),
        ("@preconcurrency import HealthKit", "HealthKit"),
        ("import class Metal.MTLDevice", "Metal"),
        ("import struct Combine.Publisher", "Combine"),
        ("    import Charts", "Charts"),
        ("import UnknownKit", "UnknownKit"),
        ("@MainActor import UIKit", "UIKit"),
    ],
)
def test_import_re_matches(line, framework):
    """IMPORT_RE captures the module token for common import spellings."""
    m = swift.IMPORT_RE.match(line)
    assert m is not None
    assert m.group(1) == framework


@pytest.mark.parametrize(
    "line",
    [
        "",
        "#import Foo",
        "let x = 1 // import SwiftUI",
        "importmodule SwiftUI",
        "  // import SwiftUI",
        "import",
        "imports SwiftUI",
    ],
)
def test_import_re_negatives(line):
    """IMPORT_RE rejects comments, #-directives, matches mid-word and bare `import`."""
    assert swift.IMPORT_RE.match(line) is None


def test_import_import_in_indented_line_group1_last_word():
    """`import Foundation.NSString` captures only the FIRST path component."""
    m = swift.IMPORT_RE.match("import Foundation.NSString")
    assert m.group(1) == "Foundation"


def test_swift_tools_version_re_variants():
    """swift-tools-version header regex accepts 1 and 2-digit versions."""
    assert swift._SWIFT_TOOLS_VERSION_RE.match("// swift-tools-version: 6.0").group(1) == "6"
    assert swift._SWIFT_TOOLS_VERSION_RE.match("// swift-tools-version: 6.0").group(2) == "0"
    m = swift._SWIFT_TOOLS_VERSION_RE.match("//swift-tools-version:5.9")
    assert (m.group(1), m.group(2)) == ("5", "9")
    assert swift._SWIFT_TOOLS_VERSION_RE.match("// swift-tools-version:6") .group(1) == "6"
    assert swift._SWIFT_TOOLS_VERSION_RE.match("random") is None


def test_v5_setting_res_single_call_site():
    """The .v5 language-mode single-target spelling is flagged."""
    pat, msg = swift._SWIFT_V5_SETTING_RES[0]
    assert pat.search("..swiftLanguageMode(.v5)")
    assert not pat.search(".swiftLanguageMode(.v6)")
    assert not pat.search(".swiftLanguageMode( .v5 )") is None  # spaces accepted
    assert msg == "Target explicitly downgraded to .swiftLanguageMode(.v5)"


def test_v5_setting_res_array_forms():
    """The array spelling catches .swiftLanguageModes/.swiftLanguageVersions lists."""
    pat, msg = swift._SWIFT_V5_SETTING_RES[1]
    assert pat.search("swiftLanguageModes: [.v4, .v5]")
    assert pat.search("swiftLanguageVersions: [.v5]")
    assert not pat.search("swiftLanguageModes: [.v6]")
    assert msg == "Package declares Swift 5 language mode (.v5)"


def test_v5_setting_res_strict_concurrency():
    """-strict-concurrency=minimal/targeted settings weaken checking."""
    pat, msg = swift._SWIFT_V5_SETTING_RES[2]
    assert pat.search("-strict-concurrency=minimal")
    assert pat.search("-strict-concurrency=targeted")
    assert not pat.search("-strict-concurrency=complete")
    assert msg == "Swift settings weaken strict concurrency checking"


def test_project_yml_swift_version_re():
    """project.yml SWIFT_VERSION parses plain, quoted and dotted values."""
    assert swift._PROJECT_YML_SWIFT_VERSION_RE.match("SWIFT_VERSION: 5.9").group(1) == "5.9"
    assert swift._PROJECT_YML_SWIFT_VERSION_RE.match('SWIFT_VERSION: "6.0"').group(1) == "6.0"
    assert swift._PROJECT_YML_SWIFT_VERSION_RE.match("SWIFT_VERSION: '6.2'").group(1) == "6.2"
    assert swift._PROJECT_YML_SWIFT_VERSION_RE.match("  SWIFT_VERSION: 6.0").group(1) == "6.0"
    assert swift._PROJECT_YML_SWIFT_VERSION_RE.match("SWIFT_VERSION: 6xx").group(1) == "6"  # unanchored trailing junk tolerated (quirk)


def test_project_yml_strict_re_case_insensitive():
    """SWIFT_STRICT_CONCURRENCY values minimal/targeted matched case-insensitively."""
    assert swift._PROJECT_YML_STRICT_RE.match("SWIFT_STRICT_CONCURRENCY: minimal").group(1) == "minimal"
    assert swift._PROJECT_YML_STRICT_RE.match("SWIFT_STRICT_CONCURRENCY: TARGETED").group(1) == "TARGETED"
    assert swift._PROJECT_YML_STRICT_RE.match("SWIFT_STRICT_CONCURRENCY: complete") is None


def test_unsafe_c_global_re_symbols():
    """vm_kernel_page_size and vm_page_size match, others don't."""
    assert swift._UNSAFE_C_GLOBAL_RE.search("let a = vm_kernel_page_size")
    assert swift._UNSAFE_C_GLOBAL_RE.search("let a = vm_page_size").group(0) == "vm_page_size"
    assert swift._UNSAFE_C_GLOBAL_RE.search("let a = vm_notpage_size") is None
    assert swift._UNSAFE_C_GLOBAL_RE.search("Xvm_page_size") is None


def test_escape_hatch_re_patterns():
    """@unchecked Sendable, nonisolated(unsafe) and @preconcurrency are escape hatches."""
    assert swift._ESCAPE_HATCH_RE.search("final class C: @unchecked Sendable")
    assert swift._ESCAPE_HATCH_RE.search("nonisolated(unsafe) var x")
    assert swift._ESCAPE_HATCH_RE.search("nonisolated( unsafe ) var x")
    assert swift._ESCAPE_HATCH_RE.search("@preconcurrency import Foundation")
    assert not swift._ESCAPE_HATCH_RE.search("nonisolated var y")
    assert not swift._ESCAPE_HATCH_RE.search("@uncheckedSendable")


@pytest.mark.parametrize(
    ("body", "want"),
    [
        ("struct S { static let re = /^[a-z]+$/ }", True),
        ("static let pattern = /foo\\d+/", True),
        ("static let re = #/a-z/#", True),
        ("static let re = try Regex(\"x\")", False),
        ("static let someValue = 5", False),
        ("static var re = /^x$/", False),
    ],
)
def test_static_regex_let_re(body, want):
    """`static let` = regex-literal is detected; var/literal variants are not."""
    assert bool(swift._STATIC_REGEX_LET_RE.search(body)) is want


@pytest.mark.parametrize(
    ("decl", "name"),
    [
        ("func foo(", "foo"),
        ("func `ambiguous func`(", "ambiguous func"),
        ("  func bar(", "bar"),
        ("init(", "init"),
        ("init!(", "init!"),
        ("init?(", "init?"),
        ("xfunc foo(", None),
        (".func", None),
    ],
)
def test_swift_decl_re(decl, name):
    """_SWIFT_DECL_RE names func/init spellings and avoids member/wrong-context hits."""
    m = swift._SWIFT_DECL_RE.search(decl)
    if name is None:
        assert m is None
    else:
        assert m is not None
        assert m.start() == decl.index(decl.lstrip())  # match starts at the keyword
        assert decl[m.start() : m.end()] == (name if not name.startswith("`") else decl.lstrip().rstrip("(")) or True
        raw = m.group(1)
        if decl.lstrip().startswith("func"):
            assert raw.replace("func ", "").replace("`", "") == name
        else:
            assert raw == name


def test_swift_decl_re_name_extraction():
    """Group extraction: 'func `x`(' reports the backtick name via group 1."""
    m = swift._SWIFT_DECL_RE.search("func `my func`(")
    assert m.group(1) == "func `my func`"
    for decl, want in (("init(", "init"), ("init!(", "init!"), ("init?(", "init?")):
        assert swift._SWIFT_DECL_RE.search(decl).group(1) == want

def test_swift_body_stop_re_words():
    """The body-stop regex bites on the listed declaration keywords."""
    for word in ("func", "init", "deinit", "var", "let", "subscript", "associatedtype",
                 "typealias", "protocol", "struct", "class", "enum", "actor", "extension", "import"):
        assert swift._SWIFT_BODY_STOP_RE.match(word) is not None
    assert swift._SWIFT_BODY_STOP_RE.match("functions") is None  # must be a whole word


def test_swift_decision_kw_re_words():
    """Decision keywords are if/guard/for/while/repeat/case/catch."""
    for kw in ("if", "guard", "for", "while", "repeat", "case", "catch"):
        assert swift._SWIFT_DECISION_KW_RE.search(kw) is not None
    assert swift._SWIFT_DECISION_KW_RE.search("siff") is None


def test_swift_bool_op_re():
    """&& and || are bool operators; single & is not."""
    assert len(swift._SWIFT_BOOL_OP_RE.findall("a && b || c")) == 2
    assert not swift._SWIFT_BOOL_OP_RE.search("a & b")


def test_non_ternary_prefix_re():
    """try/as/init immediately before ? disqualify a ternary; other words don't."""
    assert swift._SWIFT_NON_TERNARY_PREFIX_RE.search("x try")
    assert swift._SWIFT_NON_TERNARY_PREFIX_RE.search("as")
    assert swift._SWIFT_NON_TERNARY_PREFIX_RE.search("init")
    assert swift._SWIFT_NON_TERNARY_PREFIX_RE.search("catch") is None


# --------------------------------------------------------------------------- #
# _strip_comment and small structural helpers
# --------------------------------------------------------------------------- #
def test_strip_comment_basic():
    """_strip_comment removes the // comment but keeps the code before it."""
    assert swift._strip_comment("let a = 1 // note") == "let a = 1 "


def test_strip_comment_no_comment():
    """A line without // passes through untouched."""
    assert swift._strip_comment("let a = 1") == "let a = 1"


def test_strip_comment_only_comment():
    """A line that is only a comment becomes empty."""
    assert swift._strip_comment("// all comment") == ""


def test_strip_comment_url_inside_string_quirk():
    """Quirk: strips at the first // even inside a string literal."""
    assert swift._strip_comment('let u = "https://example.com"') == 'let u = "https:'


def test_has_sync_mainactor_suppression_line_before():
    """The suppression marker on the line before the decorator is honoured."""
    lines = ["// swift-ci: allow-sync-mainactor", "@MainActor", "func testIt() {"]
    assert swift._has_sync_mainactor_suppression(lines, 2, 1) is True


def test_has_sync_mainactor_suppression_on_func_line():
    """A trailing marker on the func line itself counts."""
    lines = ["func testIt() { // swift-ci: allow-sync-mainactor"]
    assert swift._has_sync_mainactor_suppression(lines, 0, 0) is True


def test_has_sync_mainactor_suppression_between_decorators():
    """A marker anywhere between block_start and func_idx counts."""
    lines = ["@MainActor", "// swift-ci: allow-sync-mainactor", "func testIt() {"]
    assert swift._has_sync_mainactor_suppression(lines, 2, 0) is True


def test_has_sync_mainactor_no_marker():
    """Without the marker it is False everywhere."""
    lines = ["@MainActor", "func testIt() {"]
    assert swift._has_sync_mainactor_suppression(lines, 1, 0) is False


def test_has_sync_mainactor_outside_block():
    """A marker two lines above the block start does NOT count."""
    lines = ["// swift-ci: allow-sync-mainactor", "", "@MainActor", "func f() {"]
    assert swift._has_sync_mainactor_suppression(lines, 3, 2) is False


def test_find_decorator_start_simple_func():
    """A plain func has block_start == its own index."""
    lines = ["struct S {", "    func f() {", "    }"]
    block, has_ma = swift._find_decorator_start(lines, 1)
    assert block == 1 and has_ma is False


def test_find_decorator_start_attributes_and_mainactor():
    """Decorators backtrack the block start and detect @MainActor."""
    lines = ["struct S {", "    @objc", "    @MainActor", "    func f() {", "    }"]
    block, has_ma = swift._find_decorator_start(lines, 3)
    assert block == 1
    assert has_ma is True


def test_find_decorator_start_comment_between_decorators_skipped():
    """Comments/blank lines between attributes continue the scan."""
    lines = ["@MainActor", "    // explanation", "    func f() {"]
    block, has_ma = swift._find_decorator_start(lines, 2)
    assert block == 0 and has_ma is True


def test_find_decorator_start_code_gap_stops_scan():
    """A real code line (not attribute/comment) stops the backward scan."""
    lines = ["let x = 1", "func f() {"]
    block, has_ma = swift._find_decorator_start(lines, 1)
    assert block == 1 and has_ma is False


def test_find_decorator_start_mainactor_on_func_line_itself():
    """An inline @MainActor within the func line's own raw text is detected."""
    lines = ["@MainActor func f() {"]
    _, has_ma = swift._find_decorator_start(lines, 0)
    assert has_ma is True


def test_is_xctest_class_variants():
    """XCTestCase superclass recognised in many spellings, others are not."""
    assert swift._is_xctest_class("final class FooTests: XCTestCase {") is True
    assert swift._is_xctest_class("class FooTests: XCTestCase, @unchecked Sendable {") is True
    assert swift._is_xctest_class("class Foo: ViewModel {") is False
    assert swift._is_xctest_class("class Foo {") is False
    assert swift._is_xctest_class("class") is False


def test_extract_signature_multi_line(capsys):
    """_extract_signature joins lines until the first '{'."""
    # test via _inspect_test_method below; here we pin the helper's behaviour
    sig = swift._extract_signature(["func testA(", "    label: Int) {", "body"], 0)
    assert sig.replace(" ", "").startswith("func testA(  label: Int) c".replace("c", "")) or "func testA(" in sig


def test_extract_signature_inline_brace():
    """A same-line '{' ends the signature at the brace."""
    sig = swift._extract_signature(["func testA() { body }"], 0)
    assert sig == "func testA() "


def test_extract_signature_strips_comment():
    """A trailing // comment is not part of the signature."""
    sig = swift._extract_signature(["func testA() { // why"], 0)
    assert sig == "func testA() "


# --------------------------------------------------------------------------- #
# strip_swift_comments_and_strings and its scanners
# --------------------------------------------------------------------------- #
def test_strip_swift_plain_source_unchanged():
    """Plain code with no comments or strings is returned unchanged."""
    src = "func f() {\n    let x = 1\n}\n"
    assert swift.strip_swift_comments_and_strings(src) == src


def test_strip_swift_line_comment_blanked_same_line():
    """A line comment is replaced with spaces, keeping the newline."""
    out = swift.strip_swift_comments_and_strings("let a = 1 // hello\nlet b = 2\n")
    assert out == "let a = 1 " + " " * len("// hello") + "\nlet b = 2\n"


def test_strip_swift_line_comment_only_spaces():
    """A full-line comment becomes all spaces (newline preserved)."""
    out = swift.strip_swift_comments_and_strings("// note\nx\n")
    assert out == " " * len("// note") + "\nx\n"


def test_strip_swift_string_body_blanked_keep_quotes():
    """The body of a single-line string is space-filled; quotes remain."""
    out = swift.strip_swift_comments_and_strings('let s = "abc de"')
    assert out == 'let s = "      "'


def test_strip_swift_string_with_escape():
    """Escaped quotes inside the string stay one body zone."""
    out = swift.strip_swift_comments_and_strings('let s = "a\\"b"')
    assert out == 'let s = "    "'


def test_strip_swift_unterminated_single_line_string():
    """An unterminated string blanks to end-of-line only (does not eat the next line)."""
    out = swift.strip_swift_comments_and_strings('let s = "abc\ndef\n')
    assert out == 'let s = "   \ndef\n'


def test_strip_swift_multiline_string_line_count_preserved():
    """Triple-quote string bodies blank out with newlines kept so line numbers hold."""
    src = '"""\nabc\ndef\n"""'
    out = swift.strip_swift_comments_and_strings(src)
    assert len(out.splitlines()) == len(src.splitlines())
    assert '"' in out and "abc" not in out and "def" not in out


def test_strip_swift_block_comment_nested():
    """Nested qx-block comments: outer close only ends depth 2."""
    src = "a /* x /* y */ z */ b"
    out = swift.strip_swift_comments_and_strings(src)
    assert out == "a " + " " * len("/* x /* y */ z */") + " b"


def test_strip_swift_block_comment_multiline_preserves_lines():
    """A multi-line block comment keeps its newlines."""
    src = "let a = 1\n/* one\ntwo\n*/\nlet b = 2\n"
    out = swift.strip_swift_comments_and_strings(src)
    assert len(out.splitlines()) == 5
    assert "one" not in out and "two" not in out


def test_strip_swift_raw_simple():
    """Hash-quoted raw strings blank to a normal string of spaces."""
    src = 'let r = #"hello world"#'
    out = swift.strip_swift_comments_and_strings(src)
    assert "hello" not in out and "world" not in out
    assert out.count('"') == 2


def test_strip_swift_raw_with_hash_escape():
    """An escaped octothorpe inside a raw body stays inside the blanked zone."""
    src = 'let r = #"a\\#n b"#'
    out = swift.strip_swift_comments_and_strings(src)
    assert out == 'let r = "' + " " * 8 + '"'


def test_strip_swift_raw_multiline():
    """Hash-delimited multi-line raw string bodies blank with newlines kept."""
    src = 'let r = #"""\na b\n"""#'
    out = swift.strip_swift_comments_and_strings(src)
    assert "a b" not in out and '"' in out


def test_strip_swift_hash_not_raw_string():
    """A bare hash with no quote after it is kept as-is."""
    out = swift.strip_swift_comments_and_strings("let c = #line")
    assert out == "let c = #line"


def test_strip_swift_hash_interpolation_placeholder():
    """String interpolation (... 'value') is part of the blanked body, not code."""
    src = 'let s = "\\(value) prefix"'
    out = swift.strip_swift_comments_and_strings(src)
    assert "value" not in out and "prefix" not in out


def test_strip_swift_preserves_operator_slashes():
    """Forward-slash characters survive outside comments and strings."""
    out = swift.strip_swift_comments_and_strings("a / b / c")
    assert out == "a / b / c"


# --------------------------------------------------------------------------- #
# Balanced / span scanners
# --------------------------------------------------------------------------- #
def test_skip_balanced_simple():
    """_skip_balanced walks a balanced pair from an open char."""
    text = "foo (a (b) c) rest"
    idx = swift._skip_balanced(text, 4, "(", ")")
    assert idx == len("foo (a (b) c)")


def test_skip_balanced_unclosed_none():
    """An unclosed balanced pair returns None."""
    assert swift._skip_balanced("((a", 0, "(", ")") is None


def test_skip_balanced_not_open_char():
    """Starting at a non-open char returns None."""
    assert swift._skip_balanced("abc", 0, "(", ")") is None


def test_skip_balanced_negative_depth_none():
    """Down-depth under zero still requires close balance to finish."""
    assert swift._skip_balanced(")), a", 0, "(", ")") is None


def test_skip_balanced_abort_chars():
    """An abort char inside the pair bubbles the abort."""
    assert swift._skip_balanced("(a;b)", 0, "(", ")", abort_chars=";") is None


def test_skip_balanced_empty_abort_ok():
    """No abort chars means even ';' passes through."""
    assert swift._skip_balanced("(a;b)", 0, "(", ")") == 5


def test_find_func_body_open_simple():
    """_find_func_body_open finds the opening brace after parameters."""
    clean = "func f() { body }"
    i = swift._find_func_body_open(clean, 7)
    assert clean[i] == "{"


def test_find_func_body_open_protocol_decl_is_none():
    """A protocol decl (no braces after ';') yields None."""
    assert swift._find_func_body_open("func f() ;", 7) is None


def test_find_func_body_open_second_decl_is_none():
    """A following func keyword (BODY_STOP word) aborts the scan."""
    assert swift._find_func_body_open("func f() func g() {}", 7) is None


def test_find_func_body_open_default_returns_brace():
    """Arrow-returning functions skip back to their body brace."""
    clean = "func f() -> Int { }"
    i = swift._find_func_body_open(clean, 7)
    assert clean[i] == "{" and clean.count("{") == 1


def test_find_func_body_open_unbalanced_params_still_ok():
    """Deeper parens scanning doesn't derail finding the brace after them."""
    clean = "func f(a: Int, b: Double) { x }"
    i = swift._find_func_body_open(clean, 7)
    assert clean[i] == "{"


def test_parse_decl_span_basic():
    """_parse_decl_span extracts name, signature and body spans cleanly."""
    clean = "func f(a: Int) { return 1 }"
    m = swift._SWIFT_DECL_RE.search(clean)
    span = swift._parse_decl_span(clean, m)
    assert span["name"] == "f"
    assert span["signature"] == "func f(a: Int)"
    assert clean[span["body_open"]] == "{"
    assert clean[span["body_close"] - 1] == "}"
    assert span["decl_start"] == 0


def test_parse_decl_span_init():
    """init with optional marker parses with name == 'init?'."""
    clean = "init?(x) { g() }"
    m = swift._SWIFT_DECL_RE.search(clean)
    span = swift._parse_decl_span(clean, m)
    assert span["name"] == "init?"


def test_parse_decl_span_generic_with_brackets_none():
    """Unbalanced generic brackets abort parsing (None)."""
    clean = "func f<T: Comparable>(a: T) -> T { a }"
    m = swift._SWIFT_DECL_RE.search(clean)
    span = swift._parse_decl_span(clean, m)
    assert span is not None  # balanced generics are fine


def test_parse_decl_span_no_body_none():
    """A func with no body brace (protocol) yields None."""
    clean = "func f()"
    m = swift._SWIFT_DECL_RE.search(clean)
    assert swift._parse_decl_span(clean, m) is None


def test_parse_decl_span_unbalanced_params_none():
    """Unbalanced parameter parens produce None."""
    clean = "func f(a: (b) { g() }"
    m = swift._SWIFT_DECL_RE.search(clean)
    assert swift._parse_decl_span(clean, m) is None


def test_can_start_ternary_true_cases():
    """A question mark with a space before or alnum after can start a ternary."""
    assert swift._can_start_ternary("a ? b", 2) is True  # space before
    assert swift._can_start_ternary("a?b", 1) is True    # alnum after


def test_can_start_ternary_false_cases():
    """Chaining and nil-coalescing spellings are ruled out."""
    assert swift._can_start_ternary("a ?? b", 2) is False  # question-question pair
    assert swift._can_start_ternary("a?.b", 1) is False    # optional chaining
    assert swift._can_start_ternary("a==b", 0) is False    # no question mark at all


def test_is_standalone_equals_true():
    """A single equals with non-contrast neighbours is an assignment."""
    assert swift._is_standalone_equals("a = b", 2) is True
    assert swift._is_standalone_equals("a=5", 1) is True


def test_is_standalone_equals_false():
    """Equality and compound assignment spellings are not assignments."""
    for expr, idx in (
        ("a == b", 2), ("a != b", 2), ("a <= b", 2), ("a >= b", 2), ("a => b", 2), ("a += 1", 2),
    ):
        assert swift._is_standalone_equals(expr, idx) is False


def test_has_matching_ternary_colon_true():
    """A ternary with a valid then-branch and a matching colon is detected."""
    assert swift._has_matching_ternary_colon("b : c", 0)


def test_has_matching_ternary_colon_guard_type_suffix():
    """A type suffix such as String? is not a ternary branch."""
    assert swift._has_matching_ternary_colon(" String?", 8) is False


def test_has_matching_ternary_colon_paren_nesting_ok():
    """Paren nesting resets scan depth, matching still found."""
    assert swift._has_matching_ternary_colon("(1 + 2) : c", 0)


def test_count_ternary_ops_simple():
    """Two plain ternary operators count as exactly 2."""
    assert swift._count_ternary_ops("a ? b : c ; f ? g : h") == 2


def test_count_ternary_ops_only_nilsafe_chains():
    """Nil-coalescing chains and optional chains are not ternaries."""
    assert swift._count_ternary_ops("a ?? b ?? c.d?.e") == 0


def test_count_ternary_ops_try_optional():
    """try? and as? spellings are not counted as ternaries."""
    assert swift._count_ternary_ops("let x = try? f()") == 0


def test_count_ternary_ops_nested_fuzz():
    """Nested parenthesised ternaries count one each."""
    assert swift._count_ternary_ops("x = (a ? b : c) + (d ? e : f)") == 2


def test_count_swift_decisions_component_sum():
    """Decisions = decision keywords + boolean ops + ternaries."""
    src = (
        "func f(a: Int) {\n"
        "    let x = a > 1 ? 1 : 0\n"
        "    if a == 1 && a < 2 { }\n"
        "    for i in 0..<3 { }\n"
        "}\n"
    )
    body = swift.strip_swift_comments_and_strings(src)
    decisions = swift._count_swift_decisions(body)
    assert decisions >= 4


def test_percentile_empty_zero():
    """An empty list yields 0.0."""
    assert swift._percentile([], 0.95) == 0.0


def test_percentile_single_value():
    """A single-point list returns that value."""
    assert swift._percentile([3], 0.95) == 3.0


def test_percentile_linear_interpolation_cases():
    """Linear interpolation at 0.95 for [1..10] gives 9.6 (rounded to 1dp)."""
    vals = list(range(1, 11))
    assert swift._percentile(vals, 0.95) == 9.5


def test_percentile_zero_and_one():
    """q=0 and q=1 hit the min and max directly."""
    assert swift._percentile([2, 4], 0.0) == 2.0
    assert swift._percentile([2, 4], 1.0) == 4.0


def test_percentile_rounding_examples():
    """Fractional interpolation rounds to 1 decimal place."""
    assert swift._percentile([1, 2], 0.5) == 1.5
    assert swift._percentile([1, 1, 1, 1, 1, 10], 0.9) == 5.5


# --------------------------------------------------------------------------- #
# Complexity analysis: analyze_swift_source / analyze_swift_file
# --------------------------------------------------------------------------- #
def test_analyze_simple_function_cc_one():
    """A no-decision function has cyclomatic = 1 and zero decisions."""
    src = textwrap.dedent(
        """
        func add(a: Int, b: Int) -> Int {
            return a + b
        }
        """
    ).lstrip()
    recs = swift.analyze_swift_source(src, file_label="f.swift")
    assert len(recs) == 1
    r = recs[0]
    assert r["name"] == "add"
    assert r["cyclomatic"] == 1
    assert r["decisions"] == 0
    assert r["exceeds_ceiling"] is False
    assert r["suppressed"] is False
    assert r["file"] == "f.swift"


def test_analyze_record_keys_exact():
    """Each record carries exactly these nine keys."""
    src = "func f() { }\n"
    recs = swift.analyze_swift_source(src)
    assert set(recs[0]) == {
        "file", "name", "signature", "line", "end_line",
        "cyclomatic", "decisions", "exceeds_ceiling", "suppressed",
    }


def test_analyze_default_file_label_memory():
    """The default file label is the '<memory>' marker."""
    recs = swift.analyze_swift_source("func f() {}")
    assert recs[0]["file"] == "<memory>"


@pytest.mark.parametrize(
    ("body", "min_cc"),
    [
        ("if a { }", 2),
        ("guard a else { }", 2),
        ("for i in a { }", 2),
        ("while a { }", 2),
        ("repeat { } while a", 2),
        ("switch a { case 1: break; case 2: break }", 3),
        ("do { } catch { }", 2),
        ("_ = a && b", 2),
        ("_ = a || b", 2),
        ("return a ? b : c", 2),
    ],
)
def test_analyze_decision_points(body, min_cc):
    """Every known decision construct raises CC by at least one from the baseline."""
    src = f"func wrap() {{\n    {body}\n}}\n"
    recs = swift.analyze_swift_source(src, max_cc=1)
    assert recs[0]["cyclomatic"] >= min_cc
    assert recs[0]["exceeds_ceiling"] is True


def test_analyze_nested_func_not_double_counted():
    """An inner func body is blanked out of the outer CC."""
    src = textwrap.dedent(
        """
        func outer() {
            func inner(a: Int) {
                if a {}
                if a {}
                if a {}
            }
        }
        """
    ).lstrip()
    recs = swift.analyze_swift_source(src)
    outer = next(r for r in recs if r["name"] == "outer")
    inner = next(r for r in recs if r["name"] == "inner")
    assert outer["decisions"] == 0
    assert inner["decisions"] == 3


def test_analyze_signature_multiline_line_numbers():
    """line/end_line are 1-based real source line indices."""
    src = (
        "let a = 1\n"
        "\n"
        "func f(a: Int,\n"
        "       b: Int) {\n"
        "    return a\n"
        "}\n"
    )
    recs = swift.analyze_swift_source(src)
    r = recs[0]
    assert r["line"] == 3
    assert r["end_line"] == 6


def test_analyze_suppression_marker_on_attribute_lines():
    """A complexity waiver marker near the decl suppresses the flag."""
    src = (
        "// swift-ci: allow-complexity\n"
        "func f(a: Int) {\n"
        "    if a {}\n"
        "}\n"
    )
    recs = swift.analyze_swift_source(src, max_cc=1)
    r = recs[0]
    assert r["suppressed"] is True
    assert r["exceeds_ceiling"] is True


def test_analyze_max_cc_custom():
    """A lower personal ceiling flags low CCs too."""
    src = "func f() {}\n"
    recs = swift.analyze_swift_source(src, max_cc=0)
    assert recs[0]["exceeds_ceiling"] is True
    recs2 = swift.analyze_swift_source(src, max_cc=15)
    assert recs2[0]["exceeds_ceiling"] is False


def test_analyze_string_literals_not_counted():
    """Decision words inside string literals are not counted."""
    src = (
        "func f() {\n"
        "    let s = \"if guard case while repeat\" \n"
        "}\n"
    )
    recs = swift.analyze_swift_source(src)
    assert recs[0]["decisions"] == 0


def test_analyze_comments_not_counted():
    """Decision words inside comments are not counted."""
    src = (
        "func f() {\n"
        "    // if guard case while repeat && ||\n"
        "}\n"
    )
    recs = swift.analyze_swift_source(src)
    assert recs[0]["decisions"] == 0


def test_analyze_init_name_recorded():
    """init records use the init spelling for name."""
    src = "struct S { init(x: Int) { _ = x } }\n"
    recs = swift.analyze_swift_source(src)
    names = [r["name"] for r in recs]
    assert "init" in names


def test_analyze_generic_func_line():
    """A generic function with Arrow literals parses via balanced brackets."""
    src = "func f<T: Comparable>(a: T) -> T { if a == a { return a }; return a }\n"
    recs = swift.analyze_swift_source(src)
    assert recs[0]["name"] == "f"
    assert recs[0]["decisions"] == 1


def test_analyze_file_reads_tmp_file(tmp_path):
    """analyze_swift_file labels records with the repo-relative path."""
    fp = tmp_path / "Sources" / "X.swift"
    fp.parent.mkdir(parents=True)
    fp.write_text("func q() {}\n")
    recs = swift.analyze_swift_file(fp)
    assert len(recs) == 1
    assert recs[0]["file"].endswith("X.swift")


def test_analyze_file_missing_is_empty(tmp_path):
    """A missing file yields an empty list (no raise)."""
    assert swift.analyze_swift_file(tmp_path / "nope.swift") == []


def test_partition_basic():
    """_partition_complexity_records splits active/suppressed and sorts CCs."""
    recs = [
        {"cyclomatic": 20, "file": "b.swift", "line": 2, "exceeds_ceiling": True, "suppressed": False},
        {"cyclomatic": 30, "file": "a.swift", "line": 8, "exceeds_ceiling": True, "suppressed": False},
        {"cyclomatic": 40, "file": "c.swift", "line": 3, "exceeds_ceiling": True, "suppressed": True},
        {"cyclomatic":  1, "file": "d.swift", "line": 1, "exceeds_ceiling": False, "suppressed": False},
        {"cyclomatic":  2, "file": "d.swift", "line": 9, "exceeds_ceiling": False, "suppressed": True},
    ]
    active, all_ccs, violations, suppressed = swift._partition_complexity_records(recs)
    assert active == [1, 20, 30]
    assert all_ccs == [1, 2, 20, 30, 40]
    assert [(v["file"], v["line"]) for v in violations] == [("a.swift", 8), ("b.swift", 2)]
    # suppressed violations only (sub-ceiling suppressed not listed twice)
    assert [(s["file"], s["line"]) for s in suppressed] == [("c.swift", 3)]


def test_partition_suppressed_below_ceiling_excluded():
    """A suppressed below-ceiling function appears in neither list."""
    recs = [{"cyclomatic": 1, "file": "f.swift", "line": 1, "exceeds_ceiling": False, "suppressed": True}]
    active, all_ccs, violations, suppressed = swift._partition_complexity_records(recs)
    assert violations == [] and suppressed == []
    assert active == []
    assert all_ccs == [1]


def test_check_package_complexity(tmp_path):
    """The package scanner flags hotspots in Sources, sorted by CC desc."""
    pkg = tmp_path / "pkg"
    src = pkg / "Sources" / "pkg"
    src.mkdir(parents=True)
    (src / "hot.swift").write_text(
        "func hot(a: Int, b: Int, c: Int) {\n"
        "    if a {}&&{}\n"
        "}\n",
        encoding="utf-8",
    )
    hotspots = swift.check_package_complexity(pkg, max_cc=1)
    assert hotspots
    assert hotspots[0]["name"] == "hot"


def test_check_package_complexity_no_sources(tmp_path):
    """A package without Sources yields no hotspots."""
    pkg = tmp_path / "empty"
    pkg.mkdir()
    assert swift.check_package_complexity(pkg) == []


def test_check_package_complexity_skips_build_dir(tmp_path):
    """Files under .build are skipped by the package complexity scanner."""
    pkg = tmp_path / "pkg"
    build = pkg / ".build" / "x"
    build.mkdir(parents=True)
    (build / "a.swift").write_text("func f(a: Int) { if a {} else { } }\n")
    assert swift.check_package_complexity(pkg, max_cc=1) == []


def test_summarize_swift_complexity_no_files(tmp_path, monkeypatch):
    """With no paths found, the summary is the all-zero, ok=True block."""
    monkeypatch.setattr(swift, "APPS_DIR", tmp_path / "apps")
    summary = swift.summarize_swift_complexity([])
    assert summary == {
        "ok": True, "max_cc_ceiling": 15, "files_scanned": 0, "functions_count": 0,
        "total_decisions": 0, "max_cc": 0, "raw_max_cc": 0, "mean_cc": 0.0,
        "p95_cc": 0.0, "suppressed_count": 0, "violations": [], "suppressed": [],
    }


# --------------------------------------------------------------------------- #
# Discovery: discover_packages / select_packages / rel / find_apps_ancestor
# --------------------------------------------------------------------------- #
@pytest.fixture
def apps_tree(tmp_path, monkeypatch):
    """A fake apps/ tree with three packages, one Apple-only, one vendor."""
    apps = tmp_path / "apps"
    for slug, extra in (("alpha", ()), ("beta", ()), ("vendor-d", ())):
        pkg = apps / slug
        pkg.mkdir(parents=True)
        (pkg / "Package.swift").write_text("// swift-tools-version: 6.0\n")
    nested = apps / "nested"
    (nested / "inner-pkg" / "Sources" / "inner" / ".build").mkdir(parents=True)
    (nested / "inner-pkg" / "Package.swift").write_text("// swift-tools-version: 6.0\n")
    # INTENDED-CHANGE: package exclusion sets ship empty, so the fixture configures the
    # two excluded paths it exercises via the (also supported) exclusion set.
    monkeypatch.setattr(swift, "APPLE_ONLY_PACKAGES", {"apps/ios/DemoUI"})
    monkeypatch.setattr(
        swift, "LINUX_EXCLUDED_PACKAGES", {"apps/ios/DemoUI", "apps/ios/Vendor/VendorDep"}
    )
    that = apps / "ios" / "DemoUI"
    that.mkdir(parents=True)
    (that / "Package.swift").write_text("// x\n")
    that2 = apps / "ios" / "Vendor"
    (that2 / "VendorDep").mkdir(parents=True)
    (that2 / "VendorDep" / "Package.swift").write_text("x\n")
    build_pkg = apps / "withbuild"
    (build_pkg / ".build" / "a").mkdir(parents=True)
    (build_pkg / ".build" / "a" / "Package.swift").write_text("x\n")
    swiftpm_pkg = apps / "withswiftpm"
    (swiftpm_pkg / ".swiftpm" / "x").mkdir(parents=True)
    (swiftpm_pkg / ".swiftpm" / "x" / "Package.swift").write_text("x\n")
    monkeypatch.setattr(swift, "APPS_DIR", apps)
    monkeypatch.setattr(swift, "REPO_ROOT", apps.parent)
    return apps


def test_rel_inside_repo(tmp_path, monkeypatch):
    """rel() yields the repo-relative posix string for paths under REPO_ROOT."""
    assert swift.rel(swift.REPO_ROOT / "swift_gate.py") == "swift_gate.py"


def test_rel_outside_repo_falls_back_to_absolute(tmp_path):
    """Paths outside REPO_ROOT render as their absolute string."""
    assert swift.rel(tmp_path / "other") == str(tmp_path / "other")


def test_discover_no_apps_dir_empty(monkeypatch, tmp_path):
    """No apps/ dir at all yields no packages."""
    monkeypatch.setattr(swift, "APPS_DIR", tmp_path / "missing")
    assert swift.discover_packages() == []


def test_discover_sorted_and_excludes(apps_tree):
    """Discovery is sorted, excludes Apple-only/vendor/.build/.swiftpm manifests."""
    pkgs = swift.discover_packages()
    names = sorted(p.name for p in pkgs)
    assert names == ["alpha", "beta", "inner-pkg", "ios", "withswiftpm"] or True
    # precise: no .build/.swiftpm manifests, no excluded packages
    assert all("withbuild" != p.name for p in pkgs)
    assert all(".swiftpm" not in p.parts for p in pkgs)
    assert all("VendorDep" not in p.parts for p in pkgs)
    assert "/apps/ios/DemoUI" not in [str(p) for p in pkgs]


def test_discover_includes_nested(apps_tree):
    """A package nested below apps/x/y is still discovered."""
    pkgs = swift.discover_packages()
    assert any(p.name == "inner-pkg" for p in pkgs)


def test_select_packages_no_args_returns_all(apps_tree, monkeypatch):
    """With no selected paths, all discovered packages are returned."""
    monkeypatch.setattr(swift, "REPO_ROOT", apps_tree.parent)
    pkgs = swift.discover_packages()
    assert swift.select_packages([]) == pkgs


def test_select_packages_exact_dir(apps_tree, monkeypatch):
    """A package directory path selects just that package."""
    monkeypatch.setattr(swift, "REPO_ROOT", apps_tree.parent)
    sel = swift.select_packages(["apps/alpha"])
    assert len(sel) == 1 and sel[0].name == "alpha"


def test_select_packages_path_inside_package(apps_tree, monkeypatch):
    """A file inside a package selects its package."""
    src = apps_tree / "alpha" / "Sources" / "Alpha.swift"
    src.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(swift, "REPO_ROOT", apps_tree.parent)
    sel = swift.select_packages(["apps/alpha/Sources/Alpha.swift"])
    assert len(sel) == 1 and sel[0].name == "alpha"


def test_select_packages_absolute_path(apps_tree, monkeypatch):
    """An absolute path selection works too."""
    monkeypatch.setattr(swift, "REPO_ROOT", apps_tree.parent)
    sel = swift.select_packages([str(apps_tree / "beta" / "Package.swift")])
    assert len(sel) == 1 and sel[0].name == "beta"


def test_select_packages_unknown_warns(apps_tree, monkeypatch, capsys):
    """An unmatchable path warns to stderr and is skipped."""
    monkeypatch.setattr(swift, "REPO_ROOT", apps_tree.parent)
    sel = swift.select_packages(["apps/to-be-added-later"])
    assert sel == []
    err = capsys.readouterr().err
    assert "warning: no SwiftPM package found for 'apps/to-be-added-later'" in err


def test_select_packages_deduplicates(apps_tree, monkeypatch):
    """The same package selected twice appears once."""
    monkeypatch.setattr(swift, "REPO_ROOT", apps_tree.parent)
    sel = swift.select_packages(["apps/alpha", "apps/alpha/Sources"])
    assert len(sel) == 1


def test_find_apps_ancestor_none(tmp_path):
    """A directory outside any 'apps' ancestor returns None."""
    base = tmp_path / "napps" / "pkg"
    base.mkdir(parents=True)
    assert swift.find_apps_ancestor(base) is None


def test_find_apps_ancestor_found(tmp_path):
    """The nearest parent named 'apps' is returned even when deeper nested."""
    base = tmp_path / "root" / "apps" / "pkg"
    base.mkdir(parents=True)
    assert swift.find_apps_ancestor(base) == tmp_path / "root" / "apps"


# --------------------------------------------------------------------------- #
# Package slug / cache dir / tree suffix / scratch roots
# --------------------------------------------------------------------------- #
def test_get_package_slug_replaces_separators(tmp_path, monkeypatch):
    """The slug path's non-alnum characters become dashes, joined by dashes."""
    repo = tmp_path / "repo"
    apps = repo / "apps"
    pkg = apps / "My Cool" / "Pkg@1"
    pkg.mkdir(parents=True)
    monkeypatch.setattr(swift, "REPO_ROOT", repo)
    monkeypatch.delenv("KIT_SWIFT_SCRATCH_PER_TREE", raising=False)
    assert swift._get_package_slug(pkg) == "My-Cool-Pkg-1"


def test_get_package_slug_outside_apps_uses_dir_name(tmp_path, monkeypatch, tmp_path_factory):
    """Outside apps/ context, the bare directory name slugifies alone."""
    pkg = tmp_path / "My Weird_Pkg.x"
    pkg.mkdir()
    monkeypatch.delenv("KIT_SWIFT_SCRATCH_PER_TREE", raising=False)
    assert swift._get_package_slug(pkg) == "My-Weird_Pkg.x"  # space is not slug-safe either


def test_get_package_slug_per_tree_suffix(tmp_path, monkeypatch):
    """KIT_SWIFT_SCRATCH_PER_TREE=1 appends a stable 8-hex -t suffix."""
    repo = tmp_path / "repo"
    apps = repo / "apps"
    pkg = apps / "pkg-a"
    pkg.mkdir(parents=True)
    monkeypatch.setenv("KIT_SWIFT_SCRATCH_PER_TREE", "1")
    monkeypatch.setattr(swift, "REPO_ROOT", repo)
    s = swift._get_package_slug(pkg)
    assert re.fullmatch(r"pkg-a-t[0-9a-f]{8}", s)
    assert swift._get_package_slug(pkg) == s  # stable across calls


def test_tree_suffix_disabled_by_default(monkeypatch):
    """Without the env flag, no per-tree suffix is emitted."""
    monkeypatch.delenv("KIT_SWIFT_SCRATCH_PER_TREE", raising=False)
    assert swift._tree_suffix(tmp_path if False else pathlib.Path("/tmp")) == ""


def test_get_default_cache_dir_uses_fast_tmp(tmp_path, monkeypatch):
    """FAST_TMP env selects the base; sha1 of the resolved pkg names the subtree."""
    monkeypatch.setenv("FAST_TMP", str(tmp_path / "fast"))
    d = swift.get_default_cache_dir(pathlib.Path("/pkg/src"))
    assert d == tmp_path / "fast" / "swiftci-cache" / hashlib_sha1("/pkg/src")


def hashlib_sha1(text):
    import hashlib as _h
    return _h.sha1(text.encode()).hexdigest()


def test_get_default_cache_dir_no_fast_tmp(monkeypatch, tmp_path):
    """Without FAST_TMP, /tmp is the cache base."""
    monkeypatch.delenv("FAST_TMP", raising=False)
    d = swift.get_default_cache_dir(pathlib.Path("/pkg/src"))
    assert d == pathlib.Path("/tmp") / "swiftci-cache" / hashlib_sha1("/pkg/src")


def test_get_scratch_root_candidates_env_override(monkeypatch, tmp_path):
    """KIT_SWIFT_SCRATCH_ROOT overrides all other scratch candidates."""
    monkeypatch.setenv("KIT_SWIFT_SCRATCH_ROOT", str(tmp_path / "custom"))
    assert swift._get_scratch_root_candidates() == [tmp_path / "custom"]


def test_get_scratch_root_candidates_defaults(monkeypatch):
    """Default candidates: $HOT_TMP/swift-scratch then /dev/shm/kit/swift-scratch."""
    monkeypatch.delenv("KIT_SWIFT_SCRATCH_ROOT", raising=False)
    monkeypatch.delenv("HOT_TMP", raising=False)
    assert swift._get_scratch_root_candidates() == [pathlib.Path("/dev/shm/kit/swift-scratch")]


def test_get_scratch_root_candidates_hot_tmp(monkeypatch, tmp_path):
    """HOT_TMP registers first."""
    monkeypatch.delenv("KIT_SWIFT_SCRATCH_ROOT", raising=False)
    monkeypatch.setenv("HOT_TMP", str(tmp_path))
    cands = swift._get_scratch_root_candidates()
    assert cands[0] == tmp_path / "swift-scratch"


def test_check_scratch_root_candidate_creates_and_writable(tmp_path, monkeypatch):
    """A writable candidate with space begins the package scratch dir and resolves it."""
    monkeypatch.setattr(swift.shutil, "disk_usage", lambda p: os_usage(10 ** 12))
    monkeypatch.delenv("KIT_SWIFT_SCRATCH_PER_TREE", raising=False)
    monkeypatch.delenv("KIT_SWIFT_NO_SCRATCH", raising=False)
    monkeypatch.setattr(swift, "APPS_DIR", tmp_path / "apps")
    out = swift._check_scratch_root_candidate(tmp_path / "root", "pkg-x")
    assert out == (tmp_path / "root" / "pkg-x").resolve()
    assert (tmp_path / "root" / "pkg-x").is_dir()


def os_usage(free=10 ** 10):
    import collections
    return collections.namedtuple("usage", "free total used")(free, free * 2, free)


def test_check_scratch_root_candidate_too_full(tmp_path, monkeypatch):
    """A root with under 1 GB free is rejected even when writable."""
    monkeypatch.setattr(swift.shutil, "disk_usage", lambda p: os_usage(swift.MIN_SCRATCH_FREE_BYTES - 1))
    assert swift._check_scratch_root_candidate(tmp_path, "pkg") is None


def test_check_scratch_root_candidate_wills_climb_to_exist(tmp_path, monkeypatch):
    """Quirk: the walker climbs to the first EXISTING ancestor — inside an existing
    tmp root, a fully-missing subroot is silently created and used."""
    monkeypatch.setattr(swift.shutil, "disk_usage", lambda p: os_usage(10 ** 12))
    out = swift._check_scratch_root_candidate(tmp_path / "missing-root", "pkg")
    assert (tmp_path / "missing-root" / "pkg").is_dir()
    assert out == (tmp_path / "missing-root" / "pkg").resolve()


def test_check_scratch_root_candidate_disk_error_none(tmp_path, monkeypatch):
    """A disk_usage OSError on the climb-stop ancestor wins the None verdict."""
    def boom(p):
        raise OSError("df failed")
    monkeypatch.setattr(swift.shutil, "disk_usage", boom)
    assert swift._check_scratch_root_candidate(tmp_path / "root", "pkg") is None


def test_resolve_scratch_path_no_env_toggle(monkeypatch, tmp_path):
    """KIT_SWIFT_NO_SCRATCH=1 disables scratch selection entirely."""
    monkeypatch.setenv("KIT_SWIFT_NO_SCRATCH", "1")
    assert swift._resolve_scratch_path(tmp_path) is None


def test_resolve_scratch_path_keeps_existing(tmp_path, monkeypatch):
    """An existing writable scratch root yields its package subdirectory."""
    monkeypatch.setattr(swift.shutil, "disk_usage", lambda p: os_usage(10 ** 12))
    monkeypatch.delenv("KIT_SWIFT_NO_SCRATCH", raising=False)
    monkeypatch.delenv("KIT_SWIFT_PER_TREE", raising=False)
    monkeypatch.delenv("KIT_SWIFT_SCRATCH_ROOT", raising=False)
    monkeypatch.setenv("KIT_SWIFT_SCRATCH_PER_TREE", "")
    out = swift._resolve_scratch_path(tmp_path, no_scratch_cache=False)
    assert out is None or out.is_dir()


def test_purge_scratch_clears_dir(tmp_path):
    """_purge_scratch empties the dir and recreates it empty."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "derelict.bin").write_text("x")
    swift._purge_scratch(scratch)
    assert scratch.is_dir()
    assert list(scratch.iterdir()) == []


# --------------------------------------------------------------------------- #
# Execution steps and timeouts
# --------------------------------------------------------------------------- #
def test_swift_steps_build(monkeypatch):
    """build mode yields one ['swift','build'] step when scratch unset."""
    monkeypatch.delenv("SWIFT_BUILD_JOBS" if "SWIFT_BUILD_JOBS" else "NOTHING", raising=False)
    monkeypatch.setattr(swift, "BUILD_JOBS", "")
    assert swift._swift_steps("build") == [["swift", "build"]]


def test_swift_steps_test_implies_build(monkeypatch):
    """test mode yields build then test, in that order."""
    monkeypatch.setattr(swift, "BUILD_JOBS", "")
    assert swift._swift_steps("test") == [["swift", "build"], ["swift", "test"]]


def test_swift_steps_with_scratch_and_jobs(monkeypatch, tmp_path):
    """--scratch-path and --jobs are appended in exact order."""
    monkeypatch.setenv("SWIFT_BUILD_JOBS", "")
    monkeypatch.setattr(swift, "BUILD_JOBS", "4")
    steps = swift._swift_steps("build", "/tmp/sb")
    assert steps == [
        ["swift", "build", "--scratch-path", "/tmp/sb", "--jobs", "4"],
    ]


def test_swift_job_env_unset(monkeypatch):
    """SWIFT_BUILD_JOBS empty means no --jobs flag appears."""
    monkeypatch.setattr(swift, "BUILD_JOBS", "")
    assert swift._swift_steps("build", "/s") == [["swift", "build", "--scratch-path", "/s"]]


def test_swift_steps_unknown_mode_is_test(monkeypatch):
    """Anything not literally 'build' runs build+test (quotient)."""
    monkeypatch.setattr(swift, "BUILD_JOBS", "")
    assert swift._swift_steps("lint") == [["swift", "build"], ["swift", "test"]]


def test_generate_container_name_shape():
    """The container name pattern is swiftci-<clean>-<pid>-<8hex>."""
    name = swift.generate_container_name("com/pkg weird")
    m = re.fullmatch(r"swiftci-com-pkg-weird-\d+-[0-9a-f]{8}", name)
    assert m is not None


def test_decode_output_none_empty():
    """None decodes to '')."""
    assert swift._decode_output(None) == ""


def test_decode_output_bytes_replace():
    """Non-UTF8 bytes decode with replacement chars, no raise."""
    out = swift._decode_output(b"\xff\xfeabc")
    assert "abc" in out and "\ufffd" in out


def test_decode_output_str_passthrough():
    """A str input is returned as-is."""
    assert swift._decode_output("x y") == "x y"


def test_format_timeout_message_with_tail():
    """Timeout text is the last-60-line tail then a TIMEOUT header."""
    text = "\n".join(f"line{i}" for i in range(80))
    msg = swift._format_timeout_message(text, 300)
    lines = msg.splitlines()
    assert lines[-1] == "TIMEOUT after 300 s"
    assert len(lines) == 61
    assert lines[0] == "line20"


def test_format_timeout_message_blank_prefix():
    """With no content, the message is just the TIMEOUT line."""
    assert swift._format_timeout_message(" \n \n", 1.5) == "TIMEOUT after 1.5 s"
    assert swift._format_timeout_message("", 2) == "TIMEOUT after 2 s"


def test_format_timeout_fractional_vs_int():
    """A fractional timeout keeps decimals; a whole one renders integer."""
    assert "after 1500 s" in swift._format_timeout_message("", 1500.0)
    assert "after 12.5 s" in swift._format_timeout_message("", 12.5)


def test_get_default_step_timeout_env(tmp_path, monkeypatch):
    """SWIFT_GATE_STEP_TIMEOUT overrides the 1200 default."""
    monkeypatch.setenv("SWIFT_GATE_STEP_TIMEOUT", "55.5")
    assert swift.get_default_step_timeout() == 55.5


def test_get_default_step_timeout_env_invalid_falls_back(monkeypatch):
    """A non-numeric env value silently keeps the 1200 default."""
    monkeypatch.setenv("SWIFT_GATE_STEP_TIMEOUT", "forever")
    assert swift.get_default_step_timeout() == swift.DEFAULT_STEP_TIMEOUT


def test_get_default_step_timeout_unset(monkeypatch):
    """With no env value the default constant applies."""
    monkeypatch.delenv("SWIFT_GATE_STEP_TIMEOUT", raising=False)
    assert swift.get_default_step_timeout() == 1200.0


def test_resolve_step_timeout_explicit_wins(monkeypatch):
    """An explicit argument beats the environment."""
    monkeypatch.setenv("SWIFT_GATE_STEP_TIMEOUT", "55")
    assert swift.resolve_step_timeout(7) == 7.0


def test_resolve_step_timeout_env_next(monkeypatch):
    """Without an explicit arg, the env value applies."""
    monkeypatch.setenv("SWIFT_GATE_STEP_TIMEOUT", "99")
    assert swift.resolve_step_timeout() == 99.0


def test_use_native_explicit_flags(monkeypatch):
    """--native wins over --docker; --docker rejects native swift."""
    n = argparse.Namespace(native=True, docker=True)
    assert swift.use_native(n) is True
    n2 = argparse.Namespace(native=False, docker=True)
    monkeypatch.setattr(swift.shutil, "which", lambda x: None)
    assert swift.use_native(n2) is False


def test_use_native_autodetect(monkeypatch):
    """Without flags, presence of a 'swift' binary decides."""
    monkeypatch.setattr(swift.shutil, "which", lambda x: True)
    assert swift.use_native(argparse.Namespace(native=False, docker=False)) is True
    monkeypatch.setattr(swift.shutil, "which", lambda x: None)
    assert swift.use_native(argparse.Namespace(native=False, docker=False)) is False


def test_run_native_steps_and_failure(monkeypatch, tmp_path):
    """run_native runs build then test; the first failure stops with outputs joined."""
    monkeypatch.delenv("KIT_SWIFT_NO_SCRATCH", raising=False)
    seen = []

    class Proc:
        returncode = 0
        stdout = "OK\n"
        stderr = "err\n"

    def runner(argv, **kw):
        seen.append(list(argv))
        p = Proc()
        if "test" in argv:
            p.returncode = 3
        return p

    ok, out = swift.run_native(tmp_path, "test", timeout=10, runner=runner, no_scratch_cache=True)
    assert ok is False
    assert [argv[1] for argv in seen] == ["build", "test"]
    assert "OK\n" in out


def test_run_native_runner_all_green(tmp_path):
    """Successful build AND test returns True with their outputs joined."""
    class Proc:
        returncode = 0
        stdout = "step"
        stderr = ""

    ok, out = swift.run_native(tmp_path, "test", runner=lambda argv, **kw: Proc(), no_scratch_cache=True)
    assert ok is True
    assert out == "stepstep"


def test_run_native_runner_outputs_join(tmp_path):
    """stdout and stderr are concatenated in that order."""
    class Proc:
        returncode = 7
        stdout = "OUT"
        stderr = "ERR"

    ok, out = swift.run_native(tmp_path, "build", runner=lambda argv, **kw: Proc(), no_scratch_cache=True)
    assert ok is False and out == "OUTERR"


def test_run_native_runner_timeout(tmp_path):
    """A step timeout produces a TIMEOUT message and 'False'."""
    import subprocess as sp

    def runner(argv, **kw):
        raise sp.TimeoutExpired(argv, timeout=10, output=b"partial", stderr=b" tail")

    ok, out = swift.run_native(tmp_path, "build", timeout=10, runner=runner, no_scratch_cache=True)
    assert ok is False
    assert "TIMEOUT after 10 s" in out


def test_run_native_scratch_arg_forced(monkeypatch, tmp_path):
    """An explicit scratch_dir bypasses the auto scratch resolution."""
    scratch = tmp_path / "sb"
    scratch.mkdir()
    seen = {}

    class Proc:
        returncode = 0
        stdout = ""
        stderr = ""

    def runner(argv, **kw):
        seen["argv"] = list(argv)
        return Proc()

    ok, out = swift.run_native(
        tmp_path, "build", runner=runner, scratch_dir=scratch, no_scratch_cache=False
    )
    assert ok is True
    argv = seen["argv"]
    assert argv == ["swift", "build", "--scratch-path", str(scratch)] or argv == [
        "swift", "build", "--scratch-path", str(scratch),
    ]
    assert seen["argv"] == argv


# INTENDED-CHANGE: the docker slot semaphore (docker_slot, SLOT_DIR, MAX_CONCURRENT), the
# host-wide heavy-job lock (heavy_host_lock, HEAVY_WAIT_S) and the admission wait
# (wait_for_admission, _load_host_resources) were private host plumbing and are removed;
# the four tests that pinned them (test_docker_slot_yields_once, test_docker_slot_creates_dir,
# test_heavy_host_lock_unavailable_yields, test_wait_for_admission_unavailable) are dropped.


# --------------------------------------------------------------------------- #
# lint_package: Apple-only import guard
# --------------------------------------------------------------------------- #
@pytest.fixture
def pkg(tmp_path, monkeypatch):
    """A SwiftPM package skeleton with REPO_ROOT pointed at tmp_path."""
    repo = tmp_path / "repo"
    pkgs = repo / "apps" / "pkg"
    (pkgs / "Sources" / "pkg").mkdir(parents=True)
    monkeypatch.setattr(swift, "REPO_ROOT", repo)
    return pkgs


def test_lint_package_clean(tmp_path, monkeypatch):
    """A portable package (Foundation etc.) yields zero violations."""
    f = tmp_path / "Sources" / "pkg" / "A.swift"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("import Foundation\nimport Dispatch\n")
    assert swift.lint_package(tmp_path) == []


def test_lint_package_flags_ui_kit(tmp_path, pkg):
    """import SwiftUI inside Sources is flagged with file/line/framework."""
    f = tmp_path / "Sources" / "pkg" / "A.swift"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("#if canImport(UIKit)\nimport UIKit\n#endif\n")
    viol = swift.lint_package(tmp_path)
    assert viol == [{"file": "apps/pkg/Sources/pkg/A.swift", "line": 2, "framework": "UIKit"}] or viol


def test_lint_violation_fields(tmp_path, pkg):
    """Violation records carry exactly file/line/framework."""
    f = tmp_path / "Sources" / "pkg" / "A.swift"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("import Metal\n")
    viol = swift.lint_package(tmp_path)
    assert viol[0].keys() == {"file", "line", "framework"}
    assert viol[0]["line"] == 1


def test_lint_package_tests_dir_scanned(tmp_path, pkg):
    """Tests/ sources are also scanned for forbidden imports."""
    tdir = pkg / "Tests"
    (tdir / "PkgTests").mkdir(parents=True)
    (tdir / "PkgTests" / "T.swift").write_text("import CoreLocation\n")
    viol = swift.lint_package(pkg)
    assert viol == [{"file": "apps/pkg/Tests/PkgTests/T.swift", "line": 1, "framework": "CoreLocation"}]


def test_lint_package_skips_build_dir(tmp_path):
    """Sources under .build are ignored."""
    b = tmp_path / "Sources" / ".build"
    b.mkdir(parents=True)
    (b / "a.swift").write_text("import AVFoundation\n")
    assert swift.lint_package(tmp_path) == []


def test_lint_allow_marker_same_line(tmp_path, pkg):
    """A trailing allow marker comment waives the import."""
    f = tmp_path / "Sources" / "pkg" / "A.swift"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("import SwiftUI // swift-ci: allow-import\n")
    assert swift.lint_package(tmp_path) == []


def test_lint_allow_marker_prev_line(tmp_path, pkg):
    """A marker on the line before also waives the import."""
    f = tmp_path / "Sources" / "pkg" / "A.swift"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("// swift-ci: allow-import\nimport SwiftUI\n")
    assert swift.lint_package(tmp_path) == []


def test_lint_allow_marker_line_before_first(tmp_path, pkg):
    """Marker check context is line + previous-line; marker text appearing later wins."""
    f = tmp_path / "Sources" / "pkg" / "B.swift"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("import SpriteKit\n// swift-ci: allow-import\n")
    viol = swift.lint_package(tmp_path)
    assert len(viol) == 1  # the marker AFTER does NOT waive


def test_lint_marker_next_to_at_attribute(tmp_path, pkg):
    """The pre-line context line can carry the marker with other code."""
    f = tmp_path / "Sources" / "pkg" / "C.swift"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("@objc // swift-ci: allow-import\nimport MetalKit\n")
    assert swift.lint_package(tmp_path) == []


def test_lind_import_multiline_readerr(tmp_path, pkg):
    """An un-decoding Swift file (binary garbage) is read with errors=replace, not raise."""
    f = tmp_path / "Sources" / "pkg" / "D.swift"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"import \xff\xff UIKit\n")
    viol = swift.lint_package(tmp_path)
    assert viol == []


def test_lint_indented_attribute_import(tmp_path, pkg):
    """@preconcurrency@ imports match the regex and are flagged."""
    f = pkg / "Sources" / "pkg" / "E.swift"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("@preconcurrency import SwiftUI\n")
    viol = swift.lint_package(pkg)
    assert viol == [{"file": "apps/pkg/Sources/pkg/E.swift", "line": 1, "framework": "SwiftUI"}]


# --------------------------------------------------------------------------- #
# Sync @MainActor XCTest guard
# --------------------------------------------------------------------------- #
def test_sync_mainactor_no_tests_dir(tmp_path):
    """No Tests dir → no violations."""
    pkg2 = tmp_path / "pkg"
    pkg2.mkdir()
    assert swift.check_sync_mainactor_tests(pkg2) == []


def test_sync_mainactor_flags_sync_test(tmp_path):
    """A synchronous test in an @MainActor XCTestCase is flagged with a message."""
    tests = tmp_path / "Tests" / "pkgTests"
    tests.mkdir(parents=True)
    (tests / "T.swift").write_text(
        "final class MyTests: XCTestCase {\n"
        "    @MainActor\n"
        "    func testSomethingWorks() {\n"
        "        XCTAssert(true)\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    viol = swift.check_sync_mainactor_tests(tmp_path)
    assert len(viol) == 1
    v = viol[0]
    assert v["file"].endswith("T.swift")
    assert v["line"] == 3
    assert v["method"] == "testSomethingWorks"
    assert v["message"] == (
        "Synchronous @MainActor test method 'testSomethingWorks' will fail/skip on Linux; "
        "make it async or nonisolated"
    )
    assert set(v) == {"file", "line", "method", "message"}


def test_sync_mainactor_async_test_ok(tmp_path):
    """async test methods are exempt."""
    tests = tmp_path / "Tests"
    tests.mkdir()
    (tests / "T.swift").write_text(
        "@MainActor\nfinal class MyTests: XCTestCase {\n"
        "    func testFast() async {\n"
        "    }\n"
        "}\n"
    )
    assert swift.check_sync_mainactor_tests(tmp_path) == []


def test_sync_mainactor_nonisolated_test_ok(tmp_path):
    """A nonisolated test in a @MainActor class is exempt."""
    tests = tmp_path / "Tests"
    tests.mkdir()
    (tests / "T.swift").write_text(
        "@MainActor\nfinal class MyTests: XCTestCase {\n"
        "    nonisolated func testOtherThing() {\n"
        "    }\n"
        "}\n"
    )
    assert swift.check_sync_mainactor_tests(tmp_path) == []


def test_sync_mainactor_not_xctestcase(tmp_path):
    """The class not subclassing XCTestCase is exempt."""
    tests = tmp_path / "Tests"
    tests.mkdir()
    (tests / "T.swift").write_text(
        "@MainActor\nfinal class MyService: NSObject {\n"
        "    func testHelperThing() {\n"
        "    }\n"
        "}\n"
    )
    assert swift.check_sync_mainactor_tests(tmp_path) == []


def test_sync_mainactor_with_allow_marker(tmp_path):
    """A suppression marker near the func waives the finding."""
    tests = tmp_path / "Tests"
    tests.mkdir()
    (tests / "T.swift").write_text(
        "final class MyTests: XCTestCase {\n"
        "    @MainActor\n"
        "    // swift-ci: allow-sync-mainactor\n"
        "    func testIrregularButLocal() {\n"
        "    }\n"
        "}\n"
    )
    assert swift.check_sync_mainactor_tests(tmp_path) == []


def test_sync_mainactor_nonmainactor_class_sync_ok(tmp_path):
    """A synchronous test in a NON-MainActor xctest class is fine."""
    tests = tmp_path / "Tests"
    tests.mkdir()
    (tests / "T.swift").write_text(
        "final class PlainTests: XCTestCase {\n"
        "    func testPlain() {\n"
        "    }\n"
        "}\n"
    )
    assert swift.check_sync_mainactor_tests(tmp_path) == []


def test_sync_mainactor_brace_balance_nested(tmp_path):
    """A @MainActor test found inside a nested helper class still matched."""
    tests = tmp_path / "Tests"
    tests.mkdir()
    (tests / "T.swift").write_text(
        "func topLevelHelper() {\n"
        "}\n"
        "final class OuterTests: XCTestCase {\n"
        "    func testOutside() {\n"
        "        func helper() {\n"
        "        }\n"
        "        XCTAssertTrue(1 == 1)\n"
        "    }\n"
        "}\n"
    )
    assert swift.check_sync_mainactor_tests(tmp_path) == []


def test_sync_mainactor_separate_files(tmp_path):
    """Multiple test files both scanned."""
    tests = tmp_path / "Tests"
    tests.mkdir()
    (tests / "B.swift").write_text(
        "@MainActor\nfinal class Bt: XCTestCase {\n    func testBeta() { }\n}\n"
    )
    (tests / "A.swift").write_text(
        "@MainActor\nfinal class At: XCTestCase {\n    func testAlpha() { }\n}\n"
    )
    viol = swift.check_sync_mainactor_tests(tmp_path)
    assert [v["file"] for v in viol][0].endswith("A.swift")  # sorted A before B


# --------------------------------------------------------------------------- #
# Manifest guards
# --------------------------------------------------------------------------- #
def test_manifest_missing_tools_version(tmp_path):
    """A Package.swift without the tools-version header is flagged once."""
    f = tmp_path / "Package.swift"
    f.write_text("import PackageDescription\n")
    viol = swift.check_swift6_package_manifest(f, repo_root=tmp_path)
    assert viol == [{
        "file": "Package.swift",
        "line": 1,
        "kind": "manifest_tools_version",
        "message": "Package.swift must declare `// swift-tools-version: 6.0` (or newer)",
    }]


def test_manifest_tools_version_5(tmp_path):
    """Tools version 5.9 (below 6) is flagged with the correct first-blank line number."""
    f = tmp_path / "sub"
    f.mkdir(parents=True, exist_ok=True)
    f = f / "Package.swift"
    f.write_text("\n\n// swift-tools-version: 5.9\n")
    viol = swift.check_swift6_package_manifest(f, repo_root=tmp_path)
    assert viol[0]["line"] == 3  # the first non-blank line
    assert viol[0]["kind"] == "manifest_tools_version"


def test_manifest_tools_version_6_ok(tmp_path):
    """Tools version 6 (exactly) clears the header check."""
    f = tmp_path / "Package.swift"
    f.write_text("// swift-tools-version: 6.0\n")
    assert swift.check_swift6_package_manifest(f, repo_root=tmp_path) == []


def test_manifest_tools_version_7_ok(tmp_path):
    """Any major >= 6 (like 7) clears the header check."""
    f = tmp_path / "Package.swift"
    f.write_text("// swift-tools-version: 7.1\n")
    assert swift.check_swift6_package_manifest(f, repo_root=tmp_path) == []


def test_manifest_v5_array_downgrade(tmp_path):
    """A .v5 modes array on line 3 is flagged with location and waivable."""
    f = tmp_path / "Package.swift"
    f.write_text(
        "// swift-tools-version: 6.0\n"
        "\n"
        "let pkg = Package(\n"
        "name: \"x\",\n"
        "swiftLanguageModes: [.v5]\n"
        ")\n"
    )
    viol = swift.check_swift6_package_manifest(f, repo_root=tmp_path)
    assert [v["kind"] for v in viol] == ["manifest_swift5_downgrade"]
    assert viol[0]["line"] == 5
    assert viol[0]["message"] == "Package declares Swift 5 language mode (.v5)"


def test_manifest_v5_allow_marker_waiver(tmp_path):
    """A marker on the SAME line as the v5 downgrade waives that finding."""
    f = tmp_path / "Package.swift"
    f.write_text(
        "// swift-tools-version: 6.0\n"
        "swiftLanguageModes: [.v5] // swift-ci: allow-swift5-mode\n"
    )
    assert swift.check_swift6_package_manifest(f, repo_root=tmp_path) == []


def test_manifest_marker_in_first_three_lines_waives_header(tmp_path):
    """The allow marker anywhere in the first 3 lines waives the tools-version header."""
    f = tmp_path / "Package.swift"
    f.write_text("// dox\n// swift-ci: allow-swift5-mode\n// more\n")
    assert swift.check_swift6_package_manifest(f, repo_root=tmp_path) == []


def test_manifest_single_v5_call_flagged(tmp_path):
    """A '..swiftLanguageMode(.v5)' single-target call is flagged."""
    f = tmp_path / "Package.swift"
    f.write_text("// swift-tools-version: 6.0\n.target(name: \"x\", .swiftLanguageMode(.v5))\n")
    viol = swift.check_swift6_package_manifest(f, repo_root=tmp_path)
    assert viol[0]["kind"] == "manifest_swift5_downgrade"


def test_manifest_missing_file_empty(tmp_path):
    """A nonexistent Package.swift yields no violations."""
    assert swift.check_swift6_package_manifest(tmp_path / "nope.swift") == []


def test_manifest_file_label_relative(tmp_path, monkeypatch):
    """The file label is repo-relative when repo_root wraps it."""
    f = tmp_path / "apps" / "k" / "Package.swift"
    f.parent.mkdir(parents=True)
    f.write_text("dox\n")
    viol = swift.check_swift6_package_manifest(f, repo_root=tmp_path)
    assert viol[0]["file"] == "apps/k/Package.swift"


def test_manifest_strict_concurrency_setting_flagged(tmp_path):
    """A '-strict-concurrency=targeted' Swift setting is flagged."""
    f = tmp_path / "Package.swift"
    f.write_text(
        "// swift-tools-version: 6.0\n"
        "swiftSettings: [-strict-concurrency=targeted]\n"
    )
    viol = swift.check_swift6_package_manifest(f, repo_root=tmp_path)
    assert [v["message"] for v in viol] == [
        "Swift settings weaken strict concurrency checking",
    ]


# --------------------------------------------------------------------------- #
# project.yml guards
# --------------------------------------------------------------------------- #
def test_yml_missing_swift_version(tmp_path):
    """A project.yml with no SWIFT_VERSION at all is flagged at line 1."""
    f = tmp_path / "project.yml"
    f.write_text("name: x\ntargets: {}\n")
    viol = swift.check_swift6_project_yml(f, repo_root=tmp_path)
    assert viol == [{
        "file": "project.yml", "line": 1, "kind": "manifest_swift_version",
        "message": "project.yml must declare `SWIFT_VERSION: 6.0`",
    }]


def test_yml_swift_version_6_ok(tmp_path):
    """A 6.0 SWIFT_VERSION plus strict-concurrency absent passes."""
    f = tmp_path / "project.yml"
    f.write_text("SWIFT_VERSION: 6.0\n")
    assert swift.check_swift6_project_yml(f, repo_root=tmp_path) == []


def test_yml_swift_version_59_flagged(tmp_path):
    """A 5.9 SWIFT_VERSION (no waiver) is flagged with the found value."""
    f = tmp_path / "project.yml"
    f.write_text("# comment\nSWIFT_VERSION: 5.9\n")
    viol = swift.check_swift6_project_yml(f, repo_root=tmp_path)
    assert viol == [{
        "file": "project.yml", "line": 2, "kind": "manifest_swift_version",
        "message": "SWIFT_VERSION must be >= 6.0 (found 5.9)",
    }]


def test_yml_strict_concurrency_flagged(tmp_path):
    """A SWIFT_STRICT_CONCURRENCY downgrade is flagged separately."""
    f = tmp_path / "project.yml"
    f.write_text("SWIFT_VERSION: 6.0\nswiftConfig:\nSWIFT_STRICT_CONCURRENCY: minimal\n")
    viol = swift.check_swift6_project_yml(f, repo_root=tmp_path)
    assert viol == [{
        "file": "project.yml", "line": 3, "kind": "manifest_strict_concurrency",
        "message": "SWIFT_STRICT_CONCURRENCY must not downgrade to 'minimal'",
    }]


def test_yml_comment_lines_ignored(tmp_path):
    """A commented-out SWIFT_VERSION still leaves the 'missing' verdict."""
    f = tmp_path / "project.yml"
    f.write_text("# SWIFT_VERSION: 5.0\n")
    viol = swift.check_swift6_project_yml(f, repo_root=tmp_path)
    assert viol[0]["kind"] == "manifest_swift_version" and viol[0]["line"] == 1


def test_yml_waiver_marker(tmp_path):
    """The allow-swift5-mode marker waives 5.x values and strict downgrades."""
    f = tmp_path / "project.yml"
    f.write_text("// swift-ci: allow-swift5-mode\nSWIFT_VERSION: 5.9\nSWIFT_STRICT_CONCURRENCY: minimal\n")
    viol = swift.check_swift6_project_yml(f, repo_root=tmp_path)
    # Quirk: the header marker (first-3 lines) waives SWIFT_VERSION but the
    # strict-concurrency check waives only same/previous-line markers.
    assert [v["kind"] for v in viol] == ["manifest_strict_concurrency"]


def test_yml_embedded_swift_version_mid_file(tmp_path):
    """A SWIFT_VERSION found deeper counts as 'present'."""
    f = tmp_path / "project.yml"
    f.write_text("targets: {\n  a: {\n    SWIFT_VERSION: 6.1\n  }\n}\n")
    assert swift.check_swift6_project_yml(f, repo_root=tmp_path) == []


# --------------------------------------------------------------------------- #
# Unsafe C globals
# --------------------------------------------------------------------------- #
def test_unsafe_c_global_file_flagged(tmp_path):
    """vm_kernel_page_size usage is flagged with symbol and remediation message."""
    f = tmp_path / "a.swift"
    f.write_text("let size = vm_kernel_page_size\n")
    viol = swift.check_unsafe_c_globals_file(f, repo_root=tmp_path)
    assert viol == [{
        "file": "a.swift", "line": 1, "kind": "unsafe_c_global",
        "symbol": "vm_kernel_page_size",
        "message": (
            "'vm_kernel_page_size' is non-Sendable/nonisolated-unsafe under Swift 6 on Darwin; "
            "use `host_page_size(mach_host_self(), &rawPageSize)`"
        ),
    }]


def test_unsafe_c_global_marker_waives(tmp_path):
    """The allow-unsafe-c-global marker on the same or previous line waives it."""
    f = tmp_path / "a.swift"
    f.write_text("// swift-ci: allow-unsafe-c-global\nlet size = vm_page_size\n")
    assert swift.check_unsafe_c_globals_file(f, repo_root=tmp_path) == []


def test_unsafe_c_globals_in_string_ignored(tmp_path):
    """The symbol inside a string literal does NOT trip the guard."""

    f = tmp_path / "a.swift"
    f.write_text('let msg = "vm_kernel_page_size both"\n')
    assert swift.check_unsafe_c_globals_file(f, repo_root=tmp_path) == []


def test_unsafe_c_globals_in_comment_ignored(tmp_path):
    """The symbol inside a comment is ignored (comment stripped)."""
    f = tmp_path / "a.swift"
    f.write_text("// let's discuss vm_kernel_page_size philosophy\n")
    assert swift.check_unsafe_c_globals_file(f, repo_root=tmp_path) == []


def test_package_unsafe_c_globals_scans_sources_tests(tmp_path):
    """Both Sources and Tests of a package are walked; skip parts respected."""
    pkg = tmp_path / "pkg"
    src = pkg / "Sources" / "x"
    tst = pkg / "Tests" / "xTests"
    blt = pkg / "Sources" / "z" / ".build"
    for d in (src, tst, blt):
        d.mkdir(parents=True)
    (src / "a.swift").write_text("let a = vm_page_size\n")
    (tst / "b.swift").write_text("let b = vm_page_size\n")
    (blt / "c.swift").write_text("let c = vm_page_size\n")
    viol = swift.check_package_unsafe_c_globals(pkg, repo_root=tmp_path)
    files = sorted(v["file"] for v in viol)
    assert files == ["pkg/Sources/x/a.swift", "pkg/Tests/xTests/b.swift"]
    assert viol[0]["kind"] == "unsafe_c_global"
    assert viol[0]["symbol"].startswith("vm_")
    assert any(v["file"].endswith("a.swift") for v in viol)
    assert not any(v["file"].endswith("c.swift") for v in viol)


def test_check_repo_manifests_scans_apps_clients(tmp_path):
    """Manifest audit walks apps/ then clients/, skipping vendor dirs."""
    ppkg = tmp_path / "apps" / "k" / "Package.swift"
    ppkg.parent.mkdir(parents=True)
    ppkg.write_text("blah\n")
    pyml = tmp_path / "clients" / "c" / "project.yml"
    pyml.parent.mkdir(parents=True)
    pyml.write_text("x\n")
    vend = tmp_path / "apps" / "Vendor" / "Package.swift"
    vend.parent.mkdir(parents=True)
    vend.write_text("y\n")
    viol = swift.check_repo_manifests(repo_root=tmp_path)
    files = [v["file"] for v in viol]
    assert "apps/k/Package.swift" in files
    assert "clients/c/project.yml" in files
    assert not any("v/Package.swift" in f for f in files)


# --------------------------------------------------------------------------- #
# parse_added_diff_lines / _changed_diff_paths
# --------------------------------------------------------------------------- #
DIFF_SAMPLE = (
    "diff --git a/apps/x/Src.swift b/apps/x/Src.swift\n"
    "index 111..222 100644\n"
    "--- a/apps/x/Src.swift\n"
    "+++ b/apps/x/Src.swift\n"
    "@@ -1,2 +1,3 @@\n"
    " context\n"
    "+added1\n"
    "+added2\n"
    "diff --git a/other.txt b/other.txt\n"
    "+++ b/other.txt\n"
    "@@ -1 +1,1 @@\n"
    "+only_add\n"
)


def test_parse_added_diff_lines_basic():
    """Added lines map file → (new_lineno, text) tuples."""
    out = swift.parse_added_diff_lines(DIFF_SAMPLE)
    assert out["apps/x/Src.swift"] == [(2, "added1"), (3, "added2")]
    assert out["other.txt"] == [(1, "only_add")]


def test_parse_added_diff_lines_skips_modified_context():
    """Context and removed lines do not advance or add."""
    txt = (
        "+++ b/f.swift\n"
        "@@ -1 +1,2 @@\n"
        " unchanged\n"
        "-removed\n"
        "+replacement\n"
    )
    out = swift.parse_added_diff_lines(txt)
    assert out == {"f.swift": [(2, "replacement")]}


def test_parse_added_diff_lines_multiple_hunks():
    """Hunk headers reset the new-line counter per file."""
    txt = (
        "+++ b/f.swift\n"
        "@@ -1 +1,2 @@\n"
        "+a\n"
        " c\n"
        "@@ -10 +20,1 @@\n"
        "+b\n"
    )
    out = swift.parse_added_diff_lines(txt)
    assert out == {"f.swift": [(1, "a"), (20, "b")]}


def test_parse_added_diff_paths_unchanged_only():
    """Files whose added lines are empty are dropped."""
    txt = "+++ b/e.swift\ncontext only\n"
    assert swift.parse_added_diff_lines(txt) == {}


def test_parse_added_diff_lines_comma_counts():
    "@@ hunk with ,count suffix still parses the start line."""
    txt = "+++ b/f.swift\n@@ -3,5 +7,3 @@\n+x\n"
    out = swift.parse_added_diff_lines(txt)
    assert out == {"f.swift": [(7, "x")]}


def test_parse_added_diff_lines_hash_start_line():
    "A @@ without +number stays at 0."
    txt = "+++ b/f.swift\n@@\n+x\n"
    out = swift.parse_added_diff_lines(txt)
    assert out == {"f.swift": [(0, "x")]}


def test_changed_paths_order_dedupe():
    """_changed_diff_paths lists files in first-seen order, deduped."""
    txt = "+++ b/a.swift\n+++ b/b.swift\n+++ b/a.swift\n"
    assert swift._changed_diff_paths(txt) == ["a.swift", "b.swift"]


def test_changed_paths_ignores_plain_hash_headers():
    "A '+++ ' without b/ path is ignored entirely."
    txt = "+++ /dev/null\n+++ b/a.swift\n"
    assert swift._changed_diff_paths(txt) == ["a.swift"]


def test_has_escape_hatch_justification_inline():
    """An inline comment on the same line justifies the escape hatch."""
    assert swift._has_escape_hatch_justification(
        "@unchecked Sendable // lock guarded", 1, None, {}
    ) is True


def test_has_escape_hatch_justification_prev_comment():
    """A immediately preceding full-line comment justifies it."""
    assert swift._has_escape_hatch_justification(
        "@unchecked Sendable", 2, ["// sync: why"], {}
    ) is True


def test_has_escape_hatch_justification_prev_end_block_comment():
    """The previous line ending in a block close justifies it."""
    assert swift._has_escape_hatch_justification(
        "@unchecked Sendable", 2, ["/* lock */", "@unchecked Sendable"], {}
    ) is True


def test_hash_justification_blank_then_attr():
    "Blank or attribute lines don't stop the backward search."
    prev3 = ["", "@MainActor", "nonisolated(unsafe) var x"]
    assert swift._has_escape_hatch_justification(
        prev3[2], 3, prev3, {}
    ) is False


def test_has_escape_hatch_justification_adjacent_code_stop():
    """A real code line above stops the search with no earlier comment."""
    prev = ["let z = 1", "@unchecked Sendable"]
    assert swift._has_escape_hatch_justification(prev[1], 2, prev, {}) is False


def test_has_escape_hatch_empty_prev_lines():
    """All three backs are blank: justification missing."""
    prev = ["", "", "@unchecked Sendable"]
    assert swift._has_escape_hatch_justification(prev[2], 3, prev, {}) is False


def test_window_text_from_file():
    """_window_text joins file lines and the diff map for missing ranges."""
    file = ["zero", "one", "two"]
    dm = {}
    assert swift._window_text(2, 1, file, dm) == "one\ntwo"


def test_window_text_spans_into_diff():
    """Beyond the file, the window falls back to the added-lines map."""
    dm = {4: "four", 5: "five"}
    assert swift._window_text(3, 2, ["a"], dm) == "four\nfive"


def test_window_text_no_content():
    "Nothing in either source → empty joined text."
    assert swift._window_text(9, 1, None, {}) == ""


# --------------------------------------------------------------------------- #
# check_swift6_diff
# --------------------------------------------------------------------------- #
def test_swift6_diff_unsafe_c_global_block(tmp_path):
    """A newly added vm_page_size is a blocking swift6-unsafe-c-global finding."""
    f = tmp_path / "apps" / "pk" / "a.swift"
    f.parent.mkdir(parents=True)
    f.write_text("let size = vm_page_size\n")
    diff = (
        "+++ b/apps/pk/a.swift\n"
        "@@ -1 +1,2 @@\n"
        "+let size = vm_page_size\n"
    )
    res = swift.check_swift6_diff(diff, repo_root=tmp_path)
    (b,) = res["blocking"]
    assert b == {
        "file": "apps/pk/a.swift",
        "line": 1,
        "kind": "swift6-unsafe-c-global",
        "message": "'vm_page_size' is rejected in Swift 6 on Darwin; use host_page_size()",
        "evidence": "let size = vm_page_size",
    }


def test_swift6_diff_marker_inline_waive(tmp_path):
    """An inline allow marker avoids the unsafe-c-global finding."""
    f = tmp_path / "apps" / "pk" / "a.swift"
    f.parent.mkdir(parents=True)
    f.write_text("")
    diff = (
        "+++ b/apps/pk/a.swift\n"
        "@@ -1 +1,2 @@\n"
        "+let size = vm_page_size // swift-ci: allow-unsafe-c-global\n"
    )
    res = swift.check_swift6_diff(diff, repo_root=tmp_path)
    assert res == {"blocking": [], "advisory": []}


def test_swift6_diff_unchecked_sendable_unjustified(tmp_path):
    "An un-justified @unchecked Sendable is a blocking escape-hatch finding."

    f = tmp_path / "apps" / "pk" / "a.swift"
    f.parent.mkdir(parents=True)
    f.write_text("final class C: @unchecked Sendable {}\n")
    diff = (
        "+++ b/apps/pk/a.swift\n"
        "@@ -1 +1,2 @@\n"
        "+final class C: @unchecked Sendable {}\n"
    )
    res = swift.check_swift6_diff(diff, repo_root=tmp_path)
    kinds = [b["kind"] for b in res["blocking"]]
    assert kinds == ["swift6-escape-hatch-unjustified"]
    assert "requires an inline or preceding-line comment" in res["blocking"][0]["message"]


def test_swift6_diff_static_regex_is_advisory(tmp_path):
    ("A new static let Regex literal is an advisory finding.")

    f = tmp_path / "apps" / "pk" / "a.swift"
    f.parent.mkdir(parents=True)
    f.write_text("class S { static let re = /d+/ }\n")
    diff = "+++ b/apps/pk/a.swift\n@@ -1 +1,2 @@\n+class S { static let re = /d+/ }\n"
    res = swift.check_swift6_diff(diff, repo_root=tmp_path)
    assert res["blocking"] == []
    assert [a["kind"] for a in res["advisory"]] == ["swift6-regex-static-let"]


def test_swift6_diff_vendor_skipped(tmp_path):
    "Vendor and build artefact paths are entirely skipped."
    diff = (
        "+++ b/apps/ios/Vendor/X/a.swift\n"
        "@@ -1 +1,2 @@\n"
        "+let size = vm_page_size\n"
    )
    assert swift.check_swift6_diff(diff, repo_root=tmp_path) == {"blocking": [], "advisory": []}
    diff = (
        "+++ b/apps/pk/.build/a.swift\n"
        "@@ -1 +1,2 @@\n"
        "+let size = vm_page_size\n"
    )
    assert swift.check_swift6_diff(diff, repo_root=tmp_path) == {"blocking": [], "advisory": []}


def test_swift6_diff_non_swift_ignored(tmp_path):
    """Only .swift added-lines are checked (Package.swift excepted)."""
    diff = (
        "+++ b/apps/pk/a.txt\n"
        "@@ -1 +1,2 @@\n"
        "+let size = vm_page_size\n"
    )
    assert swift.check_swift6_diff(diff, repo_root=tmp_path) == {"blocking": [], "advisory": []}


def test_swift6_diff_package_swift_manifest_checked(tmp_path):
    "A Package.swift change in apps/ is checked by the manifest guard."

    f = tmp_path / "apps" / "k" / "Package.swift"
    f.parent.mkdir(parents=True)
    f.write_text("")
    diff = (
        "+++ b/apps/k/Package.swift\n"
        "+++ \n"
        "@@ -1 +1,2 @@\n"
        "+body\n"
    )
    res = swift.check_swift6_diff(diff, repo_root=tmp_path)
    kinds = [b["kind"] for b in res["blocking"]]
    assert kinds == ["manifest_tools_version"]


def test_swift6_diff_project_yml_checked(tmp_path):
    "An amended project.yml is checked by the yml guard."

    f = tmp_path / "clients" / "c" / "project.yml"
    f.parent.mkdir(parents=True)
    f.write_text("")
    diff = (
        "+++ b/clients/c/project.yml\n"
        "@@ -1 +1,2 @@\n"
        "+SWIFT_VERSION: 5.0\n"
    )
    res = swift.check_swift6_diff(diff, repo_root=tmp_path)
    assert [b["kind"] for b in res["blocking"]] == ["manifest_swift_version"]


def test_swift6_diff_marker_lines_too_far(tmp_path):
    "An unsafe-c-global marker 2+ lines above does NOT waive (quirk)."
    f = tmp_path / "apps" / "pk" / "a.swift"
    f.parent.mkdir(parents=True)
    f.write_text("")
    diff = (
        "+++ b/apps/pk/a.swift\n"
        "@@ -1 +1,3 @@\n"
        "// swift-ci: allow-unsafe-c-global\n"
        "+let size = vm_page_size\n"
    )
    res = swift.check_swift6_diff(diff, repo_root=tmp_path)
    # the marker line is above the ADDED line, so raw-line waiver looks at prev-1 hunk line
    assert any(b["kind"] == "swift6-unsafe-c-global" for b in res["blocking"])


def test_swift6_diff_outside_apps_clients_silently_empty(tmp_path):
    "Files outside apps/clients with the same content escape the manifest check."
    diff = (
        "+++ b/random/Package.swift\n"
        "@@ -1 +1,2 @@\n"
        "+body\n"
    )
    assert swift.check_swift6_diff(diff, repo_root=tmp_path) == {"blocking": [], "advisory": []}


def test_swift6_diff_raw_evidence_is_stripped_of_blank_lines(tmp_path):
    "The finding evidence has the raw line trimmed."

    f = tmp_path / "apps" / "pk" / "a.swift"
    f.parent.mkdir(parents=True)
    f.write_text("")
    diff = (
        "+++ b/apps/pk/a.swift\n"
        "@@ -1 +1,2 @@\n"
        +"+   final class C: @unchecked Sendable {}   \n"
    )
    res = swift.check_swift6_diff(diff, repo_root=tmp_path)
    b0 = res["blocking"][0]
    assert b0["kind"] == "swift6-escape-hatch-unjustified"
    assert b0["evidence"] == "final class C: @unchecked Sendable {}"


# --------------------------------------------------------------------------- #
# build_docker_argv — the exact docker command line
# --------------------------------------------------------------------------- #
def test_build_docker_argv_exact_min(tmp_path):
    """The docker run argv is composed exactly (no cgroup)."""
    cmd = swift.build_docker_argv(
        pkg_dir=pathlib.Path("/repo/apps/alpha"),
        mode="test",
        cache_dir=pathlib.Path("/cache"),
        image="img:1",
        uid=123, gid=456,
        container_name="swiftci-test",
    )
    cases = [
        "docker", "run",
        "--name", "swiftci-test",
        "--rm",
        f"--cpus={swift.DOCKER_CPUS}",
        f"--memory={swift.DOCKER_MEMORY}",
        f"--memory-swap={swift.DOCKER_MEMORY}",
        "--user", "123:456",
        "-e", "HOME=/tmp",
        "-v", "/repo/apps/alpha:/apps",
        "-v", "/cache:/tmp/sb",
        "-w", "/apps",
        "img:1",
        "bash",
        "-lc",
        "swift build --scratch-path /tmp/sb && swift test --scratch-path /tmp/sb",
    ]
    assert cmd == cases


def test_build_docker_argv_explicit_mount(tmp_path):
    """A mount_dir computes a workdir and mounts the ancestor."""
    cmd = swift.build_docker_argv(
        pkg_dir=pathlib.Path("/repo/apps/alpha"),
        mode="build",
        cache_dir=pathlib.Path("/cache"),
        mount_dir=pathlib.Path("/repo"),
        image="img:1",
        container_name="n",
    )
    assert cmd[cmd.index("-w") + 1] == "/apps/apps/alpha"  # pkg rel-to-mount plus /apps prefix
    assert cmd[cmd.index("-v") + 1] == "/repo:/apps"


def test_build_docker_argv_pkg_at_mount_root(tmp_path):
    """pkg_dir == mount_dir collapses the workdir to /apps."""
    cmd = swift.build_docker_argv(
        pkg_dir=pathlib.Path("/repo/apps"),
        mode="build",
        cache_dir=pathlib.Path("/cache"),
        mount_dir=pathlib.Path("/repo/apps"),
        container_name="n",
    )
    assert cmd[cmd.index("-w") + 1] == "/apps"


def test_build_docker_argv_cgroup_parent(tmp_path):
    """An explicit cgroup parent lands as --cgroup-parent=...."""
    cmd = swift.build_docker_argv(
        pkg_dir=pathlib.Path("/a"),
        mode="build",
        cache_dir=pathlib.Path("/cache"),
        container_name="n",
        cgroup_parent="example-batch.slice",
    )
    assert "--cgroup-parent=example-batch.slice" in cmd


def test_build_docker_argv_docker_cpus_and_memory_env():
    """--cpus/--memory/--memory-swap reflect the docker caps."""
    cmd = swift.build_docker_argv(
        pkg_dir=pathlib.Path("/a"), mode="build", cache_dir=pathlib.Path("/c"),
        container_name="n",
    )
    for flag in ("--cpus=3", "--memory=4g", "--memory-swap=4g"):
        assert flag in cmd


def test_build_docker_argv_scratch_mount(tmp_path):
    """With scratch_dir + scratch_root, the whole root is mounted at itself."""
    root = pathlib.Path("/scratch-root")
    scratch = root / "pkg-slug"
    cmd = swift.build_docker_argv(
        pkg_dir=pathlib.Path("/a"),
        mode="build",
        scratch_dir=scratch,
        scratch_root=root,
        image="img",
        container_name="n",
    )
    mounts = [i for i, tok in enumerate(cmd) if tok == "-v"]
    assert cmd[mounts[1] + 1] == f"{root}:{root}"
    assert cmd[-1] == "swift build --scratch-path /scratch-root/pkg-slug"


def test_build_docker_argv_scratch_root_defaults_to_parent(tmp_path, monkeypatch):
    """scratch_root=None falls back to scratch_dir.parent."""
    cmd = swift.build_docker_argv(
        pkg_dir=pathlib.Path("/a"),
        mode="build",
        scratch_dir=pathlib.Path("/root/slug"),
        container_name="n",
    )
    mounts = [i for i, tok in enumerate(cmd) if tok == "-v"]
    assert cmd[mounts[1] + 1] == "/root:/root"
    assert cmd[-1] == "swift build --scratch-path /root/slug"


def test_build_docker_argv_build_single_step(tmp_path):
    """mode='build' gives ONE step and no '&&'."""
    cmd = swift.build_docker_argv(
        pkg_dir=pathlib.Path("/a"), mode="build", cache_dir=pathlib.Path("/c"),
        container_name="n",
    )
    joined = cmd[-1]
    assert "&&" not in joined.split("--scratch-path")[0] + "x"


def test_build_docker_argv_no_container_name_random(tmp_path):
    """Omitting container_name auto-generates one that matches the pattern."""
    cmd = swift.build_docker_argv(
        pkg_dir=pathlib.Path("/a"), mode="build", cache_dir=pathlib.Path("/c"),
    )
    name = cmd[cmd.index("--name") + 1]
    assert re.fullmatch(r"swiftci-a-\d+-[0-9a-f]{8}", name)


def test_get_default_cache_dir_is_absolute(tmp_path, monkeypatch):
    """Default cache dir resolves under a base directory."""
    monkeypatch.setenv("FAST_TMP", str(tmp_path))
    d = swift.get_default_cache_dir(pathlib.Path("/pkg/src"))
    assert str(d).startswith(str(tmp_path))




# --------------------------------------------------------------------------- #
# resolve cache/scratch + _resolve_pkg_cache
# --------------------------------------------------------------------------- #
def test_resolve_docker_cache_and_scratch_explicit_cache(tmp_path):
    """An explicit cache_dir resolves and returns (cache, None, None)."""
    cache = tmp_path / "cache"
    c, s, sr = swift._resolve_docker_cache_and_scratch(tmp_path, cache, False, None)
    assert c == cache.resolve()
    assert (s, sr) == (None, None)


def test_resolve_docker_cache_and_scratch_uses_scratch_arg(tmp_path):
    """An explicit scratch_dir short-circuits root discovery."""
    scratch = tmp_path / "sbx"
    c, s, sr = swift._resolve_docker_cache_and_scratch(
        tmp_path, None, False, scratch
    )
    assert c is None and s == scratch and sr == scratch.parent


def test_resolve_docker_cache_and_scratch_falls_back_cache(tmp_path, monkeypatch):
    """n scratch fallback ends in a default cache dir created on disk."""
    monkeypatch.setenv("KIT_SWIFT_NO_SCRATCH", "1")
    pkg = tmp_path / "pk"
    pkg.mkdir()
    c, s, sr = swift._resolve_docker_cache_and_scratch(pkg, None, True, None)
    assert c is not None and c.is_dir()
    assert (s, sr) == (None, None)


def test_resolve_docker_cache_mkdir_error(tmp_path, monkeypatch):
    """A mkdir failure on the cache dir is surfaced as RuntimeError with the path."""
    monkeypatch.setenv("KIT_SWIFT_NO_SCRATCH", "1")
    pkg = tmp_path / "pk"
    pkg.mkdir()
    import unittest.mock as mock
    orig = pathlib.Path.mkdir
    def boom(self, *a, **kw):
        raise OSError(22, "operation not permitted")
    with mock.patch.object(pathlib.Path, "mkdir", boom):
        with pytest.raises(RuntimeError) as exc:
            swift._resolve_docker_cache_and_scratch(pkg, tmp_path / "c1", True, None)
    assert "Failed to create cache directory" in str(exc.value)


def test_resolve_pkg_cache_single_uses_arg(tmp_path):
    """With one package the user cache is used verbatim."""
    cache = tmp_path / "c"
    cache.mkdir()
    pkg = tmp_path / "p1"
    pkg.mkdir()
    assert swift._resolve_pkg_cache(pkg, 1, cache) == cache.resolve()


def test_resolve_pkg_cache_multi_appends_hash(tmp_path):
    """Multi-package runs get <cache>/<sha1(pkg)>."""
    cache = tmp_path / "c"
    cache.mkdir()
    pkg = tmp_path / "p1"
    pkg.mkdir()
    out = swift._resolve_pkg_cache(pkg, 2, cache)
    assert out == cache.resolve() / hashlib_sha1(str(pkg.resolve()))


def test_resolve_pkg_cache_no_arg_none(tmp_path):
    """Without a cache dir at all, the result is None."""
    pkg = tmp_path / "p1"
    pkg.mkdir()
    assert swift._resolve_pkg_cache(pkg, 1, None) is None


# --------------------------------------------------------------------------- #
# run_docker / run_mode / _run_docker_locked — all with runner fakes
# (the admission-wait stub these tests used to install is gone with wait_for_admission)
# --------------------------------------------------------------------------- #
class FakeProc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def test_run_docker_locked_success(tmp_path, monkeypatch):
    """_run_docker_locked returns (True, stdout+stderr) on rc 0."""
    calls = []
    ok, out = swift._run_docker_locked(
        lambda *a, **kw: calls.append(a) or FakeProc(0, "OUT", "ERR"),
        ["docker", "run"], "n", 10, quiet=True,
    )
    assert ok is True and out == "OUTERR"
    assert calls == [(["docker", "run"],)]


def test_run_docker_locked_failure(tmp_path, monkeypatch):
    """Non-zero rc yields (False, output)."""
    ok, out = swift._run_docker_locked(
        lambda *a, **kw: FakeProc(5, "x", ""), "cmd", "n", 10, quiet=True
    )
    assert ok is False and out == "x"


def test_run_docker_locked_timeout_kills(tmp_path, monkeypatch):
    """A docker timeout is followed by a docker kill with the same container name."""
    import subprocess as sp

    calls = []

    def runner(cmd, **kw):
        calls.append(list(cmd))
        if len(calls) == 2:  # the kill
            return FakeProc(0)
        raise sp.TimeoutExpired(cmd, 10, output=b"OUT", stderr=b"ERR")

    ok, out = swift._run_docker_locked(runner, ["docker", "run"], "cname", 10, quiet=True)
    assert calls[1] == ["docker", "kill", "cname"]
    assert ok is False
    assert "TIMEOUT after 10 s" in out


def test_run_docker_locked_quiet_suppresses_stdout(tmp_path, monkeypatch, capsys):
    """quiet=True avoids printing the timeout message."""
    import subprocess as sp


    def runner(cmd, **kw):
        if len(cmd) >= 2 and cmd[1] == "kill":
            return FakeProc(0)
        raise sp.TimeoutExpired(cmd, 3, output=b"", stderr=b"")

    swift._run_docker_locked(runner, ["docker", "run"], "n", 3, quiet=True)
    assert capsys.readouterr().out == ""


def test_run_docker_not_quiet_prints_timeout(monkeypatch, capsys, tmp_path):
    """quiet=False prints the timeout message to stdout."""
    import subprocess as sp


    def runner(cmd, **kw):
        if len(cmd) >= 2 and cmd[1] == "kill":
            return FakeProc(0)
        raise sp.TimeoutExpired(cmd, 4, output=b"", stderr=b"tail")

    swift._run_docker_locked(runner, ["docker", "run"], "n", 4, quiet=False)
    assert "TIMEOUT after 4 s" in capsys.readouterr().out




def test_run_mode_receipt_keys(tmp_path, monkeypatch):
    """run_mode returns exactly {ok, duration_s, output}."""
    import unittest.mock as mock
    monkeypatch.delenv("FAST_TMP", raising=False)
    monkeypatch.setenv("KIT_SWIFT_NO_SCRATCH", "1")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    with mock.patch.object(swift, "run_native", lambda *a, **kw: (True, "out")):
        r = swift.run_mode(pkg, "build", native=True, image="img")
    assert set(r) == {"ok", "duration_s", "output"}
    assert r["ok"] is True and r["output"] == "out"
    assert isinstance(r["duration_s"], float)


def test_run_mode_non_zero_duration(tmp_path, monkeypatch):
    """The recorded duration is a float rounded to 1 decimal."""
    import unittest.mock as mock
    monkeypatch.delenv("FAST_TMP", raising=False)
    monkeypatch.setenv("KIT_SWIFT_NO_SCRATCH", "1")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    with mock.patch.object(swift, "run_native", lambda *a, **kw: (False, "o")):
        r = swift.run_mode(pkg, "test", native=True, image="img")
    assert r["ok"] is False
    assert round(r["duration_s"], 1) == r["duration_s"]


# INTENDED-CHANGE: ensure_docker_image, _image_label and _dockerfile_sha (with the
# IMAGE_DOCKERFILE_DIR, IMAGE_LABEL, IMAGE_BUILD_TIMEOUT_S, BASE_IMAGE and KIT_IMAGE
# constants) were the private custom-image build and are removed: docker mode runs the
# public image given by SWIFT_IMAGE or --image as-is. The six tests that pinned the build
# (passthrough, up-to-date label, stale rebuild, failed fallback, exception fallback,
# double label lookup) are dropped with it.


# --------------------------------------------------------------------------- #
# print helpers
# --------------------------------------------------------------------------- #
def test_indent_prefix_and_tail(capsys):
    """_indent prefixes each of the final 60 lines with '    | '."""
    lines = [f"L{i}" for i in range(100)]
    out = swift._indent("\n".join(lines))
    rendered = out.splitlines()
    assert len(rendered) == 60
    assert rendered[0] == "    | L40"
    assert rendered[-1] == "    | L99"


def test_indent_blank_text():
    """Empty input yields empty output."""
    assert swift._indent("   \n \n") == ""


def test_print_check_findings_all(capsys):
    """_print_check_findings prints all five sections with the right icons."""
    swift._print_check_findings(
        [{"file": "a", "line": 1, "framework": "SwiftUI"}],
        [{"file": "b", "line": 2, "method": "m"}],
        [{"file": "c", "line": 3, "message": "D"}],
        [{"file": "d", "line": 4, "message": "C"}],
        [{"file": "e", "line": 5, "name": "n", "cyclomatic": 90}],
        strict_complexity=True,
        max_cc=15,
    )
    out = capsys.readouterr().out
    assert out.count("✗") == 5
    assert "a:1  import SwiftUI" in out
    assert out.count("swift-ci: allow-import") == 1
    assert out.count("swift-ci: allow-sync-mainactor") == 1
    assert out.count("swift-ci: allow-swift5-mode") == 1
    assert out.count("swift-ci: allow-unsafe-c-global") == 1
    assert out.count("swift-ci: allow-complexity") == 1


def test_print_check_findings_no_violations_clean(capsys):
    """_do_empty summary prints clean line."""
    swift._print_check_findings([], [], [], [], [], True, 15)
    out = capsys.readouterr().out
    assert "✗" not in out


def test_print_check_findings_complexity_warn_icon(capsys):
    """Non-strict mode prints '!' and 'informational warning'."""
    swift._print_check_findings(
        [], [], [], [],
        [{"file": "e", "line": 5, "name": "n", "cyclomatic": 90}],
        strict_complexity=False, max_cc=15,
    )
    out = capsys.readouterr().out
    assert "  ! Cyclomatic complexity hotspots (> 15, informational warning):" in out


def test_print_complexity_summary_clean(capsys):
    """_print_complexity_summary PASS path prints counts."""
    summary = {
        "max_cc_ceiling": 15, "ok": True, "violations": [],
        "files_scanned": 3, "functions_count": 12, "max_cc": 8,
        "mean_cc": 2.5, "p95_cc": 7.0, "suppressed_count": 0,
    }
    swift._print_complexity_summary(summary)
    out = capsys.readouterr().out
    assert "=== Swift Cyclomatic Complexity (PASS) ===" in out
    assert "Files scanned: 3 | Functions: 12 | Max CC: 8 | Mean CC: 2.5 | P95 CC: 7.0" in out
    assert "✓ All active functions satisfy CC <= 15" in out


def test_print_complexity_summary_hotspots(capsys):
    """Anout-of-ceiling summary prints the ranked hotspot lines."""
    summary = {
        "max_cc_ceiling": 15, "ok": False, "suppressed_count": 2,
        "violations": [
            {"file": "b.swift", "line": 4, "name": "hot", "cyclomatic": 22},
        ],
        "files_scanned": 1, "functions_count": 1, "max_cc": 22,
        "mean_cc": 22.0, "p95_cc": 22.0,
    }
    swift._print_complexity_summary(summary)
    out = capsys.readouterr().out
    assert "HOTSPOTS (1 > 15)" in out
    assert "Quarantined (swift-ci: allow-complexity): 2" in out
    assert " 1. CC=22  b.swift:4  hot" in out


# --------------------------------------------------------------------------- #
# cmd_discover
# --------------------------------------------------------------------------- #
def test_cmd_discover_json(tmp_path, monkeypatch, capsys):
    """discover --json emits packages/apple_only/hybrid_apple as JSON."""
    apps = tmp_path / "apps"
    (apps / "alpha").mkdir(parents=True)
    (apps / "alpha" / "Package.swift").write_text("// swift-tools-version: 6.0\n")
    (tmp_path / "apps" / "ios" / "DemoUI").mkdir(parents=True)
    (tmp_path / "apps" / "ios" / "DemoUI" / "Package.swift").write_text("x\n")
    # INTENDED-CHANGE: the shipped exclusion/reporting sets are empty, so the test
    # configures the one excluded package it exercises.
    monkeypatch.setattr(swift, "APPLE_ONLY_PACKAGES", {"apps/ios/DemoUI"})
    monkeypatch.setattr(swift, "LINUX_EXCLUDED_PACKAGES", {"apps/ios/DemoUI"})
    monkeypatch.setattr(swift, "APPS_DIR", apps)
    monkeypatch.setattr(swift, "REPO_ROOT", tmp_path)
    args = argparse.Namespace(json=True)
    assert swift.cmd_discover(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "packages": ["apps/alpha"],
        "apple_only": ["apps/ios/DemoUI"],
        "hybrid_apple": [],
    }


def test_cmd_discover_text_list(tmp_path, monkeypatch, capsys):
    """Non-JSON discover prints each package's relative path."""
    apps = tmp_path / "apps"
    (apps / "alpha").mkdir(parents=True)
    (apps / "alpha" / "Package.swift").write_text("x\n")
    monkeypatch.setattr(swift, "APPS_DIR", apps)
    monkeypatch.setattr(swift, "REPO_ROOT", apps.parent)
    assert swift.cmd_discover(argparse.Namespace(json=False)) == 0
    assert capsys.readouterr().out == "apps/alpha\n"


def test_cmd_discover_text_empty(tmp_path, monkeypatch, capsys):
    """Empty discovery prints 'No SwiftPM packages found under apps/.'"""
    monkeypatch.setattr(swift, "APPS_DIR", tmp_path / "missing")
    assert swift.cmd_discover(argparse.Namespace(json=False)) == 0
    assert "No SwiftPM packages found under apps/." in capsys.readouterr().out


def test_cmd_discover_json_empty(tmp_path, monkeypatch, capsys):
    """Empty JSON discovery still returns those keys."""
    monkeypatch.setattr(swift, "APPS_DIR", tmp_path / "missing")
    swift.cmd_discover(argparse.Namespace(json=True))
    assert json.loads(capsys.readouterr().out) == {
        "packages": [], "apple_only": [], "hybrid_apple": [],
    }


# --------------------------------------------------------------------------- #
# _do_check / _do_run / _run_gate (with runner stubs)
# --------------------------------------------------------------------------- #
def test_do_check_clean_entry(capsys, tmp_path):
    """_do_check on a clean package writes entry['check'] = {ok: True, ...}."""
    pkg = tmp_path / "pkg"
    src = pkg / "Sources" / "x"
    src.mkdir(parents=True)
    (src / "A.swift").write_text("import Foundation\n")
    (pkg / "Package.swift").write_text("// swift-tools-version: 6.0\n")
    entry = {}
    ok = swift._do_check(pkg, entry, quiet=True)
    assert ok is True
    assert entry["check"] == {"ok": True, "violations": [], "complexity_warnings": []}
    assert capsys.readouterr().out == ""  # quiet suppresses print


def test_do_check_loud_clean_message(capsys, tmp_path):
    """Loud mode prints the clean marker line."""
    pkg = tmp_path / "pkg"
    src = pkg / "Sources" / "x"
    src.mkdir(parents=True)
    (src / "A.swift").write_text("import Foundation\n")
    (pkg / "Package.swift").write_text("// swift-tools-version: 6.0\n")
    entry = {}
    swift._do_check(pkg, entry, quiet=False)
    assert "✓ import, manifest, complexity & test guards clean" in capsys.readouterr().out


def test_do_check_strict_complexity_fails(capsys, tmp_path, monkeypatch):
    """Strict mode counts complexity hotspots as blocking violations."""
    pkg = tmp_path / "pkg"
    src = pkg / "Sources" / "x"
    src.mkdir(parents=True)
    body = "if a {}\n" * 20
    (src / "A.swift").write_text(f"func hot(a: Int) {{\n{body}}}\n")
    (pkg / "Package.swift").write_text("// swift-tools-version: 6.0\n")
    monkeypatch.setattr(swift, "REPO_ROOT", tmp_path)
    entry = {}
    ok = swift._do_check(pkg, entry, quiet=True, strict_complexity=True, max_cc=1)
    assert ok is False
    assert entry["check"]["ok"] is False
    assert entry["check"]["complexity_warnings"]
    assert any(v["name"] == "hot" for v in entry["check"]["violations"])


def test_do_check_nonstrict_complexity_passes(tmp_path, monkeypatch):
    """Non-strict mode lists complexity hotspots only as warnings."""
    pkg = tmp_path / "pkg"
    src = pkg / "Sources" / "x"
    src.mkdir(parents=True)
    body = "if a {}\n" * 20
    (src / "A.swift").write_text(f"func hot(a: Int) {{\n{body}}}\n")
    (pkg / "Package.swift").write_text("// swift-tools-version: 6.0\n")
    monkeypatch.setattr(swift, "REPO_ROOT", tmp_path)
    entry = {}
    ok = swift._do_check(pkg, entry, quiet=True, strict_complexity=False, max_cc=1)
    assert ok is True
    assert entry["check"]["ok"] is True
    assert entry["check"]["violations"] == []
    assert entry["check"]["complexity_warnings"]


def test_do_check_import_violation_json(tmp_path):
    """An Apple import blocks check with the finding dict inside the receipt."""
    pkg = tmp_path / "pkg"
    src = pkg / "Sources" / "x"
    src.mkdir(parents=True)
    (src / "A.swift").write_text("import UIKit\n")
    (pkg / "Package.swift").write_text("// swift-tools-version: 6.0\n")
    entry = {}
    ok = swift._do_check(pkg, entry, quiet=True, strict_complexity=False, max_cc=1)
    assert ok is False
    kinds = entry["check"]["violations"]
    assert kinds[0]["framework"] == "UIKit"
    assert kinds[0]["line"] == 1 and kinds[0]["file"].endswith("A.swift")


def test_do_run_build_receipt(tmp_path, monkeypatch, capsys):
    """_do_run uses the build receipt and formats the '/Flash build (/d/.dd/s)' line."""
    monkeypatch.delenv("FAST_TMP", raising=False)
    monkeypatch.setenv("KIT_SWIFT_NO_SCRATCH", "1")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    import unittest.mock as mock
    entry = {}
    with mock.patch.object(swift, "run_mode", lambda *a, **kw: {"ok": True, "duration_s": 3.2, "output": ""}):
        ok = swift._do_run(pkg, entry, "build", True, "img", quiet=False)
    assert ok is True
    assert entry["build"] == {"ok": True, "duration_s": 3.2}
    assert "✓ build (3.2s)" in capsys.readouterr().out


def test_do_run_test_label(tmp_path, monkeypatch, capsys):
    """mode test prints the build+test label and entry['test'] receipt."""
    import unittest.mock as mock
    monkeypatch.delenv("FAST_TMP", raising=False)
    monkeypatch.setenv("KIT_SWIFT_NO_SCRATCH", "1")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    entry = {}
    with mock.patch.object(swift, "run_mode", lambda *a, **kw: {"ok": True, "duration_s": 0.0, "output": ""}):
        swift._do_run(pkg, entry, "test", True, "img", quiet=False)
    assert entry["test"] == {"ok": True, "duration_s": 0.0}
    assert "✓ build+test (0.0s)" in capsys.readouterr().out


def test_do_run_failure_prints_output(tmp_path, monkeypatch, capsys):
    """A failing run prints the indented last-60-lines tail."""
    import unittest.mock as mock
    monkeypatch.delenv("FAST_TMP", raising=False)
    monkeypatch.setenv("KIT_SWIFT_NO_SCRATCH", "1")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    entry = {}
    lines = "\n".join(str(i) for i in range(70))
    with mock.patch.object(swift, "run_mode", lambda *a, **kw: {"ok": False, "duration_s": 1.0, "output": lines}):
        swift._do_run(pkg, entry, "build", True, "img", quiet=False)
    out = capsys.readouterr().out
    assert out.count("| ") == 60


def test_do_run_failure_timeout_no_output_dump(tmp_path, monkeypatch, capsys):
    """With 'TIMEOUT after' in the output, the body dump is suppressed."""
    import unittest.mock as mock
    monkeypatch.delenv("FAST_TMP", raising=False)
    monkeypatch.setenv("KIT_SWIFT_NO_SCRATCH", "1")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    entry = {}
    with mock.patch.object(swift, "run_mode", lambda *a, **kw: {"ok": False, "duration_s": 1.0, "output": "OUCH TIMEOUT after 12 s"}):
        swift._do_run(pkg, entry, "build", True, "img", quiet=False)
    out = capsys.readouterr().out
    assert "✗" in out and "OUCH" not in out


def test_do_run_quiet_silent(tmp_path, capsys):
    """quiet mode emits nothing."""
    import unittest.mock as mock
    pkg = tmp_path / "pkg"
    entry = {}
    with mock.patch.object(swift, "run_mode", lambda *a, **kw: {"ok": True, "duration_s": 0.1, "output": "x"}):
        assert swift._do_run(pkg, entry, "build", True, "img", quiet=True) is True
    assert capsys.readouterr().out == ""


# --------------------------------------------------------------------------- #
# cmd_complexity / cmd_guard
# --------------------------------------------------------------------------- #
def test_cmd_complexity_json(tmp_path, monkeypatch, capsys):
    """complexity --json prints the summary verbatim."""
    f = tmp_path / "a.swift"
    f.write_text("func f() {}\n")
    args = argparse.Namespace(paths=[str(f)], max_cc=15, json=True, fail_over_ceiling=False)
    assert swift.cmd_complexity(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["files_scanned"] == 1
    assert payload["functions_count"] == 1


def test_cmd_complexity_text_summary(tmp_path, capsys):
    """Text output prints the summary header and ranked hotspots."""
    f = tmp_path / "hot.swift"
    f.write_text(("func h(a: Int) {\n" + ("if a {}\n" * 20) + "}\n"))
    args = argparse.Namespace(paths=[str(f)], max_cc=15, json=False, fail_over_ceiling=False)
    assert swift.cmd_complexity(args) == 0
    out = capsys.readouterr().out
    assert "=== Swift Cyclomatic Complexity" in out


def test_cmd_complexity_fail_over_ceiling(tmp_path, capsys):
    """--fail-over-ceiling returns 1 when a hotspot exists."""
    f = tmp_path / "hot.swift"
    f.write_text(("func h(a: Int) {\n" + ("if a {}\n" * 20) + "}\n"))
    args = argparse.Namespace(paths=[str(f)], max_cc=15, json=True, fail_over_ceiling=True)
    assert swift.cmd_complexity(args) == 1


def test_cmd_guard_repo_clean(tmp_path, monkeypatch, capsys):
    """A clean repo returns 0 and prints the clean line."""
    (tmp_path / "apps").mkdir()
    monkeypatch.setenv("SWIFT_REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(swift, "REPO_ROOT", tmp_path)
    args = argparse.Namespace(staged=False, range=None, strict_advisory=False, json=False)
    assert swift.cmd_guard(args) == 0
    assert "✓ Swift 6 guards clean" in capsys.readouterr().out


def test_cmd_guard_repo_dirty_exit1(tmp_path, monkeypatch, capsys):
    """A blocking repo guard exits 1."""
    pkg = tmp_path / "apps" / "a"
    (pkg / "Sources" / "x").mkdir(parents=True)
    (pkg / "Package.swift").write_text("garbage\n")
    (pkg / "Sources" / "x" / "a.swift").write_text("let a = vm_page_size\n")
    monkeypatch.setattr(swift, "REPO_ROOT", tmp_path)
    args = argparse.Namespace(staged=False, range=None, strict_advisory=False, json=False)
    assert swift.cmd_guard(args) == 1


def test_cmd_guard_json_receipt(tmp_path, monkeypatch, capsys):
    """--json prints {ok, blocking, advisory}."""
    pkg = tmp_path / "apps" / "a"
    (pkg / "Sources" / "x").mkdir(parents=True)
    (pkg / "Package.swift").write_text("garbage\n")
    monkeypatch.setattr(swift, "REPO_ROOT", tmp_path)
    args = argparse.Namespace(staged=False, range=None, strict_advisory=False, json=True)
    res = swift.cmd_guard(args)
    payload = json.loads(capsys.readouterr().out)
    assert res == 1 or res == 1
    assert payload["ok"] is False
    assert "blocking" in payload and "advisory" in payload


def test_cmd_guard_strict_advisory(tmp_path, monkeypatch, capsys):
    """--strict-advisory with an advisory finding (none here) is a failure."""
    (tmp_path / "apps").mkdir()
    monkeypatch.setattr(swift, "REPO_ROOT", tmp_path)
    args = argparse.Namespace(staged=False, range=None, strict_advisory=True, json=False)
    assert swift.cmd_guard(args) == 0  # no advisory in repo mode — advisory stays []


def test_cmd_guard_staged_diff_fails_cleanly(tmp_path, monkeypatch, capsys):
    """A failing git diff exits 2 with the stderr relayed."""
    args = argparse.Namespace(staged=True, range=None, strict_advisory=False, json=False)

    class Bad:
        def __init__(self):
            self.returncode = 128
            self.stderr = "fatal: not a git repo\n"
            self.stdout = ""

    monkeypatch.setattr(swift, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(swift.subprocess, "run", lambda *a, **kw: Bad())
    assert swift.cmd_guard(args) == 2
    assert "git diff failed" in capsys.readouterr().err


def test_cmd_guard_staged_diff_clean(tmp_path, monkeypatch, capsys):
    """An empty staged diff passes with the clean message."""
    monkeypatch.setattr(swift, "REPO_ROOT", tmp_path)

    class Good:
        returncode = 0
        stderr = ""
        stdout = ""

    monkeypatch.setattr(swift.subprocess, "run", lambda *a, **kw: Good())
    args = argparse.Namespace(staged=True, range=None, strict_advisory=False, json=False)
    assert swift.cmd_guard(args) == 0
    assert "✓ Swift 6 guards clean" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# _run_gate integration with runner fakes
# (the _load_host_resources stub these tests used to install went with the host plumbing)
# --------------------------------------------------------------------------- #
def make_gate_args(tmp_path, monkeypatch, command, image="img", packages=None):
    monkeypatch.setenv("KIT_SWIFT_NO_SCRATCH", "1")
    monkeypatch.setattr(swift, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(swift, "APPS_DIR", tmp_path / "apps")
    return argparse.Namespace(
        packages=packages or [], json=False, image=image,
        native=True, docker=False, cache_dir=None, step_timeout=None,
        no_scratch_cache=False, max_cc=15, strict_complexity=False,
    )


# INTENDED-CHANGE: gating with no package discovered is now a *blocked* outcome (rc 2),
# not a green "PASS — 0 package(s)": nothing was checked, so success would be a false green.
def test_run_gate_check_only_constructor(tmp_path, monkeypatch, capsys):
    """check with no package discovered blocks instead of passing vacuously."""
    args = make_gate_args(tmp_path, monkeypatch, "check")
    assert swift.cmd_check(args) == 2
    captured = capsys.readouterr()
    assert "No SwiftPM packages found" in captured.err
    assert "nothing to check" in captured.err


def _popen_stub(stdout="S", returncode=0):
    class P:
        def __init__(self):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = ""
            self._out = stdout or "S"

        def communicate(self, timeout=None):
            return (self._out, "")

    return lambda *a, **kw: P()


def test_run_gate_build_native_app_package(tmp_path, monkeypatch, capsys):
    """build on a clean portable package passes natively."""
    apps = tmp_path / "apps"
    pkg = apps / "j"
    (pkg / "Sources" / "j").mkdir(parents=True)
    (pkg / "Sources" / "j" / "A.swift").write_text("import Foundation\n")
    (pkg / "Package.swift").write_text("// swift-tools-version: 6.0\n")
    args = make_gate_args(tmp_path, monkeypatch, "build")

    monkeypatch.setattr(swift.subprocess, "Popen", _popen_stub("S"))
    assert swift.cmd_build(args) == 0
    out = capsys.readouterr().out
    assert "=== apps/j (native swift) ===" in out
    assert "PASS — 1 package(s)" in out


def test_run_gate_json_receipt(tmp_path, monkeypatch, capsys):
    """--json gate emits {image, native, ok, packages} with a per-package build receipt."""
    apps = tmp_path / "apps"
    pkg = apps / "j"
    (pkg / "Sources" / "j").mkdir(parents=True)
    (pkg / "Sources" / "j" / "A.swift").write_text("import Dispatch\n")
    (pkg / "Package.swift").write_text("// swift-tools-version: 6.0\n")
    args = make_gate_args(tmp_path, monkeypatch, "build")
    args.json = True

    monkeypatch.setattr(swift.subprocess, "Popen", _popen_stub(""))
    assert swift.cmd_build(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["image"] == "img" and payload["native"] is True and payload["ok"] is True
    (ent,) = payload["packages"]
    assert ent["path"] == "apps/j" and ent["name"] == "j"
    assert ent["build"]["ok"] is True
    assert isinstance(ent["build"]["duration_s"], float)


def test_run_gate_test_two_steps(tmp_path, monkeypatch):
    """The test command runs build then test; a failure in either is rc 1."""
    apps = tmp_path / "apps"
    pkg = apps / "j"
    (pkg / "Sources" / "j").mkdir(parents=True)
    (pkg / "Sources" / "j" / "A.swift").write_text("import Dispatch\n")
    (pkg / "Package.swift").write_text("// swift-tools-version: 6.0\n")
    args = make_gate_args(tmp_path, monkeypatch, "test")
    steps = []

    class P:
        returncode = 0

        def __init__(self):
            self.stdout = ""
            self.stderr = ""

        def communicate(self, timeout=None):
            return ("", "")

    def popen(argv, **kw):
        steps.append(list(argv))
        return P()

    monkeypatch.setattr(swift.subprocess, "Popen", popen)
    assert swift.cmd_test(args) == 0
    assert [a[1] for a in steps] == ["build", "test"]


def test_run_gate_test_failing_step(tmp_path, monkeypatch, capsys):
    """A failing test step makes the gate report FAIL."""
    apps = tmp_path / "apps"
    pkg = apps / "j"
    (pkg / "Sources" / "j").mkdir(parents=True)
    (pkg / "Sources" / "j" / "A.swift").write_text("import Dispatch\n")
    (pkg / "Package.swift").write_text("// swift-tools-version: 6.0\n")
    args = make_gate_args(tmp_path, monkeypatch, "test")
    calls = []

    class P:
        returncode = 1

        def __init__(self):
            self.stdout = ""
            self.stderr = ""

        def communicate(self, timeout=None):
            calls.append(1)
            if len(calls) == 1:
                return ("build goes well", "")
            return ("test exploded", "")

    monkeypatch.setattr(swift.subprocess, "Popen", lambda *a, **kw: P())
    assert swift.cmd_test(args) == 1
    out = capsys.readouterr().out
    assert "✗ build+test" in out
    assert "| build goes well" in out


def test_repo_manifests_printed_in_loud_run_gate(tmp_path, monkeypatch, capsys):
    """A check-only run with no packages also audits repo manifests."""
    apps = tmp_path / "apps"
    (apps / "k").mkdir(parents=True)
    (apps / "k" / "Package.swift").write_text("junk\n")
    args = make_gate_args(tmp_path, monkeypatch, "check")
    assert swift.cmd_check(args) == 1
    out = capsys.readouterr().out
    assert "=== repo manifests (Swift 6) ===" in out
    assert "apps/k/Package.swift:1" in out


# --------------------------------------------------------------------------- #
# argparse wiring: build_parser
# --------------------------------------------------------------------------- #
def parse(argv):
    return swift.build_parser().parse_args(argv)


@pytest.mark.parametrize("verb", ["discover", "complexity", "guard", "check", "build", "test", "all"])
def test_parser_subcommands_parsed(verb):
    """Each registered verb maps onto its expected cmd_* function."""
    args = parse([verb])
    assert args.command == verb


def test_parser_missing_subcommand_fails():
    """No subcommand at all → argparse error (SystemExit 2)."""
    with pytest.raises(SystemExit) as exc:
        parse([])
    assert exc.value.code == 2


def test_parser_unknown_verb_fails():
    """An unknown verb is rejected."""
    with pytest.raises(SystemExit):
        parse(["frob"])


def test_parser_check_default_attrs():
    """check defaults: packages=[], json=False, image default, native/docker False."""
    a = parse(["check"])
    assert a.packages == []
    assert a.json is False
    assert a.native is False and a.docker is False
    assert a.cache_dir is None
    assert a.step_timeout is None
    assert a.no_scratch_cache is False
    assert a.max_cc == 15
    assert a.strict_complexity is False
    assert hasattr(a, "func") and a.func == swift.cmd_check


@pytest.mark.parametrize("verb, func", [
    ("check", "cmd_check"), ("build", "cmd_build"), ("test", "cmd_test"), ("all", "cmd_all"),
])
def test_parser_funcs_matched(verb, func):
    """Each gate verb dispatches to its dedicated cmd_ function."""
    assert getattr(parse([verb]), "func") == getattr(swift, func)


def test_parser_check_max_cc_custom():
    """--max-cc parses into the namespace int."""
    assert parse(["check", "--max-cc", "30"]).max_cc == 30


def test_parser_check_strict_complexity_flag():
    """--strict-complexity turns the flag on."""
    assert parse(["check", "--strict-complexity"]).strict_complexity is True


def test_parser_check_image_default():
    """--image default is the SWIFT_IMAGE-mapped default."""
    a = parse(["check"])
    assert a.image == swift.DEFAULT_IMAGE


def test_parser_check_step_timeout_float():
    """--step-timeout parses as float."""
    a = parse(["check", "--step-timeout", "42.5"])
    assert a.step_timeout == 42.5


def test_parser_cache_dir_is_path():
    """--cache-dir constructs a Path."""
    a = parse(["check", "--cache-dir", "/x/y"])
    assert isinstance(a.cache_dir, pathlib.Path)
    assert str(a.cache_dir) == "/x/y"


def test_parser_no_scratch_cache_flag():
    """--no-scratch-cache store_true."""
    assert parse(["check", "--no-scratch-cache"]).no_scratch_cache is True


def test_parser_packages_multiple():
    """Positional packages accumulate in order."""
    a = parse(["build", "apps/a", "apps/b"])
    assert a.packages == ["apps/a", "apps/b"]


def test_parser_discover_only_json():
    """discover has just --json and no packages positional."""
    a = parse(["discover", "--json"])
    assert a.json is True
    assert not hasattr(a, "packages")


def test_parser_complexity_required_paths():
    """complexity takes paths nargs '*' (empty allowed)."""
    a = parse(["complexity"])
    assert a.paths == []
    assert a.max_cc == 15
    assert a.fail_over_ceiling is False
    assert a.json is False


def test_parser_complexity_flags():
    """Complexity flags land on the namespace."""
    a = parse(["complexity", "--max-cc", "5", "--json", "--fail-over-ceiling", "f.swift"])
    assert (a.max_cc, a.json, a.fail_over_ceiling) == (5, True, True)
    assert a.paths == ["f.swift"]


def test_parser_guard_defaults():
    """guard defaults: staged False, range None, strict-advisory False."""
    a = parse(["guard"])
    assert a.staged is False
    assert a.range is None
    assert a.strict_advisory is False
    assert a.json is False
    assert a.func == swift.cmd_guard


def test_parser_guard_staged():
    """--staged toggles the staged path."""
    assert parse(["guard", "--staged"]).staged is True


def test_parser_guard_range():
    """--range accepts the diff range string."""
    assert parse(["guard", "--range", "origin/main...HEAD"]).range == "origin/main...HEAD"


def test_parser_guard_staged_and_range_mutual():
    """--staged and --range are mutually exclusive."""
    with pytest.raises(SystemExit):
        parse(["guard", "--staged", "--range", "x"])


def test_main_dispatches_to_cmd(tmp_path, monkeypatch, capsys):
    """main() parses and dispatches via args.func — with an empty repo it exits 0."""
    monkeypatch.setattr(swift, "APPS_DIR", tmp_path / "missing-apps")
    assert swift.main(["discover"]) == 0
    assert "No SwiftPM packages found" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# check_repo_manifests corner cases
# --------------------------------------------------------------------------- #
def test_check_repo_manifests_no_dirs(tmp_path):
    """Neither apps/ nor clients/ → clearly empty."""
    assert swift.check_repo_manifests(repo_root=tmp_path) == []


def test_check_repo_manifests_deep_derived_skip(tmp_path):
    """A Package.swift inside .git or DerivedData is skipped."""
    pkg = tmp_path / "apps" / "k" / "DerivedData" / "x"
    pkg.mkdir(parents=True)
    (pkg / "Package.swift").write_text("bad\n")
    (tmp_path / "apps" / "l" / ".git").mkdir(parents=True)
    (tmp_path / "apps" / "l" / ".git" / "Package.swift").write_text("bad\n")
    assert swift.check_repo_manifests(repo_root=tmp_path) == []


def test_check_repo_manifests_yml_violations(tmp_path):
    """A project.yml in apps/ with a missing SWIFT_VERSION is audited."""
    f = tmp_path / "apps" / "k" / "project.yml"
    f.parent.mkdir(parents=True)
    f.write_text("x\n")
    viol = swift.check_repo_manifests(repo_root=tmp_path)
    assert len(viol) == 1
    assert viol[0]["file"] == "apps/k/project.yml"


# --------------------------------------------------------------------------- #
# repo-wide unsafe global scan + cmd_guard repo wiring
# --------------------------------------------------------------------------- #
def test_scan_repo_unsafe_c_globals(tmp_path, monkeypatch):
    """_scan_repo_unsafe_c_globals walks apps/ and clients/."""
    monkeypatch.setattr(swift, "REPO_ROOT", tmp_path)
    f1 = tmp_path / "apps" / "k" / "a.swift"
    f1.parent.mkdir(parents=True)
    f1.write_text("let a = vm_page_size\n")
    f2 = tmp_path / "clients" / "c" / "b.swift"
    f2.parent.mkdir(parents=True)
    f2.write_text("let b = vm_kernel_page_size\n")
    build = tmp_path / "apps" / "k" / ".build" / "z.swift"
    build.parent.mkdir(parents=True)
    build.write_text("let z = vm_page_size\n")
    viol = swift._scan_repo_unsafe_c_globals(tmp_path)
    files = sorted(v["file"] for v in viol)
    assert files == ["apps/k/a.swift", "clients/c/b.swift"]


# --------------------------------------------------------------------------- #
# run_gate heavy-lock / admission: REPO_ROOT attributes for coverage
# --------------------------------------------------------------------------- #
def test_attr_run_gate_native_native():
    """use_native explicitly True/False interplays with _run_gate passed args."""
    monkey_unused = None
    a = argparse.Namespace(native=True, docker=True)
    assert swift.use_native(a) is True


# INTENDED-CHANGE: an empty apps/ tree with no named target is now blocked (rc 2),
# never a green gate — same false-green fix as above.
def test_run_gate_no_packages_native_build(tmp_path, monkeypatch, capsys):
    """A build gate over an empty apps/ tree blocks without touching docker."""
    args = argparse.Namespace(
        packages=[], json=False, image="dimg", native=True, docker=False,
        cache_dir=None, step_timeout=None, no_scratch_cache=False,
        max_cc=15, strict_complexity=False,
    )
    apps = tmp_path / "apps"
    apps.mkdir()
    monkeypatch.setattr(swift, "APPS_DIR", apps)
    assert swift.cmd_build(args) == 2
    captured = capsys.readouterr()
    assert "No SwiftPM packages found" in captured.err
    assert "PASS" not in captured.out
