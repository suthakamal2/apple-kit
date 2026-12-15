"""Characterisation tests for tools/apple/receipt.py — pin the oracle's exact current behaviour."""

from __future__ import annotations

import json
import re

import pytest

from apple_kit import receipt as RC
from apple_kit.receipt import BlockedError, Receipt, Stage


# --- dataclass shapes ----------------------------------------------------------------------------

def test_stage_defaults():
    """Stage has name/status required, everything else defaulted."""
    s = Stage(name="n", status="passed")
    assert s.name == "n"
    assert s.status == "passed"
    assert s.detail == ""
    assert s.duration_s == 0.0
    assert s.log_path is None
    assert s.data == {}
    fresh = Stage(name="m", status="x")
    assert fresh.data is not s.data  # default_factory dict per instance


def test_stage_dataclass_positional_order():
    """Stage fields are positional in declaration order."""
    s = Stage("alpha", "failed", "ugh", 1.5, "/log", {"k": 1})
    assert (s.name, s.status, s.detail, s.duration_s, s.log_path, s.data) == (
        "alpha", "failed", "ugh", 1.5, "/log", {"k": 1})


def test_receipt_defaults():
    """Receipt requires only command; stages/context/artefacts default to empties, _evidence to None."""
    r = Receipt(command="cmd x")
    assert r.command == "cmd x"
    assert r.stages == []
    assert r.context == {}
    assert r.artefacts == []
    assert r._evidence is None
    assert "_evidence" not in repr(r)


def test_blocked_error_is_exception_subclass():
    """BlockedError is a plain Exception with the given message."""
    assert issubclass(BlockedError, Exception)
    assert str(BlockedError("needs unlock")) == "needs unlock"


# --- ok property ------------------------------------------------------------------------------

@pytest.mark.parametrize("statuses,ok", [
    (["passed"], True),
    (["passed", "passed"], True),
    (["passed", "skipped"], True),
    (["skipped"], False),          # no passed stage
    ([], False),                   # no stages at all
    (["failed"], False),
    (["blocked"], False),
    (["passed", "failed"], False),
    (["passed", "blocked"], False),
    (["skipped", "skipped"], False),
    (["passed", "weird"], False),  # unknown status breaks all(...)
    (["weird"], False),
])
def test_receipt_ok_matrix(statuses, ok):
    """ok requires non-empty stages, every stage passed/skipped, and at least one passed."""
    r = Receipt(command="t")
    for s in statuses:
        r.stages.append(Stage(name=s, status=s))
    assert r.ok is ok


# --- exit_code property -------------------------------------------------------------------------

@pytest.mark.parametrize("statuses,code", [
    (["passed"], 0),
    (["passed", "skipped"], 0),
    (["skipped"], 1),                    # not ok, no blocked stage
    ([], 1),                             # empty receipt exits 1
    (["passed", "failed"], 1),
    (["failed"], 1),
    (["passed", "blocked"], 2),
    (["blocked"], 2),
    (["blocked", "skipped"], 2),
    (["blocked", "failed"], 1),          # failed wins over blocked
    (["failed", "blocked"], 1),
    (["failed", "failed"], 1),
    (["blocked", "weird"], 2),           # unknown status means all() false -> not ok, but blocked rule holds
])
def test_receipt_exit_code_matrix(statuses, code):
    """exit_code: 0 when ok, 2 when blocked without any failed, else 1."""
    r = Receipt(command="t")
    for s in statuses:
        r.stages.append(Stage(name=s, status=s))
    assert r.exit_code == code


def test_exit_code_prefers_fail_over_block_regardless_of_order():
    """A failed stage anywhere forces exit code 1 even with many blocked stages."""
    r = Receipt(command="t")
    for s in ("blocked", "blocked", "failed", "blocked"):
        r.stages.append(Stage(name=s, status=s))
    assert r.exit_code == 1


# --- add -----------------------------------------------------------------------------------------

def test_add_appends_and_returns_stage_with_data_kwargs():
    """add() appends a Stage and stashes keyword extras into .data."""
    r = Receipt(command="t")
    st = r.add("curl", "passed", "done", attempts=2, code=0)
    assert st is r.stages[0]
    assert isinstance(st, Stage)
    assert st.name == "curl" and st.status == "passed" and st.detail == "done"
    assert st.data == {"attempts": 2, "code": 0}
    assert st.duration_s == 0.0 and st.log_path is None


def test_add_detail_defaults_empty():
    """add() without detail gives an empty string detail."""
    r = Receipt(command="t")
    assert r.add("s", "passed").detail == ""


