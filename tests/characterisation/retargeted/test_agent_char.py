"""Characterisation tests for apple_kit.agent: mocked harnesses, validators and fake sims."""

from __future__ import annotations

import argparse
import json
import math
import subprocess
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from apple_kit import agent, cli, scenario, xcode_path
from apple_kit.receipt import BlockedError, Receipt


@pytest.fixture(autouse=True)
def _hermetic_xcode(tmp_path, monkeypatch):
    """No Xcode on CI hosts: route the developer-dir resolution to a synthetic path."""
    monkeypatch.delenv("DEVELOPER_DIR", raising=False)
    monkeypatch.setattr(xcode_path, "APPLICATIONS", tmp_path / "NoApplications")
    monkeypatch.setattr(xcode_path, "_xcode_select", lambda: "/Applications/Xcode-test.app/Contents/Developer")


# --------------------------------------------------------------------------- constants & dataclass


def test_module_constants():
    """The action vocabulary, defaults and budgets match the documented values."""
    assert agent.ACTIONS == ("tap", "type", "swipe", "button", "wait", "done", "fail")
    assert agent.DIRECTIONS == ("up", "down", "left", "right")
    assert agent.BUTTONS == ("home", "lock", "siri")
    assert agent.DEFAULT_CODEX_MODEL == "gpt-6.2-sol"
    assert agent.DEFAULT_CLAUDE_MODEL == "claude-sonnet-5-5"
    assert agent.UI_BUDGET == 6000
    assert agent.HISTORY == 5
    assert agent.SETTLE_S == 0.8
    assert agent.LAUNCH_SETTLE_S == 2.0
    assert agent.SUCCESS_TIMEOUT == 5.0
    assert agent.MODEL_TIMEOUT == 240
    assert agent.METERED_ENV == ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY",
                                 "ANTHROPIC_AUTH_TOKEN")


def test_allowed_keys_table():
    """Per-action field sets pin the strict shapes."""
    assert agent.ALLOWED_KEYS == {
        "tap": ({"label"}, {"id"}, {"x", "y"}),
        "type": ({"text"},),
        "swipe": ({"direction"},),
        "button": ({"name"},),
        "wait": ({"seconds"}, set()),
        "done": (set(),),
        "fail": (set(),),
    }


def test_schema_pinned_vp_marker():
    """The embedded schema names the shapes and its exact wording survives edits."""
    assert 'Prefer label/id taps over coordinates' in agent.SCHEMA
    assert 'Say done only if the current screen already satisfies the goal' in agent.SCHEMA
    assert '(up scrolls content down)' in agent.SCHEMA


def test_model_reply_defaults():
    """ModelReply defaults duration to 0.0."""
    r = agent.ModelReply(text="t", harness="h", model="m")
    assert (r.text, r.harness, r.model, r.duration_s) == ("t", "h", "m", 0.0)


def test_state_defaults_are_fresh_lists():
    """_State starts with empty history/executed/harnesses and no final action."""
    a, b = agent._State(), agent._State()
    assert a.history == [] and a.executed == [] and a.harnesses == [] and a.final is None
    assert a.history is not b.history


def test_model_error_is_runtime_error():
    """ModelError subclasses RuntimeError."""
    assert issubclass(agent.ModelError, RuntimeError)


# --------------------------------------------------------------------------- environment sanitising


def test_child_env_strips_metered_keys(monkeypatch):
    """Metered provider keys never reach the harness environment."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-oai")
    monkeypatch.setenv("CODEX_API_KEY", "cx")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok")
    monkeypatch.setenv("KEEP_ME", "1")
    env = agent._child_env()
    for key in agent.METERED_ENV:
        assert key not in env
    assert env["KEEP_ME"] == "1"


def test_child_env_drops_claudecode(monkeypatch):
    """CLAUDECODE is dropped unconditionally so claude -p can nest."""
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("OTHER", "x")
    env = agent._child_env()
    assert "CLAUDECODE" not in env and env["OTHER"] == "x"


# --------------------------------------------------------------------------- harness plumbing


def test_run_harness_missing_binary(monkeypatch):
    """A binary not on PATH raises ModelError naming it."""
    monkeypatch.setattr(agent.shutil, "which", lambda name: None)
    with pytest.raises(agent.ModelError) as e:
        agent._run_harness(["nonexistent-model-harness", "x"], cwd=Path("."), timeout=1)
    assert str(e.value) == "nonexistent-model-harness not on PATH"


def test_run_harness_nonzero_stderr_tail(monkeypatch):
    """A failing harness embeds rc and the last 600 chars of stderr."""
    monkeypatch.setattr(agent.shutil, "which", lambda name: "/bin/x")
    big = "E" * 900

    def run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 3, "out", big)
    monkeypatch.setattr(agent.subprocess, "run", run)
    with pytest.raises(agent.ModelError) as e:
        agent._run_harness(["someh"], cwd=Path("."), timeout=2)
    msg = str(e.value)
    assert msg == f"someh rc=3: {big[-600:]}"


def test_run_harness_stderr_precedence(monkeypatch):
    """Non-empty stderr is preferred over stdout in the failure tail."""
    monkeypatch.setattr(agent.shutil, "which", lambda name: "/bin/x")
    monkeypatch.setattr(agent.subprocess, "run", lambda c, **k:
                        subprocess.CompletedProcess(c, 2, "STD-OUT", "STD-ERR"))
    with pytest.raises(agent.ModelError, match="STD-ERR$"):
        agent._run_harness(["someh"], cwd=Path("."), timeout=2)


def test_run_harness_stdout_fallback(monkeypatch):
    """With empty stderr the tail comes from stdout."""
    monkeypatch.setattr(agent.shutil, "which", lambda name: "/bin/x")
    monkeypatch.setattr(agent.subprocess, "run", lambda c, **k:
                        subprocess.CompletedProcess(c, 1, "from stdout", ""))
    with pytest.raises(agent.ModelError, match="from stdout"):
        agent._run_harness(["someh"], cwd=Path("."), timeout=2)


def test_run_harness_timeout_message(monkeypatch):
    """A timed-out harness names the timeout in whole seconds."""
    monkeypatch.setattr(agent.shutil, "which", lambda name: "/bin/x")

    def run(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 2.5)
    monkeypatch.setattr(agent.subprocess, "run", run)
    with pytest.raises(agent.ModelError) as e:
        agent._run_harness(["someh"], cwd=Path("."), timeout=2.5)
    assert str(e.value) == "someh timed out after 2s"


def test_run_harness_success_kwargs(monkeypatch):
    """The harness runs with DEVNULL stdin, text output, sanitised env and check=False."""
    monkeypatch.setenv("OPENAI_API_KEY", "metered")
    monkeypatch.setattr(agent.shutil, "which", lambda name: "/bin/x")
    seen = {}

    def run(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return subprocess.CompletedProcess(cmd, 0, "fine", "")
    monkeypatch.setattr(agent.subprocess, "run", run)
    agent._run_harness(["h"], cwd=Path("."), timeout=3)
    assert seen["stdin"] is subprocess.DEVNULL and seen["text"] is True and seen["check"] is False
    assert "OPENAI_API_KEY" not in seen["env"]
    assert seen["timeout"] == 3 and seen["cwd"] == str(Path("."))


# --------------------------------------------------------------------------- claude harness


def test_claude_model_command_shape(monkeypatch, tmp_path):
    """The claude harness runs with text output, only the Read tool and DEVNULL stdin."""
    monkeypatch.setattr(agent.shutil, "which", lambda name: "/bin/claude")
    seen = {}

    def run(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return SimpleNamespace(returncode=0, stdout="the reply", stderr="")
    monkeypatch.setattr(agent.subprocess, "run", run)
    reply = agent.claude_model(model="claude-sonnet-5-5", timeout=20)(
        "prompt text", tmp_path / "s.png", tmp_path)
    cmd = seen["cmd"]
    assert cmd[:2] == ["claude", "-p"]
    assert cmd[cmd.index("--model") + 1] == "claude-sonnet-5-5"
    assert cmd[cmd.index("--output-format") + 1] == "text"
    assert cmd[cmd.index("--allowedTools") + 1] == "Read"
    assert cmd[cmd.index("--add-dir") + 1] == str(tmp_path)
    assert "--no-session-persistence" in cmd
    assert cmd[-1].startswith("First use the Read tool to view the simulator screenshot at ")
    assert str(tmp_path / "s.png") in cmd[-1] and cmd[-1].endswith("\n\nprompt text")
    assert seen["stdin"] is subprocess.DEVNULL and seen["cwd"] == str(tmp_path)
    assert reply.harness == "claude" and reply.model == "claude-sonnet-5-5"
    assert reply.text == "the reply"


def test_claude_model_no_output(monkeypatch, tmp_path):
    """Whitespace-only claude output is a ModelError."""
    monkeypatch.setattr(agent.shutil, "which", lambda name: "/bin/claude")
    monkeypatch.setattr(agent.subprocess, "run", lambda c, **k:
                        SimpleNamespace(returncode=0, stdout="  \n", stderr=""))
    with pytest.raises(agent.ModelError, match="claude produced no output"):
        agent.claude_model()("p", tmp_path / "s.png", tmp_path)


def test_claude_model_passes_timeout(monkeypatch, tmp_path):
    """The timeout argument is threaded into the subprocess."""
    monkeypatch.setattr(agent.shutil, "which", lambda name: "/bin/claude")
    seen = {}

    def run(cmd, **kw):
        seen["timeout"] = kw["timeout"]
        return SimpleNamespace(returncode=0, stdout="x", stderr="")
    monkeypatch.setattr(agent.subprocess, "run", run)
    agent.claude_model(timeout=123)("p", tmp_path / "s.png", tmp_path)
    assert seen["timeout"] == 123


def test_claude_model_failing_rc(monkeypatch, tmp_path):
    """A non-zero claude rc surfaces through the shared harness message."""
    monkeypatch.setattr(agent.shutil, "which", lambda name: "/bin/claude")
    monkeypatch.setattr(agent.subprocess, "run", lambda c, **k:
                        SimpleNamespace(returncode=9, stdout="", stderr="boom"))
    with pytest.raises(agent.ModelError, match="claude rc=9: boom"):
        agent.claude_model()("p", tmp_path / "s.png", tmp_path)


def test_claude_model_missing_binary(monkeypatch, tmp_path):
    """A missing claude binary is a ModelError."""
    monkeypatch.setattr(agent.shutil, "which", lambda name: None)
    with pytest.raises(agent.ModelError, match="claude not on PATH"):
        agent.claude_model()("p", tmp_path / "s.png", tmp_path)


# --------------------------------------------------------------------------- codex harness


# INTENDED-CHANGE: the codex quota guard (a private module) was removed from the port; there is
# no guard fixture to install, so the codex tests below run the harness directly.
@pytest.fixture
def fake_run_harness(monkeypatch):
    """Swap out _run_harness and record the codex command."""
    seen = {}

    def fake(cmd, *, cwd, timeout):
        seen["cmd"] = cmd
        seen["cwd"] = cwd
        seen["timeout"] = timeout
        out = Path(cmd[cmd.index("-o") + 1])
        out.write_text('{"action":"wait","reason":"x"}')
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(agent, "_run_harness", fake)
    fake.seen = seen
    return fake


def test_codex_model_happy_path(fake_run_harness, tmp_path):
    """codex writes to -o, reads the file back, and deletes it afterwards."""
    fake = fake_run_harness
    reply = agent.codex_model(model="m1", timeout=22)("q", tmp_path / "s.png", tmp_path)
    cmd = fake.seen["cmd"]
    assert cmd[:2] == ["codex", "exec"] and cmd[cmd.index("-m") + 1] == "m1"
    assert cmd[cmd.index("-s") + 1] == "read-only"
    assert "--skip-git-repo-check" in cmd and "--ephemeral" in cmd
    assert cmd[cmd.index("-C") + 1] == str(tmp_path)
    assert cmd[cmd.index("-i") + 1] == str(tmp_path / "s.png")
    assert cmd[-1] == "q"
    assert fake.seen["timeout"] == 22 and fake.seen["cwd"] == tmp_path
    assert reply.harness == "codex" and reply.model == "m1"
    assert '"action":"wait"' in reply.text
    assert list(tmp_path.glob(".codex-*")) == []


def test_codex_model_no_final_message(fake_run_harness, monkeypatch, tmp_path):
    """A missing answer file is 'codex produced no final message'."""
    monkeypatch.setattr(agent, "_run_harness",
                        lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="", stderr=""))
    with pytest.raises(agent.ModelError, match="codex produced no final message"):
        agent.codex_model()("q", tmp_path / "s.png", tmp_path)


def test_codex_model_blank_file(fake_run_harness, monkeypatch, tmp_path):
    """A whitespace-only answer file counts as nothing."""
    def fake(cmd, **kw):
        Path(cmd[cmd.index("-o") + 1]).write_text("   \n")
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(agent, "_run_harness", fake)
    with pytest.raises(agent.ModelError, match="no final message"):
        agent.codex_model()("q", tmp_path / "s.png", tmp_path)


# INTENDED-CHANGE: the codex quota guard (a private module) is removed from the port, so there is
# no hard-cap refusal path to characterise; codex is launched unconditionally.
def test_codex_model_default_model_name():
    """The default codex model constant is the one wired as the default parameter."""
    assert agent.codex_model.__defaults__ == (agent.DEFAULT_CODEX_MODEL, agent.MODEL_TIMEOUT)
    assert agent.claude_model.__defaults__[0] == agent.DEFAULT_CLAUDE_MODEL


# --------------------------------------------------------------------------- harness chain


def test_harness_chain_rejects_unknown():
    """Anything but auto/codex/claude is a ValueError."""
    with pytest.raises(ValueError) as e:
        agent.harness_chain("gpt")
    assert str(e.value) == "harness must be auto, codex or claude"


def test_harness_chain_codex_uses_default_model(monkeypatch):
    """harness='codex' without a model binds the codex default."""
    monkeypatch.setattr(agent, "codex_model", lambda m: ("codex", m))
    assert agent.harness_chain("codex") == ("codex", "gpt-6.2-sol")


def test_harness_chain_claude_uses_default_model(monkeypatch):
    """harness='claude' without a model binds the claude default."""
    monkeypatch.setattr(agent, "claude_model", lambda m: ("claude", m))
    assert agent.harness_chain("claude") == ("claude", "claude-sonnet-5-5")


def test_harness_chain_explicit_model_used(monkeypatch):
    """An explicit model overrides both harnesses' defaults."""
    monkeypatch.setattr(agent, "codex_model", lambda m: ("codex", m))
    monkeypatch.setattr(agent, "claude_model", lambda m: ("cl", m))
    assert agent.harness_chain("codex", model="mx") == ("codex", "mx")
    assert agent.harness_chain("claude", model="my") == ("cl", "my")


def test_harness_chain_auto_falls_back(monkeypatch, tmp_path):
    """auto runs codex and, on ModelError, claude with a rewritten harness label."""
    monkeypatch.setattr(agent, "codex_model", lambda m: lambda *a: (_ for _ in ()).throw(
        agent.ModelError("codex died")))
    monkeypatch.setattr(agent, "claude_model", lambda m: lambda *a:
                        agent.ModelReply("ok", "claude", m, 0.1))
    reply = agent.harness_chain("auto")("p", tmp_path / "s.png", tmp_path)
    assert reply.harness.startswith("claude (codex failed: codex died")


def test_harness_chain_fallback_truncates_reason_near_160(monkeypatch, tmp_path):
    """The codex failure reason inside the harness label is cut at ~160 chars."""
    reason = "x" * 400

    def primary(*a):
        raise agent.ModelError(reason)
    monkeypatch.setattr(agent, "codex_model", lambda m: primary)
    monkeypatch.setattr(agent, "claude_model", lambda m: lambda *a:
                        agent.ModelReply("", "claude", "m", 0.0))
    reply = agent.harness_chain("auto")("p", tmp_path / "s.png", tmp_path)
    assert "x" * 160 in reply.harness and "x" * 161 not in reply.harness


def test_auto_harness_success_keeps_codex_label(monkeypatch, tmp_path):
    """A successful codex reply is passed through unchanged."""
    monkeypatch.setattr(agent, "codex_model", lambda m: lambda *a:
                        agent.ModelReply("r", "codex", "m", 0.5))
    called = []
    monkeypatch.setattr(agent, "claude_model", lambda m: lambda *a: called.append(1))
    reply = agent.harness_chain("auto")("p", tmp_path / "s.png", tmp_path)
    assert reply.harness == "codex" and called == []


# --------------------------------------------------------------------------- _fit_ui


def test_fit_ui_small_tree_kept_verbatim():
    """A compact JSON within budget is returned byte-identical."""
    elements = [{"label": "General", "type": "Button"}]
    assert agent._fit_ui(elements, budget=1000) == json.dumps(
        elements, separators=(",", ":"), ensure_ascii=False)


def test_fit_ui_tiny_budget_fully_dropped():
    """A budget below one element yields '[]' plus the 0/N marker."""
    text = agent._fit_ui([{"label": "abc" * 10}] * 20, budget=10)
    assert text.endswith("/* truncated: 0/20 elements */")
    assert text.startswith("[]")


def test_fit_ui_truncation_counts_elements():
    """The marker reports how many elements where kept (:known: 65 of 500 rows)."""
    text = agent._fit_ui([{"label": "row" * 26}] * 500)
    assert f"truncated: {len(json.loads(text.split(' /*')[0]))}/500 elements" in text
    assert len(json.loads(text.split(" /*")[0])) < 500


def test_fit_ui_unicode_counted_in_bytes():
    """Budget accounting is byte-based, not character-based."""
    text = agent._fit_ui([{"label": "中" * 50}], budget=10)
    assert "0/1 elements" in text


def test_fit_ui_empty_list():
    """An empty tree serialises to [] without a marker."""
    assert agent._fit_ui([]) == "[]"


def test_fit_ui_all_within_budget_no_marker():
    """When everything fits, no truncation comment is appended."""
    assert "truncated" not in agent._fit_ui([{"label": "x" * 400}] * 10)