def test_add_order_preserved():
    """Stages come out in insertion order."""
    r = Receipt(command="t")
    for n in ("z", "a", "m"):
        r.add(n, "passed")
    assert [s.name for s in r.stages] == ["z", "a", "m"]


# --- stage context manager ------------------------------------------------------------------------

def test_stage_success_marks_passed_with_detail():
    """A clean stage ends as passed with the detail given at open."""
    r = Receipt(command="t")
    with r.stage("boot", "starting") as st:
        assert isinstance(st, Stage)
        assert st.name == "boot"
    assert r.stages[0].status == "passed"
    assert r.stages[0].detail == "starting"


def test_stage_exception_marks_failed_with_type_prefix(monkeypatch):
    """Generic exceptions become 'TypeName: message' and are swallowed."""
    r = Receipt(command="t")
    with r.stage("x"):
        raise ValueError("boom")
    assert r.stages[0].status == "failed"
    assert r.stages[0].detail == "ValueError: boom"
    assert r.failed is True


@pytest.mark.parametrize("exc,expected_status,expected_detail", [
    (ValueError("boom"), "failed", "ValueError: boom"),
    (KeyError("k"), "failed", "KeyError: 'k'"),
    (RuntimeError(""), "failed", "RuntimeError: "),
    (BlockedError("locked phone"), "blocked", "locked phone"),
    (OSError("no disk"), "failed", "OSError: no disk"),
    (ZeroDivisionError("division by zero"), "failed", "ZeroDivisionError: division by zero"),
])
def test_stage_exception_details(exc, expected_status, expected_detail):
    """Each exception type maps to the documented status/detail shape."""
    r = Receipt(command="t")
    with r.stage("x"):
        raise exc
    assert r.stages[0].status == expected_status
    assert r.stages[0].detail == expected_detail


def test_stage_blocked_error_sets_status_blocked():
    """BlockedError becomes status 'blocked' and keeps the message as detail."""
    r = Receipt(command="t")
    with r.stage("wait"):
        raise BlockedError("low disk")
    assert r.stages[0].status == "blocked" and r.stages[0].detail == "low disk"
    assert r.ok is False and r.exit_code == 2


def test_stage_exception_does_not_propagate():
    """Exceptions are swallowed so later stages and printing still run."""
    r = Receipt(command="t")
    with r.stage("bad"):
        raise RuntimeError("first")
    with r.stage("good"):
        pass
    assert [s.status for s in r.stages] == ["failed", "passed"]


def test_stage_duration_rounded_to_three_decimals(monkeypatch):
    """duration_s is time.monotonic() delta rounded to 3 places."""
    times = iter([100.0, 100.1566])
    monkeypatch.setattr(RC.time, "monotonic", lambda: next(times))
    r = Receipt(command="t")
    with r.stage("t"):
        pass
    assert r.stages[0].duration_s == 0.157


def test_stage_duration_recorded_even_on_failure(monkeypatch):
    """The duration is stamped in the finally clause, so failures are timed too."""
    times = iter([5.0, 5.5])
    monkeypatch.setattr(RC.time, "monotonic", lambda: next(times))
    r = Receipt(command="t")
    with r.stage("t"):
        raise RuntimeError("x")
    assert r.stages[0].duration_s == 0.5
    assert r.stages[0].status == "failed"


def test_stage_overwrites_detail_on_failure():
    """The open-time detail is replaced by the failure message."""
    r = Receipt(command="t")
    with r.stage("x", "preparing things"):
        raise ValueError("bad")
    assert r.stages[0].detail == "ValueError: bad"


def test_stage_keeps_status_passed_inside_body():
    """While the body runs, the stage already reads as passed (optimistic default)."""
    r = Receipt(command="t")
    seen = []
    with r.stage("x") as st:
        seen.append(st.status)
    assert seen == ["passed"]


def test_failed_property():
    """failed is true when any stage failed or blocked."""
    r = Receipt(command="t")
    assert r.failed is False
    r.add("a", "skipped")
    assert r.failed is False
    r.add("b", "blocked")
    assert r.failed is True
    r2 = Receipt(command="t")
    r2.add("c", "failed")
    assert r2.failed is True


# --- evidence_dir --------------------------------------------------------------------------------

@pytest.fixture
def evidence_root(tmp_path, monkeypatch):
    monkeypatch.setattr(RC, "EVIDENCE_ROOT", tmp_path / "ev")
    return tmp_path / "ev"