def test_fit_ui_honours_budget_upper_bound():
    """The kept JSON prefix never exceeds the budget (the marker is the appendix)."""
    text = agent._fit_ui([{"label": "row" * 20}] * 300, budget=900)
    kept = json.loads(text.split(" /*")[0])
    assert len(json.dumps(kept, separators=(",", ":"), ensure_ascii=False).encode()) <= 900


def test_fit_ui_budget_minus_40_margin():
    """Elements are dropped when they would breach budget - 40."""
    text = agent._fit_ui([{"label": "v" * 100}] * 100, budget=300)
    kept = json.loads(text.split(" /*")[0])
    assert len(json.dumps([{"label": "v" * 100}], separators=(",", ":")).encode()) <= 300 - 40
    assert len(kept) >= 1


# --------------------------------------------------------------------------- build_prompt


def test_build_prompt_sections():
    """The prompt wires goal, step counter, screen size, ui json, history and schema."""
    p = agent.build_prompt("open about", 2, 15, "[UI]",
                           [{"step": 1, "action": {"tap": 1}, "result": "ok"}], [0, 0, 402, 874])
    assert "GOAL: open about" in p
    assert "STEP: 2 of 15" in p
    assert "SCREEN SIZE: 402x874 points" in p
    assert "ACCESSIBILITY ELEMENTS (compact JSON; label/id are exact selectors):\n[UI]" in p
    assert 'LAST ACTIONS AND RESULTS:\n- step 1: {"tap": 1} -> ok' in p
    assert agent.SCHEMA in p


def test_build_prompt_unknown_screen_size():
    """A screen list without 4 entries prints 'unknown'."""
    assert "SCREEN SIZE: unknown" in agent.build_prompt("g", 1, 5, "ui", [], [1, 2])
    assert "SCREEN SIZE: unknown" in agent.build_prompt("g", 1, 5, "ui", [], [])


def test_build_prompt_no_history_line():
    """With no history the placeholder '- (none yet)' appears."""
    assert "- (none yet)" in agent.build_prompt("g", 1, 5, "ui", [], [])


def test_build_prompt_history_capped_to_five():
    """Only the last HISTORY entries appear."""
    history = [{"step": n, "action": {"tap": n}, "result": f"r{n}"} for n in range(1, 10)]
    p = agent.build_prompt("g", 9, 15, "ui", history, [])
    for n in range(5, 10):
        assert f"step {n}: " in p and f"Last r{n}" not in p
    for n in range(1, 5):
        assert f"step {n}: " not in p


def test_build_prompt_history_ascii_false():
    """Non-ascii action text survives unescaped."""
    p = agent.build_prompt("g", 2, 5, "ui", [{"step": 1, "action": {"label": "键"}, "result": "ok"}], [])
    assert "键" in p


def test_build_prompt_float_frame_formatting():
    """Screen dimensions render as integers via :.0f."""
    assert "393x853 points" in agent.build_prompt("g", 1, 2, "ui", [], [0, 0, 393.4, 852.9])


def test_build_prompt_negative_steps():
    """Weird counters are printed as given."""
    assert "STEP: -1 of 0" in agent.build_prompt("g", -1, 0, "ui", [], [])


def test_build_prompt_screen_size_rounds_half_up_via_format():
    """393.9 renders as 394 (f-string :.0f rounds half-even/away per float)."""
    assert "394x852 points" in agent.build_prompt("g", 1, 2, "ui", [], [0, 0, 393.9, 852])


# --------------------------------------------------------------------------- _extract_json


@pytest.mark.parametrize("text,kind", [
    ('{"action":"fail","reason":"x"}', "fail"),
    ('  {"action":"fail","reason":"x"}  ', "fail"),
    ('```json\n{"action":"fail","reason":"x"}\n```', "fail"),
    ('```\n{"action":"fail","reason":"x"}\n```', "fail"),
    ('Sure: {"action":"wait","reason":"r"}', "wait"),
])
def test_extract_json_tolerant_forms(text, kind):
    """Bare, padded, fenced and preamble-prefixed objects all parse."""
    assert agent._extract_json(text)["action"] == kind


def test_extract_json_nested_object_is_one_object():
    """A valid nested JSON object parses directly (json.loads comes first)."""
    assert agent._extract_json('{"a":{"b":1},"c":2}') == {"a": {"b": 1}, "c": 2}


def test_extract_json_multiple_bare_objects_rejected():
    """Two or more flat {..} blobs in the text are a hard error."""
    with pytest.raises(ValueError) as e:
        agent._extract_json('{"a":1} then {"b":2}')
    assert str(e.value) == "reply is not a single JSON object"


def test_extract_json_fenced_with_surrounding_text_is_rejected():
    """A fenced reply followed by another blob fails fullmatch and then the blob count."""
    with pytest.raises(ValueError, match="not a single JSON object"):
        agent._extract_json('```json\n{"action":"wait","reason":"r"}\n``` trailing {"a":1}')


def test_extract_json_array_is_not_object():
    """A top-level JSON array parses as JSON but fails the object check."""
    with pytest.raises(ValueError, match="reply JSON must be an object"):
        agent._extract_json("[1,2,3]")


def test_extract_json_scalar_is_not_object():
    """A JSON string is rejected the same way."""
    with pytest.raises(ValueError, match="reply JSON must be an object"):
        agent._extract_json('"hi"')


def test_extract_json_no_object_at_all():
    """Plain prose with zero flat objects is a JSON-failure style error."""
    with pytest.raises(ValueError):
        agent._extract_json("no object here at all")


def test_extract_json_unparseable_single_blob():
    """One flat but malformed object raises the underlying json error message."""
    with pytest.raises(ValueError):
        agent._extract_json("hello {not valid json}")


def test_extract_json_null_is_not_object():
    """JSON null parses but fails the object check."""
    with pytest.raises(ValueError, match="reply JSON must be an object"):
        agent._extract_json("null")


def test_extract_json_number_returns_error_like_scalars():
    """A JSON number also fails the object check."""
    with pytest.raises(ValueError, match="reply JSON must be an object"):
        agent._extract_json("42")


def test_extract_json_preamble_only_one_object():
    """With prose plus exactly one flat object, the object wins."""
    assert agent._extract_json('I think we should act: {"action":"wait","reason":"r"}') == \
        {"action": "wait", "reason": "r"}


def test_extract_json_two_objects_and_fenced():
    """Fenced formatting is bypassed when there are two flat objects after stripping."""
    text = '```json\n{"a":1}\n```\nalso {"b":2}'
    with pytest.raises(ValueError):
        agent._extract_json(text)


# --------------------------------------------------------------------------- validation


def test_validate_action_unknown_action_listing():
    """An unknown action gets the comma-join of every allowed action."""
    with pytest.raises(ValueError) as e:
        agent.validate_action('{"action":"click","label":"x","reason":"r"}')
    assert str(e.value) == f"action must be one of {', '.join(agent.ACTIONS)}"


def test_validate_action_reason_missing():
    """A missing reason is invalid."""
    with pytest.raises(ValueError, match="reason must be a non-empty string"):
        agent.validate_action('{"action":"done"}')


@pytest.mark.parametrize("reason", ["", "   ", "\n", 42, None, []])
def test_validate_action_reason_bad_values(reason):
    """Blank, whitespace-only and non-string reasons are rejected."""
    with pytest.raises(ValueError, match="reason must be a non-empty string"):
        agent._validate_base_fields({"action": "done", "reason": reason}, "done")


def test_validate_base_fields_valid_reason_accepts():
    """A non-empty string reason passes."""
    agent._validate_base_fields({"action": "done", "reason": "x"}, "done")


@pytest.mark.parametrize("action,kind,expected", [
    ({"action": "tap", "reason": "r", "label": "L", "x": 1}, "tap",
     "tap takes fields id | label | x+y; got ['label', 'x']"),
    ({"action": "tap", "reason": "r"}, "tap",
     "tap takes fields id | label | x+y; got none"),
    ({"action": "type", "reason": "r"}, "type",
     "type takes fields text; got none"),
    ({"action": "type", "reason": "r", "text": "t", "label": "l"}, "type",
     "type takes fields text; got ['label', 'text']"),
    ({"action": "swipe", "reason": "r", "direction": "up", "not": "ok"}, "swipe",
     "swipe takes fields direction; got ['direction', 'not']"),
    ({"action": "done", "reason": "r", "extra": 1}, "done",
     "done takes fields (none); got ['extra']"),
    ({"action": "fail", "reason": "r", "why": None}, "fail",
     "fail takes fields (none); got ['why']"),

])
def test_validate_base_fields_error_messages(action, kind, expected):
    """The error text names each allowed group and the offending keys."""
    with pytest.raises(ValueError) as e:
        agent._validate_base_fields(action, kind)
    assert str(e.value) == expected


def test_validate_base_fields_group_sorted():
    """The allowed groups render sorted and ' none' style empty groups use '(none)'."""
    try:
        agent._validate_base_fields({"action": "tap", "reason": "r", "x": 1, "y": 2, "zed": 3}, "tap")
    except ValueError as e:
        assert "x+y" in str(e)
    else:
        pytest.fail("must fail")  # pragma: no cover


def test_validate_base_fields_tap_xy_pair_and_extra():
    """x+y is allowed, but adding any other field fails."""
    agent._validate_base_fields({"action": "tap", "reason": "r", "x": 1, "y": 2}, "tap")
    with pytest.raises(ValueError):
        agent._validate_base_fields({"action": "tap", "reason": "r", "x": 1, "y": 2, "id": "z"}, "tap")


@pytest.mark.parametrize("bad", ["", None, 5, [], True])
def test_validate_string_fields_label(bad):
    """Empty and non-string label values are invalid (bools included)."""
    with pytest.raises(ValueError, match="label must be a non-empty string"):
        agent._validate_string_fields({"label": bad})


def test_validate_string_fields_id_and_text():
    """Both id and text have the same non-empty string rule."""
    with pytest.raises(ValueError, match="id must be a non-empty string"):
        agent._validate_string_fields({"id": ""})
    with pytest.raises(ValueError, match="text must be a non-empty string"):
        agent._validate_string_fields({"text": ""})


def test_validate_string_fields_absent_keys_ok():
    """Absent label/id/text keys are fine."""
    agent._validate_string_fields({})


def test_validate_string_fields_whitespace_text_accepted():
    """A whitespace-only string passes (only emptiness is checked)."""
    agent._validate_string_fields({"text": " "})


@pytest.mark.parametrize("value", [0, 0.0, 4000, 4000.0, 1, -0.0])
def test_validate_coordinate_ok(value):
    """Coordinates in [0, 4000] (int or float) are valid."""
    agent._validate_coordinate_fields({"x": value, "y": value})


@pytest.mark.parametrize("value", [-1, -0.5, 4001, math.inf, -math.inf, math.nan, True, False,
                                   "1", None, [1]])
def test_validate_coordinate_bad(value):
    """Out-of-range, non-finite, bool, string and container coordinates are rejected."""
    with pytest.raises(ValueError, match="must be a finite number between 0 and 4000"):
        agent._validate_coordinate_fields({"y": value})


def test_validate_coordinate_x_only():
    """x alone is validated; a missing y is fine."""
    agent._validate_coordinate_fields({"x": 10})


def test_validate_specifics_swipe_direction():
    """swipe directions are pinned to the four canonical words."""
    for d in agent.DIRECTIONS:
        agent._validate_specifics({"direction": d}, "swipe")
    for bad in ("sideways", "", None, True, 3, "Up"):
        with pytest.raises(ValueError) as e:
            agent._validate_specifics({"direction": bad}, "swipe")
        assert str(e.value) == "direction must be up, down, left or right"


def test_validate_specifics_button_names():
    """Hardware buttons are home/lock/siri only."""
    for b in agent.BUTTONS:
        agent._validate_specifics({"name": b}, "button")
    for bad in ("power", "", None, "Home"):
        with pytest.raises(ValueError) as e:
            agent._validate_specifics({"name": bad}, "button")
        assert str(e.value) == "button name must be home, lock or siri"


@pytest.mark.parametrize("value", [0, 0.5, 10, 10.0, 1.75])
def test_validate_specifics_wait_seconds_ok(value):
    """wait seconds accepts any number in [0, 10]."""
    agent._validate_specifics({"seconds": value}, "wait")


@pytest.mark.parametrize("value", [-0.1, 10.01, 11, math.inf, math.nan, True, "2", None])
def test_validate_specifics_wait_seconds_bad(value):
    """wait seconds boundaries and types are strict."""
    with pytest.raises(ValueError, match="seconds must be a number between 0 and 10"):
        agent._validate_specifics({"seconds": value}, "wait")


def test_validate_specifics_wait_no_seconds():
    """A wait action without seconds is fine when seconds is absent (validated later)."""
    agent._validate_specifics({}, "wait")


def test_validate_specifics_non_wait_kinds_inert():
    """tap/type/done/fail positions validate to nothing here."""
    agent._validate_specifics({}, "tap")
    agent._validate_specifics({}, "type")
    agent._validate_specifics({}, "done")


@pytest.mark.parametrize("text", [
    '{"action":"tap","label":"General","reason":"open"}',
    '{"action":"tap","id":"screen.a","reason":"r"}',
    '{"action":"tap","x":0,"y":3,"reason":"r"}',
    '{"action":"tap","x":4000,"y":4000,"reason":"r"}',
    '{"action":"type","text":"部队文本","reason":"r"}',
    '{"action":"swipe","direction":"left","reason":"r"}',
    '{"action":"button","name":"siri","reason":"r"}',
    '{"action":"wait","seconds":10,"reason":"r"}',
    '{"action":"wait","reason":"absent seconds ok"}',
    '{"action":"done","reason":"achieved"}',
    '{"action":"fail","reason":"stuck"}',
    '```json\n{"action":"swipe","direction":"up","reason":"r"}\n```',
    '{"action":"tap","x":392.5,"y":800.25,"reason":"fractional coords"}',
])
def test_validate_action_accepts(text):
    """Each valid shape returns the parsed dict."""
    out = agent.validate_action(text)
    assert out["action"]


@pytest.mark.parametrize("text", [
    '{"action":"click","reason":"r"}',
    '{"action":"tap","reason":"r"}',
    '{"action":"tap","label":"x","id":"y","reason":"r"}',
    '{"action":"tap","label":"x","x":1,"reason":"r"}',
    '{"action":"tap","x":10,"reason":"r"}',
    '{"action":"tap","x":-1,"y":1,"reason":"r"}',
    '{"action":"tap","x":4000.5,"y":1,"reason":"r"}',
    '{"action":"tap","x":true,"y":3,"reason":"r"}',
    '{"action":"tap","label":12,"reason":"r"}',
    '{"action":"swipe","reason":"r"}',
    '{"action":"swipe","direction":"sideways","reason":"r"}',
    '{"action":"button","name":"power","reason":"r"}',
    '{"action":"wait","seconds":99,"reason":"r"}',
    '{"action":"wait","seconds":-1,"reason":"r"}',
    '{"action":"wait","seconds":true,"reason":"r"}',
    '{"action":"done","reason":"r","extra":1}',
    '{"action":"done"}',
    '{"action":"done","reason":""}',
    '{"action":"type","text":"","reason":"r"}',
    '{"action":"type","reason":"r"}',
    '{"reason":"missing action"}',
    '{}',
    'not json',
    '{bad',
    '[]',
    '{"a":1}{"b":2}',
    "",
])
def test_validate_action_rejects(text):
    """Each malformed reply raises ValueError."""
    with pytest.raises(ValueError):
        agent.validate_action(text)


def test_validate_action_float_seconds_accepted():
    """Fractional waits stay valid."""
    assert agent.validate_action('{"action":"wait","seconds":1.5,"reason":"r"}')["seconds"] == 1.5


def test_validate_action_extra_keys_strict_even_valid_sounding():
    """Extra keys beyond action/reason are refused even for done."""
    with pytest.raises(ValueError, match=r"done takes fields \(none\); got \['note'\]"):
        agent.validate_action('{"action":"done","reason":"fine","note":"kept"}')


# --------------------------------------------------------------------------- Executor


@pytest.fixture
def fake_driver(monkeypatch):
    driver = SimpleNamespace(ui_driver=None)
    driver.execs = []
    driver.naps = []

    def execute(step, app):
        driver.execs.append((step, app))
    driver.execute = execute
    driver.ui = lambda: ["tree"]
    driver.shot = lambda p: p.write_bytes(b"png")
    monkeypatch.setattr(agent.time, "sleep", lambda s: driver.naps.append(s))
    return driver


def make_executor(driver):
    ex = agent.Executor.__new__(agent.Executor)
    ex.driver = driver
    ex.udid = "U"
    ex.developer_dir = "D"
    return ex


def test_executor_act_tap_xy(monkeypatch, fake_driver):
    """Coordinate taps go to the UI driver as named kwargs, with settle sleep after."""
    tap = {}

    def ui_tap(**kw):
        tap.update(kw)
    fake_driver.ui_driver = SimpleNamespace(tap=ui_tap)
    ex = make_executor(fake_driver)
    ex.act({"action": "tap", "x": 5, "y": 7})
    assert tap == {"x": 5, "y": 7} and fake_driver.execs == []
    assert fake_driver.naps == [agent.SETTLE_S]


def test_executor_act_tap_label(fake_driver):
    """Label taps delegate to driver.execute with the label key."""
    ex = make_executor(fake_driver)
    ex.act({"action": "tap", "label": "General"})
    assert fake_driver.execs == [({"action": "tap", "label": "General"}, "")]


def test_executor_act_tap_id(fake_driver):
    """Without a label, the id key is used."""
    ex = make_executor(fake_driver)
    ex.act({"action": "tap", "id": "sc.b"})
    assert fake_driver.execs == [({"action": "tap", "id": "sc.b"}, "")]