def test_evidence_dir_slug_spaces_and_slash(evidence_root):
    """The slug maps spaces to dashes and slashes to underscores."""
    r = Receipt(command="cmd with space/and-slash")
    d = r.evidence_dir()
    assert d.name.endswith("cmd-with-space_and-slash")
    assert d.exists() and d.parent == evidence_root


@pytest.mark.parametrize("command,expect_slug", [
    ("cmd", "cmd"),
    ("cmd with spaces", "cmd-with-spaces"),
    ("a/b", "a_b"),
    ("already-clean name 123", "already-clean-name-123"),
    ("dash-and-dots.x", "dash-and-dots.x"),
    ("", ""),
    ("  ", "--"),
    ("unicode-é", "unicode-é"),
])
def test_evidence_slug_chars(command, expect_slug, evidence_root):
    """Slug transformation table: only ' ' -> '-' and '/' -> '_'."""
    r = Receipt(command=command)
    name = r.evidence_dir().name
    assert expect_slug in name
    # prefix is YYYYMMDD-HHMMSS-
    assert re.match(r"^\d{8}-\d{6}-", name)


def test_evidence_dir_is_cached(evidence_root):
    """A second call returns the same directory without re-deriving."""
    r = Receipt(command="t")
    d1 = r.evidence_dir()
    d2 = r.evidence_dir()
    assert d1 is d2


def test_evidence_dir_created_with_parents(evidence_root):
    """Directories nested under EVIDENCE_ROOT are created (parents=True, exist_ok=True)."""
    r = Receipt(command="deep")
    d = r.evidence_dir()
    assert d.is_dir()


def test_evidence_dir_survives_preexisting_dir(evidence_root):
    """exist_ok means a colliding directory name does not raise."""
    r = Receipt(command="dup")
    d1 = r.evidence_dir()
    r2 = Receipt(command="dup")
    r2._evidence = d1
    assert r2.evidence_dir() is d1


def test_evidence_dir_uses_frozen_datetime(evidence_root, monkeypatch):
    """The directory name stamps datetime.now() at %Y%m%d-%H%M%S."""
    real_dt = RC.datetime

    class Frozen(real_dt):
        @classmethod
        def now(cls):
            return real_dt(2020, 2, 29, 23, 59, 58)

    monkeypatch.setattr(RC, "datetime", Frozen)
    r = Receipt(command="ts")
    assert r.evidence_dir().name == "20200229-235958-ts"


# --- to_dict / to_json -----------------------------------------------------------------------------

def test_to_dict_exact_keys_without_evidence():
    """Without evidence, the dict has exactly six top-level keys."""
    r = Receipt(command="t").to_dict()
    assert set(r) == {"command", "ok", "exit_code", "stages", "context", "artefacts"}


def test_to_dict_keys_with_evidence(evidence_root):
    """After evidence_dir(), an evidence_dir string key is added."""
    r = Receipt(command="t")
    d = r.evidence_dir()
    out = Receipt.to_dict(r)
    assert set(out) == {"command", "ok", "exit_code", "stages", "context", "artefacts", "evidence_dir"}
    assert out["evidence_dir"] == str(d)
    assert out["artefacts"] == []


def test_to_dict_stage_keys():
    """asdict(Stage) yields the seven stage fields in order."""
    r = Receipt(command="t")
    r.add("s1", "passed", "fine", extra=1)
    st = r.to_dict()["stages"][0]
    assert list(st) == ["name", "status", "detail", "duration_s", "log_path", "data"]
    assert st["data"] == {"extra": 1}


def test_to_dict_carries_context_and_artefacts():
    """context dict and artefacts list round-trip into the dict."""
    r = Receipt(command="t", context={"udid": "U-1"}, artefacts=["/tmp/a", "/tmp/b"])
    out = r.to_dict()
    assert out["context"] == {"udid": "U-1"}
    assert out["artefacts"] == ["/tmp/a", "/tmp/b"]


def test_to_json_roundtrips():
    """to_json produces valid JSON with the same data."""
    r = Receipt(command="t")
    r.add("a", "passed", "ok", n=1)
    payload = json.loads(r.to_json())
    assert payload["command"] == "t"
    assert payload["ok"] is True and payload["exit_code"] == 0
    assert payload["stages"][0]["name"] == "a"
    assert payload["stages"][0]["data"] == {"n": 1}


def test_to_json_indent_two():
    """to_json is indented by two spaces."""
    r = Receipt(command="t")
    assert r.to_json().startswith('{\n  "command": "t",')