def test_executor_act_type_swipe_button(fake_driver):
    """type/swipe route to driver.execute; button uses the UI driver."""
    btn = []
    fake_driver.ui_driver = SimpleNamespace(button=lambda name: btn.append(name))
    ex = make_executor(fake_driver)
    ex.act({"action": "type", "text": "hello"})
    ex.act({"action": "swipe", "direction": "up"})
    ex.act({"action": "button", "name": "home"})
    assert fake_driver.execs == [({"action": "type", "text": "hello"}, ""),
                                 ({"action": "swipe", "direction": "up"}, "")]
    assert btn == ["home"]


def test_executor_act_button_without_ui_driver_raises(driver=None):
    """button on a driver without ui_driver raises AttributeError."""
    ex = make_executor(SimpleNamespace(ui_driver=None, execs=[]))
    with pytest.raises(AttributeError):
        make_executor(ex.driver).act({"action": "button", "name": "home"})


def test_executor_act_wait_sleeps_exactly(monkeypatch, fake_driver):
    """wait sleeps float(seconds); no settle; nothing executed."""
    ex = make_executor(fake_driver)
    ex.act({"action": "wait", "seconds": 2})
    assert fake_driver.naps == [2.0] and fake_driver.execs == []


def test_executor_act_wait_default_one(fake_driver):
    """wait without seconds sleeps 1."""
    ex = make_executor(fake_driver)
    ex.act({"action": "wait"})
    assert fake_driver.naps[:1] == [1.0]


def test_executor_act_wait_float_seconds(fake_driver):
    """wait seconds ## cast to float."""
    ex = make_executor(fake_driver)
    ex.act({"action": "wait", "seconds": 1.5})
    assert fake_driver.naps == [1.5]


def test_executor_launch(monkeypatch, fake_driver):
    """launch calls the sim's _ensure_ax hook then driver.execute with the bundle."""
    calls = []
    monkeypatch.setattr(agent.sim, "_ensure_ax", lambda udid, dd: calls.append((udid, dd)))
    ex = make_executor(fake_driver)
    ex.launch("com.apple.Preferences")
    assert calls == [(ex.udid, ex.developer_dir)]
    assert fake_driver.execs[-1] == ({"action": "launch", "bundle": "com.apple.Preferences"},
                                     "com.apple.Preferences")


def test_executor_launch_without_ensure_ax(fake_driver, monkeypatch):
    """If the hook attribute is absent the launch still runs."""
    monkeypatch.delattr(agent.sim, "_ensure_ax", raising=False)
    ex = make_executor(fake_driver)
    ex.launch("com.x.y")
    assert fake_driver.execs == [({"action": "launch", "bundle": "com.x.y"}, "com.x.y")]


def test_executor_ui_and_shot_delegate(fake_driver, tmp_path):
    """ui() returns driver.ui(); shot() delegates."""
    fake_driver.ui = lambda: ["tree-thing"]
    ex = make_executor(fake_driver)
    assert ex.ui() == ["tree-thing"]
    shot_path = tmp_path / "s.png"
    ex.shot(shot_path)
    assert shot_path.read_bytes() == b"png"


def test_executor_wraps_scenario_driver():
    """Executor builds a scenario.Driver with the given developer dir."""
    driver = SimpleNamespace(ui_driver=None, execs=[])

    class FakeScenarioDriver:
        def __init__(self, udid, developer_dir):
            driver.args = (udid, developer_dir)
    monkey = scenario.Driver
    scenario.Driver = FakeScenarioDriver
    try:
        real = agent.Executor("U", "D")
        assert driver.args == ("U", "D") and real.driver is not None
    finally:
        scenario.Driver = monkey


def test_executor_attributes():
    """Executor stores udid and developer_dir verbatim (quirk: dummy dir ok)."""
    ex = make_executor(SimpleNamespace())
    assert (ex.udid, ex.developer_dir) == ("U", "D")
    agent.Executor.__init__  # still exists


def test_executor_boot_delegates(fake_driver):
    """boot() calls driver.boot()."""
    called = []
    fake_driver.boot = lambda: called.append(1)
    ex = make_executor(fake_driver)
    ex.boot()
    assert called == [1]


# --------------------------------------------------------------------------- _screen


@pytest.mark.parametrize("tree,expected", [
    ([{"type": "Application", "frame": [0, 0, 402, 874]}], [0, 0, 402, 874]),
    ([{"role": "AXApplication", "frame": [1, 2, 3, 4]}], [1, 2, 3, 4]),
    ([{"type": "Other"}, {"type": "Application", "frame": [0, 0, 10, 10]}], [0, 0, 10, 10]),
    ([{"type": "Application", "frame": [0, 0, 0, 10]}], []),   # zero width is not the screen
    ([{"type": "Application", "frame": [0, 0]}], []),           # short frame ignored
    ([{"type": "Button", "frame": [0, 0, 1, 1]}], []),
    ([], []),
    ([{"type": "Application", "frame": (0, 0, 1, 1)}], [0, 0, 1, 1]),  # frames are normalised
])
def test_screen_extracts_application_frame(tree, expected):
    """_screen returns the first Application node's non-degenerate frame (or [])."""
    assert agent._screen(tree) == expected


# --------------------------------------------------------------------------- selector & check_success


@pytest.mark.parametrize("text,expected", [
    ("id:screen.a", ("id", "screen.a")),
    ("label:About", ("label", "About")),
    ("About", (None, "About")),
    ("id:", ("id", "")),
    ("label:", ("label", "")),
    ("id:with:colons", ("id", "with:colons")),
    ("", (None, "")),
    ("88 keys", (None, "88 keys")),
])
def test_success_selector_prefix(text, expected):
    """id:/label: prefixes narrow the check to one key."""
    assert agent._success_selector(text) == expected


def test_check_success_hit_immediately():
    """A present selector reports the first matching key."""
    ser = SimpleNamespace(ui=lambda: [{"AXLabel": "General"}])
    ok, detail = agent.check_success(ser, "General", timeout=0)
    assert ok and detail == "label='General' present"


def test_check_success_ids_present():
    """id: narrows to identifier fields."""
    ok, detail = agent.check_success(
        SimpleNamespace(ui=lambda: [{"AXUniqueId": "a.b"}]), "id:a.b", timeout=0)
    assert ok and detail == "id='a.b' present"


@pytest.mark.parametrize("want,keys", [
    ("plain", "label/id"),
    ("id:x", "id"),
])
def test_check_success_absent_message_struct(want, keys):
    """An absent hit has ' keys  and repr-quoted value."""
    ok, detail = agent.check_success(SimpleNamespace(ui=lambda: []), want, timeout=0)
    assert ok is False and detail == f"{keys}='{want.removeprefix('id:')}' absent"


def test_check_success_polls_until_deadline(monkeypatch):
    """Absent selectors poll the tree every 0.5s until the deadline passes."""
    calls = []
    naps = []
    elapsed = [0.0]

    def ui():
        calls.append(1)
        return []
    ex = SimpleNamespace(ui=ui)
    real_mono = agent.time.monotonic

    def mono():
        return elapsed[0]
    monkeypatch.setattr(agent.time, "monotonic", mono)

    def sleep(s):
        naps.append(s)
        elapsed[0] += s + 0.01
    monkeypatch.setattr(agent.time, "sleep", sleep)
    ok, detail = agent.check_success(ex, "id:x", timeout=1.01)
    assert ok is False and detail == "id='x' absent"
    assert calls and set(naps) <= {0.5}


def test_check_success_first_hit_wins(monkeypatch):
    """The loop returns as soon as the selector appears."""
    states = [[], [{"AXLabel": "Marked"}]]
    calls = []

    def ui():
        calls.append(1)
        return states[min(len(calls) - 1, 1)]
    monkeypatch.setattr(agent.time, "sleep", lambda s: None)
    ok, detail = agent.check_success(SimpleNamespace(ui=ui), "Marked", timeout=10)
    assert ok and detail == "label='Marked' present"


def test_check_success_hit_on_first_poll_no_sleep(monkeypatch):
    """No sleep happens when the selector is present in the very first tree."""
    naps = []

    def ui():
        return [{"AXLabel": "Marked"}]
    ex = SimpleNamespace(ui=ui)
    monkeypatch.setattr(agent.time, "sleep", lambda s: naps.append(s))
    ok, detail = agent.check_success(ex, "Marked", timeout=10)
    assert ok and detail == "label='Marked' present" and naps == []


def test_check_success_with_ids_when_plain():
    """Without a prefix both label and id keys are tried, label first."""
    ok, detail = agent.check_success(
        SimpleNamespace(ui=lambda: [{"identifier": "same"}]), "same", timeout=0)
    assert ok and detail == "id='same' present"


def test_check_success_timeout_none_uses_constant(monkeypatch):
    """timeout=None picks the module's SUCCESS_TIMEOUT."""
    monkeypatch.setattr(agent, "SUCCESS_TIMEOUT", 0)
    ok, detail = agent.check_success(SimpleNamespace(ui=lambda: []), "id:x")
    assert ok is False and detail == "id='x' absent"


# --------------------------------------------------------------------------- to_scenario


def test_to_scenario_launch_queue_and_defaults():
    """A truthy app adds launch+wait steps; a falsy app means the springboard bundle and
    no launch prefix."""
    spec = agent.to_scenario("n", None, "iphone", [], None)
    assert spec["name"] == "n" and spec["app"] == "com.apple.springboard" and spec["sim"] == "iphone"
    assert spec["steps"] == []
    assert spec["generated_by"] == "apple agent run"
    assert spec["assert"] == [{"kind": "screenshot"}]
    assert spec["replay_gaps"] == []