def test_to_json_default_str_serialises_exotics():
    """default=str lets Path values inside stage data survive."""
    r = Receipt(command="t")
    r.add("p", "passed", "", p=__import__("pathlib").Path("/x/y"))
    s = r.to_json()
    assert json.loads(s)["stages"][0]["data"]["p"] == "/x/y"


# --- summary ----------------------------------------------------------------------------------------

def test_summary_header_ok():
    """A clean receipt summarises with an OK header."""
    r = Receipt(command="myverb")
    r.add("stage1", "passed")
    assert r.summary().split("\n")[0] == "OK  myverb"


def test_summary_header_fail_variants():
    """Any non-ok receipt summarises with FAIL."""
    for statuses in (["failed"], ["blocked"], [], ["skipped"]):
        r = Receipt(command="v")
        for s in statuses:
            r.add(s, s)
        assert r.summary().startswith("FAIL  v")


@pytest.mark.parametrize("status,mark", [
    ("passed", "✓"),
    ("failed", "✗"),
    ("blocked", "⊘"),
    ("skipped", "·"),
    ("weird", "?"),
])
def test_summary_marks(status, mark):
    """Stage marks: passed ✓, failed ✗, blocked ⊘, skipped ·, anything else ?."""
    r = Receipt(command="t")
    r.add("nm", status)
    line = r.summary().split("\n")[1]
    assert line.startswith(f"  {mark} nm") or line.startswith(f"  {mark} nm "), line


def test_summary_stage_line_format():
    """Name is left-padded to 14, duration right-padded to 7 with one decimal, then detail."""
    r = Receipt(command="t")
    st = r.add("nm", "passed", "the detail")
    st.duration_s = 1.25
    line = r.summary().split("\n")[1]
    assert line == "  ✓ nm                 1.2s  the detail"  # 1.25 rounds down (banker's honour)


def test_summary_name_wider_than_14_not_truncated():
    """A long stage name simply overflows the 14-char column."""
    r = Receipt(command="t")
    r.add("a-very-long-stage-name", "passed", "")
    assert " a-very-long-stage-name" in r.summary()


def test_summary_duration_padding():
    """Large durations sit formatted to one decimal, right-aligned in the 7-char column."""
    r = Receipt(command="t")
    st = r.add("s", "passed")
    st.duration_s = 123.05
    assert "123.0s" in r.summary()  # binary float 123.05 is slightly below 123.05


def test_summary_artefact_lines():
    """Each artefact is listed after the stages with an arrow prefix."""
    r = Receipt(command="t")
    r.add("s", "passed")
    r.artefacts.append("/tmp/out.ipa")
    r.artefacts.append("/tmp/out.dSYM")
    lines = r.summary().split("\n")
    assert lines[-2:] == ["  → /tmp/out.ipa", "  → /tmp/out.dSYM"]


def test_summary_multiline_join():
    """Summary joins all lines with newlines and no trailing newline."""
    r = Receipt(command="t")
    r.add("a", "passed")
    assert r.summary().count("\n") == 1
    assert not r.summary().endswith("\n")


def test_summary_empty_receipt_is_header_only():
    """An empty receipt summary is just the header line."""
    assert Receipt(command="t").summary() == "FAIL  t"


def test_summary_realistic_flow():
    """End-to-end shape for a mixed receipt."""
    r = Receipt(command="deploy app")
    r.add("lock", "passed", "grabbed sim:U", seconds=0.1)
    r.stages[0].duration_s = 0.1
    r.add("build", "failed", "ValueError: boom", attempts=1)
    r.add("report", "skipped", "")
    r.artefacts.append("/art/1.png")
    text = r.summary()
    assert text == (
        "FAIL  deploy app\n"
        "  ✓ lock               0.1s  grabbed sim:U\n"
        "  ✗ build              0.0s  ValueError: boom\n"
        "  · report             0.0s  \n"
        "  → /art/1.png"
    )


# --- construction quirks -----------------------------------------------------------------------------

def test_receipt_context_default_not_shared():
    """Two receipts get independent context dicts."""
    a, b = Receipt(command="1"), Receipt(command="2")
    a.context["x"] = 1
    assert b.context == {}


def test_stage_ordering_in_exit_code_only_uses_last_blocked():
    """Exit code does not depend on stage position."""
    r = Receipt(command="t")
    r.add("a", "blocked")
    r.add("b", "passed")
    assert r.exit_code == 2
    r2 = Receipt(command="t")
    r2.add("a", "passed")
    r2.add("b", "blocked")
    assert r2.exit_code == 2