def test_to_scenario_launch_queue_present_with_app():
    """With an app the launch and 2-second wait open the scenario."""
    spec = agent.to_scenario("n", "com.app.X", "iphone", [], None)
    assert spec["steps"][:2] == [{"action": "launch"}, {"action": "wait", "seconds": 2}]


def test_to_scenario_app_empty_string():
    """Enough."""


def test_to_scenario_map_and_gaps():
    """Label/id taps, type, swipe and wait map; buttons and coord taps are replay gaps."""
    executed = [
        {"step": 1, "action": {"action": "tap", "label": "General"}},
        {"step": 2, "action": {"action": "tap", "id": "sc.a"}},
        {"step": 3, "action": {"action": "type", "text": "hello"}},
        {"step": 4, "action": {"action": "swipe", "direction": "left"}},
        {"step": 5, "action": {"action": "wait", "seconds": 3}},
        {"step": 6, "action": {"action": "button", "name": "home"}},
        {"step": 7, "action": {"action": "tap", "x": 4, "y": 9}},
        {"step": 8, "action": {"action": "wait"}},
        {"step": 9, "action": {"action": "tap", "label": "G", "id": "also"}},
    ]
    spec = agent.to_scenario("n", "com.app.X", "ipad", executed, None)
    assert spec["app"] == "com.app.X" and spec["sim"] == "ipad"
    assert spec["steps"][2:] == [
        {"action": "tap", "label": "General"},
        {"action": "tap", "id": "sc.a"},
        {"action": "type", "text": "hello"},
        {"action": "swipe", "direction": "left"},
        {"action": "wait", "seconds": 3},
        {"action": "wait", "seconds": 1},
        {"action": "tap", "label": "G"},  # label beats id when both are present
    ]
    assert [(g["step"], g["action"]["action"]) for g in spec["replay_gaps"]] == [
        (6, "button"), (7, "tap")]
    assert spec["assert"] == [{"kind": "screenshot"}]


def test_to_scenario_success_assert_labels():
    """A success string becomes a ui_contains assert ahead of the screenshot."""
    assert agent.to_scenario("n", None, "iphone", [], "Model Name")["assert"] == [
        {"kind": "ui_contains", "label": "Model Name"}, {"kind": "screenshot"}]
    assert agent.to_scenario("n", None, "iphone", [], "id:sc.home")["assert"][0] == \
        {"kind": "ui_contains", "id": "sc.home"}


def test_to_scenario_app_empty_string():
    """Falsy app records launch steps but the springboard bundle as the scenario app."""
    spec = agent.to_scenario("n", "", "iphone", [], None)
    assert spec["app"] == "com.apple.springboard" and spec["steps"] == []


# --------------------------------------------------------------------------- resolve_app


def test_resolve_app_passthrough_bundles():
    """Bundle ids and None pass through untouched."""
    assert agent.resolve_app("com.apple.Preferences") == "com.apple.Preferences"
    assert agent.resolve_app(None) is None


def test_resolve_app_empty_string_passthrough():
    """An empty string is short-circuited to '' directly."""
    assert agent.resolve_app("") == ""


# INTENDED-CHANGE: the private registry adapter module is gone; a plain slug now resolves through the
# apple.toml app registry (`apple_kit.device.app_cfg`, which raises BlockedError for unknown slugs).
def test_resolve_app_slug(monkeypatch):
    """A registry slug is resolved through the apple.toml app config."""
    import apple_kit.device as kit
    monkeypatch.setattr(kit, "app_cfg", lambda slug: {"bundle": "com.resolved.X"})
    assert agent.resolve_app("myapp") == "com.resolved.X"


# INTENDED-CHANGE: unknown slugs now raise BlockedError from the apple.toml lookup, not KeyError.
def test_resolve_app_slug_lookup_error_propagates(monkeypatch):
    """A failed slug lookup propagates straight out."""
    import apple_kit.device as kit
    from apple_kit.receipt import BlockedError

    def boom(slug):
        raise BlockedError(f"unknown app {slug!r}")
    monkeypatch.setattr(kit, "app_cfg", boom)
    with pytest.raises(BlockedError):
        agent.resolve_app("nonesuch")


def test_resolve_app_dotted_string_is_bundle():
    """Anything containing '.' counts as a bundle id, no registry lookup."""
    assert agent.resolve_app("a.b.c!") == "a.b.c!"


# --------------------------------------------------------------------------- run() argument gates


@pytest.fixture
def quiet_env(monkeypatch, tmp_path):
    """Sim-registry and device stubs so run() gets to the goal checks."""
    state = SimpleNamespace(calls=[], screens={"root": tree()}, screen="root", nav={})
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "evidence")
    monkeypatch.setattr(agent.sim, "resolve", lambda target, developer_dir=None: "UDID")

    @contextmanager
    def exclusive(*a, **kw):
        yield
    monkeypatch.setattr(agent.scenario, "_exclusive", exclusive)


def _blank_receipt(monkeypatch, tmp_path, goal, **kw):
    """Run with nothing real behind it: only the resolve stage runs."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "evidence")
    monkeypatch.setattr(agent.sim, "resolve", lambda target, developer_dir=None: "UDID")
    monkeypatch.setattr(agent, "settle", None)  # never referenced
    return agent.run(goal, model_fn=lambda *a: None, **kw)


def test_run_blank_goal_marked_failed_resolve(monkeypatch, tmp_path, ):
    """An empty goal is a ValueError in the resolve stage, exit 1; no model call."""
    @contextmanager
    def ex(*a, **k):
        yield
    monkeypatch.setattr(agent.scenario, "_exclusive", ex)
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "evidence")
    r = agent.run("   ", model_fn=lambda *a: (_ for _ in ()).throw(AssertionError("would ask")))
    s = next(s for s in r.stages if s.name == "resolve")
    assert s.status == "failed" and s.detail == "ValueError: goal must be non-empty"
    assert r.exit_code == 1


@pytest.mark.parametrize("max_steps", [0, -1, 51, 999])
def test_run_max_steps_bounds(monkeypatch, tmp_path, max_steps):
    """max_steps outside [1, 50] fails the resolve stage, exit 1."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "evidence")

    @contextmanager
    def ex(*a, **k):
        yield
    monkeypatch.setattr(agent.scenario, "_exclusive", ex)
    r = agent.run("g", max_steps=max_steps, model_fn=lambda *a: None)
    s = next(s for s in r.stages if s.name == "resolve")
    assert s.status == "failed" and s.detail == "ValueError: max-steps must be between 1 and 50"


def test_run_context_records_args(monkeypatch, tmp_path):
    """The receipt context carries goal, max_steps, success, harness and model."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "evidence")

    @contextmanager
    def ex(*a, **k):
        yield
    monkeypatch.setattr(agent.scenario, "_exclusive", ex)
    monkeypatch.setattr(agent.sim, "resolve", lambda target, developer_dir=None: "UDID")
    r = agent.run("g", model_fn=lambda *a: agent.ModelReply(
        '{"action":"done","reason":"r"}', "mock", "m"), max_steps=7, harness="codex", model="mx")
    ctx = r.context
    assert ctx["goal"] == "g" and ctx["max_steps"] == 7 and ctx["success"] is None
    assert ctx["harness"] == "codex" and ctx["model"] == "mx"
    assert ctx["app"] is None and ctx["udid"] == "UDID"
    assert ctx["harnesses"] == []  # resolve never handed back a real executor in this stub


# --------------------------------------------------------------------------- full loop with fake sim


APP_FRAME = {"type": "Application", "AXLabel": "Settings",
             "frame": {"x": 0, "y": 0, "width": 402, "height": 874}}


def tree(*labels, ids=()):
    children = [{"AXLabel": label, "type": "Button",
                 "frame": {"x": 0, "y": 100 + i * 50, "width": 402, "height": 44}}
                for i, label in enumerate(labels)]
    children += [{"AXUniqueId": i, "type": "Other",
                  "frame": {"x": 0, "y": 0, "width": 10, "height": 10}} for i in ids]
    return [dict(APP_FRAME, children=children)]


@pytest.fixture
def env(monkeypatch, tmp_path):
    """A scripted fake simulator world; SETTLE_S etc. short-circuited."""
    state = SimpleNamespace(calls=[], locked=False, screen="root",
                            screens={"root": tree("General", "Bluetooth"),
                                     "general": tree("About", "Back"),
                                     "about": tree("Model Name", "iOS Version")},
                            nav={("root", "General"): "general",
                                 ("general", "About"): "about"})
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "evidence")
    monkeypatch.setattr(agent.sim, "resolve", lambda target, developer_dir=None: "UDID")
    monkeypatch.setattr(agent, "Executor", lambda udid, developer_dir: FakeExecutor(state))
    monkeypatch.setattr(agent, "SETTLE_S", 0)
    monkeypatch.setattr(agent, "LAUNCH_SETTLE_S", 0)
    monkeypatch.setattr(agent, "SUCCESS_TIMEOUT", 0)

    @contextmanager
    def exclusive(udid):
        assert udid == "UDID"
        state.locked = True
        try:
            yield
        finally:
            state.locked = False
    monkeypatch.setattr(agent.scenario, "_exclusive", exclusive)
    return state


class FakeExecutor:
    def __init__(self, state):
        self.state = state
        self.calls = state.calls

    def boot(self):
        self.state.calls.append(("boot",))

    def launch(self, bundle):
        self.state.calls.append(("launch", bundle))

    def ui(self):
        if self.state.locked is False:
            raise AssertionError("ui read outside the lock")
        return self.state.screens[self.state.screen]

    def shot(self, path):
        self.state.calls.append(("shot", str(path)))
        Path(path).write_bytes(b"png")

    def act(self, action):
        self.state.calls.append(("act", action["action"], action.get("label")))
        if action["action"] == "tap" and "label" in action:
            nxt = self.state.nav.get((self.state.screen, action["label"]))
            if nxt is None:
                raise RuntimeError(f"no element {action['label']!r}")
            self.state.screen = nxt


def scripted(*replies, harness="mock"):
    calls = []

    def model(prompt, screenshot, workdir):
        calls.append(SimpleNamespace(prompt=prompt, screenshot=screenshot))
        assert screenshot.is_file()
        text = replies[min(len(calls), len(replies)) - 1]
        return agent.ModelReply(text if isinstance(text, str) else json.dumps(text),
                                harness, "m", 0.01)
    model.calls = calls
    return model


def stage(receipt, name):
    return next(s for s in receipt.stages if s.name == name)


def test_agent_run_prompt_history_is_last_five_then_none(env):
    """Step 6 has only the previous 5 step summaries."""
    model = scripted(*([{"action": "wait", "seconds": 0.0, "reason": "r"}] * 5 +
                       [{"action": "done", "reason": "arrived"}]))
    r = agent.run("brief", model_fn=model, max_steps=6)
    assert r.ok
    p6 = model.calls[5].prompt
    for step_no in range(1, 6):
        assert f"step {step_no}: " in p6
    assert "step 6: " not in p6 and "- (none yet)" not in p6


def test_agent_run_step_metadata_records_harnesses(env):
    """Received harness strings are recorded as steps report them."""
    model = scripted({"action": "tap", "label": "General", "reason": "go"},
                     {"action": "done", "reason": "arrived"}, harness="grade-a")
    r = agent.run("open general", model_fn=model, max_steps=2)
    assert stage(r, "step-1").data["harness"] == "grade-a"
    assert r.context["harnesses"] == ["grade-a"]


def test_agent_run_navigations_recorded(env):
    """A real launch/boot path and each action appear in the executor calls."""
    model = scripted({"action": "tap", "label": "General", "reason": "go"},
                     {"action": "tap", "label": "About", "reason": "again"},
                     {"action": "done", "reason": "arrived"})
    r = agent.run("chain", app="com.apple.Preferences", model_fn=model)
    assert r.ok
    assert env.calls[0] == ("boot",) and env.calls[1] == ("launch", "com.apple.Preferences")
    assert ("act", "tap", "General") in env.calls and ("act", "tap", "About") in env.calls


def test_agent_run_action_error_does_not_abort(env):
    """A failing primitive records the step as an error but continues."""
    model = scripted({"action": "tap", "label": "Nonexistent", "reason": "try"},
                     {"action": "done", "reason": "done now"})
    r = agent.run("x", model_fn=model)
    assert stage(r, "step-1").data["result"].startswith("error: RuntimeError: no element")
    assert r.ok


def test_agent_run_stage_detail_format(env):
    """stage.detail is '<action> <target> → <result> [<harness>] — <reason cut at 120>'."""
    model = scripted({"action": "tap", "label": "General", "reason": "open it"}, None)
    r = agent.run("x", model_fn=model, max_steps=1)
    s = stage(r, "step-1")
    assert s.detail.startswith("tap General") and "[mock]" in s.detail and "open it" in s.detail


def test_agent_run_artifacts_are_png(env):
    """Every step leaves a screenshot artefact."""
    model = scripted({"action": "done", "reason": "nothing to do"})
    r = agent.run("g", model_fn=model)
    assert len([p for p in r.artefacts if p.endswith(".png")]) == 1
    model = scripted({"action": "wait", "seconds": 0.0, "reason": "r"},
                     {"action": "done", "reason": "r"})
    r2 = agent.run("g2", model_fn=model, max_steps=2)
    assert len([p for p in r2.artefacts if p.endswith(".png")]) == 2


def test_agent_run_history_excludes_reason(env):
    """Reasons are not replayed into history (only the action keys survive)."""
    model = scripted({"action": "tap", "label": "General", "reason": "the reason"},
                     {"action": "tap", "label": "About", "reason": "next"},
                     {"action": "done", "reason": "ok"})
    agent.run("g", model_fn=model)
    p2 = model.calls[1].prompt
    assert '"label": "General"' in p2 and "the reason" not in p2


def test_agent_run_max_steps_exhausted(env):
    """max_steps is context-echoed and exhausted steps produce 'no done after N steps'."""
    model = scripted({"action": "wait", "seconds": 0.0, "reason": "r"})
    r = agent.run("g", model_fn=model, max_steps=3)
    assert r.context["max_steps"] == 3
    assert "no done after 3 steps" in stage(r, "verdict").detail and r.exit_code == 1


def test_agent_run_one_step_done_with_success(env):
    """done on the first step ends the loop; with --success the screen is checked."""
    model = scripted({"action": "done", "reason": "already fine"})
    r = agent.run("g", model_fn=model, max_steps=5, success="General")
    assert r.exit_code == 0 and stage(r, "verdict").detail == "model done + label='General' present"


def test_agent_run_wrong_success_fails_verdict(env):
    """done against an absent label fails the deterministic check."""
    model = scripted({"action": "done", "reason": "looks done"})
    r = agent.run("g", model_fn=model, max_steps=3, success="Missing")
    v = stage(r, "verdict")
    assert v.status == "failed" and "deterministic check failed" in v.detail
    assert v.data["success_check"] == "label/id='Missing' absent"


def test_agent_run_without_app_no_launch(env):
    """No app: no launch call, boot still happens."""
    model = scripted({"action": "done", "reason": "r"})
    r = agent.run("g", model_fn=model)
    assert ("boot",) in env.calls and not any(c[0] == "launch" for c in env.calls)


def test_agent_run_with_app_launches(env):
    """A bundle id opens the app during boot."""
    model = scripted({"action": "done", "reason": "r"})
    r = agent.run("g", app="com.apple.Preferences", model_fn=model)
    assert ("launch", "com.apple.Preferences") in env.calls
    assert r.context["app"] == "com.apple.Preferences"


def test_agent_run_boot_detail(env):
    """The boot stage records the lock being held."""
    r = agent.run("g", model_fn=scripted({"action": "done", "reason": "r"}))
    assert stage(r, "boot").detail == "simulator lock held; booted"


def test_agent_run_boot_detail_with_bundle(env):
    """With an app the boot detail names it."""
    r = agent.run("g", app="com.apple.Preferences",
                  model_fn=scripted({"action": "done", "reason": "r"}))
    assert stage(r, "boot").detail == "simulator lock held; booted; launched com.apple.Preferences"


def test_agent_run_verdict_claim_only(env):
    """Without --success the verdict passes with the claim-only detail."""
    r = agent.run("g", model_fn=scripted({"action": "done", "reason": "looks done"}))
    v = stage(r, "verdict")
    assert v.status == "passed"
    assert v.detail == "model done (no --success check given: model claim only)"
    assert v.data["unverified"] is True


def test_agent_run_verdict_fail_model_gave_up(env):
    """fail aborts with an AssertionError inside the verdict stage."""
    r = agent.run("g", model_fn=scripted({"action": "fail", "reason": "no avatar"}))
    v = stage(r, "verdict")
    assert v.status == "failed" and "model gave up: no avatar" in v.detail


def test_agent_run_scenario_written_once(env):
    """Each run writes scenario.json into the evidence dir and lists it as an artefact."""
    r = agent.run("open general inc.", model_fn=scripted(
        {"action": "tap", "label": "General", "reason": "go"},
        {"action": "done", "reason": "arrived"}), max_steps=2)
    data = stage(r, "scenario").data
    path = Path(data["path"])
    spec = json.loads(path.read_text())
    assert spec["name"] == "agent-open-general-inc"
    assert data["replay_gaps"] == 0 and data["path"] in r.artefacts
    assert len(spec["steps"]) == 1 and "0 replay gaps" in stage(r, "scenario").detail


def test_agent_run_scenario_slug_capped_to_40(env):
    """Goal slugs longer than 40 chars are cut."""
    r = agent.run("x" * 60, model_fn=scripted({"action": "done", "reason": "fine"}))
    spec = json.loads(Path(stage(r, "scenario").data["path"]).read_text())
    assert spec["name"] == "agent-" + "x" * 40  # the slug is 40 chars BEFORE the prefix


def test_agent_run_all_button_steps_gaps(env):
    """Repeated non-valuable actions each land in replay_gaps."""
    replies = [{"action": "button", "name": "home", "reason": "reset"}] * 3 + \
        [{"action": "done", "reason": "r"}]
    r = agent.run("press home", model_fn=scripted(*replies), max_steps=4)
    sc_stage = stage(r, "scenario")
    assert sc_stage.data["replay_gaps"] == 3 and "3 replay gaps" in sc_stage.detail
    spec = json.loads(Path(sc_stage.data["path"]).read_text())
    assert [g["step"] for g in spec["replay_gaps"]] == [1, 2, 3]


def test_agent_run_failed_step_is_not_in_replay(env):
    """A label tap that fails on the executor leaves no trace in the replay scenario."""
    model = scripted({"action": "tap", "label": "Nonexistent", "reason": "try"},
                     {"action": "done", "reason": "fine"})
    r = agent.run("g", model_fn=model)
    assert r.ok
    spec = json.loads(Path(stage(r, "scenario").data["path"]).read_text())
    assert spec["steps"] == [] and spec["replay_gaps"] == []


def test_agent_run_goal_only_punctuation_slug_falls_back(env):
    """A goal of only punctuation collapses to 'agent'."""
    r = agent.run("!!!", model_fn=scripted({"action": "done", "reason": "fine"}))
    spec = json.loads(Path(stage(r, "scenario").data["path"]).read_text())
    assert spec["name"] == "agent-agent"  # the empty fallback slug is appended to 'agent-'


def test_agent_run_coordinated_tap_creates_replay_gap(env):
    """A coordinate tap action never produces a scenario step."""
    model = scripted({"action": "tap", "x": 100, "y": 200, "reason": "press"},
                     {"action": "done", "reason": "fine"})
    r = agent.run("g", model_fn=model)
    assert r.ok
    spec = json.loads(Path(stage(r, "scenario").data["path"]).read_text())
    assert spec["steps"] == [] and spec["replay_gaps"] == [
        {"step": 1, "action": {"action": "tap", "x": 100, "y": 200, "reason": "press"}}]


def test_agent_run_permalink_of_harnesses(env):
    """Harness names are recorded (deduped/sorted)."""
    r = agent.run("g", model_fn=scripted({"action": "done", "reason": "r"}))
    assert r.context["harnesses"] == ["mock"]


def test_agent_run_invalid_twice_fails_step_and_verdict(env):
    """Two invalid replies fail the step; verdict then reports the abort."""
    r = agent.run("g", model_fn=scripted("nope", '{"action":"tap","id":"z"}',
                                         "nope", '{"action":"tap","id":"z"}'), max_steps=2)
    assert stage(r, "step-1").status == "failed"
    assert "invalid model JSON twice" in stage(r, "step-1").detail


def test_agent_run_scenario_gen_after_fail(env):
    """scenario.json is produced even when the verdict fails."""
    r = agent.run("g", model_fn=scripted({"action": "fail", "reason": "nope"}))
    assert not r.ok and any(p.endswith("scenario.json") for p in r.artefacts)


# --------------------------------------------------------------------------- _ask retry


def test_ask_retry_prompt_mentions_error(tmp_path):
    """A bad first reply gets exactly one retry prompt quoting the error and prior reply."""
    replies = ["not json at all", '{"action":"done","reason":"r"}']
    prompts = []
    log = tmp_path / "log.txt"

    def model(prompt, screenshot, workdir):
        prompts.append(prompt)
        return agent.ModelReply(replies.pop(0), "m", "mock", 0.01)
    action, reply = agent._ask(model, "G", tmp_path / "s.png", tmp_path, log)
    assert action["action"] == "done"
    text = log.read_text()
    assert "### prompt\nG" in text and "### reply (m mock 0.01s)" in text
    assert "### retry after: reply is not a single JSON object" in text
    assert prompts[1].startswith("G") and "Previous reply:\nnot json at all" in prompts[1]
    assert "Reply again with exactly one valid JSON object." in prompts[1]


def test_ask_two_bad_replies(tmp_path):
    """Two invalid replies raise 'invalid model JSON twice' after writing the log."""
    def model(prompt, screenshot, workdir):
        return agent.ModelReply(
            "still bad" if "Previous" not in prompt else "worse", "m", "mock", 0.01)
    with pytest.raises(ValueError) as e:
        agent._ask(model, "G", tmp_path / "s.png", tmp_path, tmp_path / "log.txt")
    assert str(e.value).startswith("invalid model JSON twice: ")
    assert "### retry after" in (tmp_path / "log.txt").read_text()


def test_ask_retry_truncates_prior_reply(tmp_path):
    """The retry quote cuts the old reply at 800 characters."""
    prompts = []

    def model(prompt, screenshot, workdir):
        prompts.append(prompt)
        return agent.ModelReply("y" * 900, "m", "mock", 0.01)
    try:
        agent._ask(model, "P", tmp_path / "s.png", tmp_path, tmp_path / "l.txt")
    except ValueError:
        pass

    assert "y" * 900 not in prompts[1] and "y" * 800 in prompts[1]
    assert "y" * 801 not in prompts[1]


def test_ask_first_reply_success_single_entry(tmp_path):
    """A valid reply writes just one entry."""
    def model(prompt, screenshot, workdir):
        return agent.ModelReply('{"action":"done","reason":"ok"}', "m", "mock", 0.5)
    action, reply = agent._ask(model, "P", tmp_path / "s.png", tmp_path, tmp_path / "l.txt")
    text = (tmp_path / "l.txt").read_text()
    assert "retry after" not in text and action["reason"] == "ok"
    assert "### reply (m mock 0.5s)" in text


# --------------------------------------------------------------------------- argparse wiring


@pytest.fixture
def agent_parser():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    agent.register(sub)
    return parser


def test_register_creates_agent_with_required_goal(agent_parser):
    """agent run requires --goal and defaults sim/max-steps."""
    ns = agent_parser.parse_args(["agent", "run", "--goal", "g"])
    assert ns.goal == "g" and ns.sim == "iphone" and ns.max_steps == 15
    assert ns.harness == "auto" and ns.app is None and ns.success is None
    assert ns.model is None and ns.developer_dir is None


def test_register_parses_every_flag(agent_parser):
    """All agent run options bind to the documented attribute names."""
    ns = agent_parser.parse_args(["agent", "run", "--goal", "g", "--app", "com.x",
                                  "--sim", "ipad", "--max-steps", "3",
                                  "--success", "label:About", "--harness", "claude",
                                  "--model", "m9", "--developer-dir", "/dev/d"])
    assert ns.app == "com.x" and ns.sim == "ipad" and ns.max_steps == 3
    assert ns.success == "label:About" and ns.harness == "claude"
    assert ns.model == "m9" and ns.developer_dir == "/dev/d"


@pytest.mark.parametrize("args", [
    [], ["agent"], ["agent", "run"], ["agent", "run", "--goal"], ["agent", "bogus"],
    ["agent", "run", "--goal", "g", "--harness", "gpt"],
    ["agent", "run", "--goal", "g", "--max-steps", "zz"],
])
def test_register_argparse_errors(agent_parser, args):
    """Missing required args and bad choices exit with code 2."""
    with pytest.raises(SystemExit) as e:
        agent_parser.parse_args(args)
    assert e.value.code == 2


def test_register_help_group_text(agent_parser, capsys):
    """The agent run help lists the natural-language goal phrase and the options."""
    with pytest.raises(SystemExit):
        agent_parser.parse_args(["agent", "--help"])
    out = capsys.readouterr().out
    assert "drive the simulator towards a natural-language goal" in out
    assert "{run}" in out


def test_handler_present(agent_parser):
    """The parsed namespace has a handler callable."""
    ns = agent_parser.parse_args(["agent", "run", "--goal", "g"])
    assert callable(ns.handler)


# --------------------------------------------------------------------------- integration into cli


# INTENDED-CHANGE: the CLI dispatcher is lazy (cli.main imports a group on demand) and has no
# MODULES list or build_parser(); this assembles the same group parser the dispatcher builds.
class AppleParser(argparse.ArgumentParser):
    """argv strictness like the default parser, so bad flags still raise SystemExit."""

    def error(self, message: str):  # type: ignore[override]
        raise SystemExit(f"{self.prog}: error: {message}")


def build_parser():
    parser = AppleParser(prog=cli.PROG, add_help=False)
    subparsers = parser.add_subparsers(dest="group", required=True)
    agent.register(subparsers)
    return parser


# INTENDED-CHANGE: the dispatcher has no MODULES list; the lazy GROUPS mapping replaces it.
def test_agent_registered_in_cli_groups():
    """agent sits in the cli GROUPS mapping, backed by the agent module."""
    assert cli.GROUPS["agent"][0] == "agent"


# INTENDED-CHANGE: build_parser() is gone; the group parser is assembled as cli.main does.
def test_cli_parse_agent_run():
    """The cli group parser wires agent run flags through unchanged."""
    ns = build_parser().parse_args(["agent", "run", "--goal", "g", "--max-steps", "4",
                                    "--success", "About"])
    assert ns.goal == "g" and ns.max_steps == 4 and ns.sim == "iphone" and ns.success == "About"
