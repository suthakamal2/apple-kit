"""Unattended computer-use loop for simulator testing, driven by a subscription vision model.

``agent run --goal "<natural language>"`` repeats: observe (compact ``sim ui`` + screenshot) → ask a
subscription harness (``codex exec``, fallback ``claude -p``) for ONE next action as strict JSON →
execute it through the sim primitives → record. It stops on ``done``/``fail``/max steps.

The model's ``done`` is a claim, never a verdict: ``verdict`` passes only when the model said done
AND, if ``--success`` was given, a deterministic ``ui_contains`` check against the live UI tree
passes. Every run writes ``scenario.json`` (the executed actions in scenario v1 form) so a good run
can be promoted to a deterministic regression scenario.

Model access is subscription-only: metered provider keys are stripped from the child environment.
The simulator lock is held for the whole run (like ``scenario run``), because another agent moving
the screen between observe and act would invalidate every step.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

from apple_kit import governor, scenario, sim, xcode_path
from apple_kit.receipt import BlockedError, Receipt

ACTIONS = ("tap", "type", "swipe", "button", "wait", "done", "fail")
DIRECTIONS = ("up", "down", "left", "right")
BUTTONS = ("home", "lock", "siri")
DEFAULT_CODEX_MODEL = "gpt-6.2-sol"
DEFAULT_CLAUDE_MODEL = "claude-sonnet-5-5"
UI_BUDGET = 6000  # bytes of compact a11y JSON shown to the model
HISTORY = 5
SETTLE_S = 0.8
LAUNCH_SETTLE_S = 2.0
SUCCESS_TIMEOUT = 5.0
MODEL_TIMEOUT = 240
# Subscription harnesses only: a metered key in the child environment could silently be used instead.
METERED_ENV = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_AUTH_TOKEN")


class ModelError(RuntimeError):
    """The harness could not produce an answer (missing binary, non-zero exit, timeout)."""


@dataclass
class ModelReply:
    text: str
    harness: str
    model: str
    duration_s: float = 0.0


# A model function receives (prompt, screenshot path, workdir) and returns a ModelReply.
ModelFn = Callable[[str, Path, Path], ModelReply]


# --- harnesses -------------------------------------------------------------------------------------

def _child_env() -> dict:
    env = {k: v for k, v in os.environ.items() if k not in METERED_ENV}
    env.pop("CLAUDECODE", None)  # allow a nested `claude -p` from inside a Claude Code session
    return env


def _run_harness(cmd: list[str], *, cwd: Path, timeout: float) -> subprocess.CompletedProcess:
    if not shutil.which(cmd[0]):
        raise ModelError(f"{cmd[0]} not on PATH")
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), env=_child_env(), stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise ModelError(f"{cmd[0]} timed out after {timeout:.0f}s") from exc
    if proc.returncode:
        tail = (proc.stderr or proc.stdout or "").strip()[-600:]
        raise ModelError(f"{cmd[0]} rc={proc.returncode}: {tail}")
    return proc


def codex_model(model: str = DEFAULT_CODEX_MODEL, timeout: float = MODEL_TIMEOUT) -> ModelFn:
    def call(prompt: str, screenshot: Path, workdir: Path) -> ModelReply:
        out = workdir / f".codex-{time.monotonic_ns()}.txt"
        t0 = time.monotonic()
        try:
            _run_harness(["codex", "exec", "-m", model, "-s", "read-only", "--skip-git-repo-check",
                          "--ephemeral", "-C", str(workdir), "-i", str(screenshot), "-o", str(out), prompt],
                         cwd=workdir, timeout=timeout)
            text = out.read_text() if out.is_file() else ""
        finally:
            out.unlink(missing_ok=True)
        if not text.strip():
            raise ModelError("codex produced no final message")
        return ModelReply(text, "codex", model, round(time.monotonic() - t0, 2))
    return call


def claude_model(model: str = DEFAULT_CLAUDE_MODEL, timeout: float = MODEL_TIMEOUT) -> ModelFn:
    def call(prompt: str, screenshot: Path, workdir: Path) -> ModelReply:
        t0 = time.monotonic()
        full = (f"First use the Read tool to view the simulator screenshot at {screenshot}. "
                f"Do not use any other tool.\n\n{prompt}")
        proc = _run_harness(["claude", "-p", "--model", model, "--output-format", "text",
                             "--allowedTools", "Read", "--add-dir", str(workdir),
                             "--no-session-persistence", full], cwd=workdir, timeout=timeout)
        if not proc.stdout.strip():
            raise ModelError("claude produced no output")
        return ModelReply(proc.stdout, "claude", model, round(time.monotonic() - t0, 2))
    return call


def harness_chain(harness: str = "auto", model: str | None = None) -> ModelFn:
    """``codex`` / ``claude`` / ``auto`` (codex, falling back to claude on a harness error)."""
    if harness == "codex":
        return codex_model(model or DEFAULT_CODEX_MODEL)
    if harness == "claude":
        return claude_model(model or DEFAULT_CLAUDE_MODEL)
    if harness != "auto":
        raise ValueError("harness must be auto, codex or claude")
    primary, fallback = codex_model(model or DEFAULT_CODEX_MODEL), claude_model(DEFAULT_CLAUDE_MODEL)

    def call(prompt: str, screenshot: Path, workdir: Path) -> ModelReply:
        try:
            return primary(prompt, screenshot, workdir)
        except ModelError as first:
            reply = fallback(prompt, screenshot, workdir)
            reply.harness = f"claude (codex failed: {str(first)[:160]})"
            return reply
    return call


# --- prompt and validation ---------------------------------------------------------------------------

SCHEMA = """Reply with ONE JSON object and nothing else. Allowed shapes:
{"action":"tap","label":"<exact accessibility label>","reason":"..."}
{"action":"tap","id":"<exact accessibility identifier>","reason":"..."}
{"action":"tap","x":<number>,"y":<number>,"reason":"..."}   (points, same space as the frames)
{"action":"type","text":"<text for the focused field>","reason":"..."}
{"action":"swipe","direction":"up|down|left|right","reason":"..."}   (up scrolls content down)
{"action":"button","name":"home|lock|siri","reason":"..."}
{"action":"wait","seconds":<0-10>,"reason":"..."}
{"action":"done","reason":"<why the goal is achieved on the CURRENT screen>"}
{"action":"fail","reason":"<why the goal cannot be achieved>"}
Prefer label/id taps over coordinates; if a label/id appears on several elements, tap the centre of its frame.
Say done only if the current screen already satisfies the goal.
Say fail if the goal is impossible or you are stuck; never invent progress."""


def _fit_ui(elements: list[dict], budget: int = UI_BUDGET) -> str:
    text = json.dumps(elements, separators=(",", ":"), ensure_ascii=False)
    if len(text.encode()) <= budget:
        return text
    kept = []
    for element in elements:
        trial = json.dumps([*kept, element], separators=(",", ":"), ensure_ascii=False)
        if len(trial.encode()) > budget - 40:
            break
        kept.append(element)
    return json.dumps(kept, separators=(",", ":"), ensure_ascii=False) + f" /* truncated: {len(kept)}/{len(elements)} elements */"


def build_prompt(goal: str, step: int, max_steps: int, ui_json: str, history: list[dict], screen: list) -> str:
    recent = history[-HISTORY:]
    past = "\n".join(f"- step {h['step']}: {json.dumps(h['action'], ensure_ascii=False)} -> {h['result']}"
                     for h in recent) or "- (none yet)"
    size = f"{screen[2]:.0f}x{screen[3]:.0f} points" if len(screen) == 4 else "unknown"
    return (f"You are driving an iOS simulator to test an app. Choose the single next action.\n\n"
            f"GOAL: {goal}\n\nSTEP: {step} of {max_steps}\nSCREEN SIZE: {size} (the screenshot is at "
            f"device pixel scale; give coordinates in points)\n\n"
            f"ACCESSIBILITY ELEMENTS (compact JSON; label/id are exact selectors):\n{ui_json}\n\n"
            f"LAST ACTIONS AND RESULTS:\n{past}\n\n{SCHEMA}")


ALLOWED_KEYS = {
    "tap": ({"label"}, {"id"}, {"x", "y"}),
    "type": ({"text"},),
    "swipe": ({"direction"},),
    "button": ({"name"},),
    "wait": ({"seconds"}, set()),
    "done": (set(),),
    "fail": (set(),),
}


def _extract_json(text: str) -> dict:
    text = text.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL)
    if fenced:
        text = fenced[1]
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        # Tolerate a short preamble only if exactly one top-level object is present.
        objects = re.findall(r"\{[^{}]*\}", text)
        if len(objects) != 1:
            raise ValueError("reply is not a single JSON object") from None
        value = json.loads(objects[0])
    if not isinstance(value, dict):
        raise ValueError("reply JSON must be an object")
    return value


def _validate_base_fields(action: dict, kind: str):
    if kind not in ACTIONS:
        raise ValueError(f"action must be one of {', '.join(ACTIONS)}")
    reason = action.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("reason must be a non-empty string")
    keys = set(action) - {"action", "reason"}
    if keys not in ALLOWED_KEYS[kind]:
        allowed = " | ".join(sorted("+".join(sorted(s)) or "(none)" for s in ALLOWED_KEYS[kind]))
        raise ValueError(f"{kind} takes fields {allowed}; got {sorted(keys) or 'none'}")

def _validate_string_fields(action: dict):
    for key in ("label", "id", "text"):
        if key in action and (not isinstance(action[key], str) or not action[key]):
            raise ValueError(f"{key} must be a non-empty string")

def _validate_coordinate_fields(action: dict):
    for key in ("x", "y"):
        if key in action:
            v = action[key]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 <= v <= 4000:
                raise ValueError(f"{key} must be a finite number between 0 and 4000")

def _validate_specifics(action: dict, kind: str):
    if kind == "swipe" and action["direction"] not in DIRECTIONS:
        raise ValueError("direction must be up, down, left or right")
    if kind == "button" and action["name"] not in BUTTONS:
        raise ValueError("button name must be home, lock or siri")
    if kind == "wait":
        s = action.get("seconds", 1)
        if isinstance(s, bool) or not isinstance(s, (int, float)) or not 0 <= s <= 10:
            raise ValueError("seconds must be a number between 0 and 10")

def validate_action(text: str) -> dict:
    """Parse and strictly validate one model action. Raises ValueError with a reason."""
    action = _extract_json(text)
    kind = action.get("action")
    _validate_base_fields(action, kind)
    _validate_string_fields(action)
    _validate_coordinate_fields(action)
    _validate_specifics(action, kind)
    return action


# --- simulator side ---------------------------------------------------------------------------------

class Executor:
    """Observe/act on one simulator through the package's lock-free primitives (caller holds the lock)."""

    def __init__(self, udid: str, developer_dir: str):
        self.udid, self.developer_dir = udid, developer_dir
        self.driver = scenario.Driver(udid, developer_dir)

    def boot(self):
        self.driver.boot()

    def launch(self, bundle: str):
        ensure = getattr(sim, "_ensure_ax", None)
        if ensure:
            ensure(self.udid, self.developer_dir)
        self.driver.execute({"action": "launch", "bundle": bundle}, bundle)

    def ui(self):
        return self.driver.ui()

    def shot(self, path: Path):
        self.driver.shot(path)

    def act(self, action: dict) -> None:
        kind = action["action"]
        ui_driver = self.driver.ui_driver
        if kind == "tap" and "x" in action:
            ui_driver.tap(x=action["x"], y=action["y"])
        elif kind == "tap":
            key = "label" if "label" in action else "id"
            self.driver.execute({"action": "tap", key: action[key]}, "")
        elif kind == "type":
            self.driver.execute({"action": "type", "text": action["text"]}, "")
        elif kind == "swipe":
            self.driver.execute({"action": "swipe", "direction": action["direction"]}, "")
        elif kind == "button":
            ui_driver.button(action["name"])
        elif kind == "wait":
            time.sleep(float(action.get("seconds", 1)))
            return
        time.sleep(SETTLE_S)


def _screen(tree) -> list:
    for node in sim._nodes(tree):
        if node.get("type") == "Application" or node.get("role") == "AXApplication":
            frame = sim._frame(node)
            if len(frame) == 4 and frame[2] > 0:
                return frame
    return []


def _success_selector(text: str) -> tuple[str | None, str]:
    for prefix in ("id:", "label:"):
        if text.startswith(prefix):
            return prefix[:-1], text[len(prefix):]
    return None, text


def check_success(executor: Executor, text: str, timeout: float | None = None) -> tuple[bool, str]:
    """Deterministic success: exact label/id match in the live tree (``id:``/``label:`` prefix narrows)."""
    key, value = _success_selector(text)
    keys = [key] if key else ["label", "id"]
    deadline = time.monotonic() + (SUCCESS_TIMEOUT if timeout is None else timeout)
    while True:
        tree = executor.ui()
        hit = next((k for k in keys if scenario._contains(tree, k, value)), None)
        if hit or time.monotonic() >= deadline:
            return bool(hit), (f"{hit}={value!r} present" if hit else f"{'/'.join(keys)}={value!r} absent")
        time.sleep(0.5)


# --- replayable scenario ----------------------------------------------------------------------------

def to_scenario(name: str, app: str | None, target: str, executed: list[dict], success: str | None) -> dict:
    """Executed actions in scenario v1 form. Coordinate taps and hardware buttons have no v1 step and
    are listed under ``replay_gaps`` (the scenario is then not a faithful replay until edited)."""
    steps, gaps = [], []
    if app:
        steps.append({"action": "launch"})
        steps.append({"action": "wait", "seconds": 2})
    for entry in executed:
        action = entry["action"]
        kind = action["action"]
        if kind == "tap" and ("label" in action or "id" in action):
            key = "label" if "label" in action else "id"
            steps.append({"action": "tap", key: action[key]})
        elif kind == "type":
            steps.append({"action": "type", "text": action["text"]})
        elif kind == "swipe":
            steps.append({"action": "swipe", "direction": action["direction"]})
        elif kind == "wait":
            steps.append({"action": "wait", "seconds": action.get("seconds", 1)})
        else:
            gaps.append({"step": entry["step"], "action": action})
    spec = {"name": name, "app": app or "com.apple.springboard", "sim": target, "steps": steps,
            "assert": [], "replay_gaps": gaps, "generated_by": "apple agent run"}
    if success:
        key, value = _success_selector(success)
        spec["assert"].append({"kind": "ui_contains", (key or "label"): value})
    spec["assert"].append({"kind": "screenshot"})
    return spec


# --- the loop ---------------------------------------------------------------------------------------

@dataclass
class _State:
    history: list[dict] = field(default_factory=list)
    executed: list[dict] = field(default_factory=list)
    harnesses: list[str] = field(default_factory=list)
    final: dict | None = None


def _ask(model_fn: ModelFn, prompt: str, shot: Path, workdir: Path, log: Path) -> tuple[dict, ModelReply]:
    reply = model_fn(prompt, shot, workdir)
    entries = [f"### prompt\n{prompt}\n\n### reply ({reply.harness} {reply.model} {reply.duration_s}s)\n{reply.text}"]
    try:
        action = validate_action(reply.text)
    except ValueError as error:
        retry = (f"{prompt}\n\nYour previous reply was invalid ({error}). Previous reply:\n{reply.text[:800]}\n"
                 "Reply again with exactly one valid JSON object.")
        reply = model_fn(retry, shot, workdir)
        entries.append(f"### retry after: {error}\n### reply ({reply.harness} {reply.duration_s}s)\n{reply.text}")
        try:
            action = validate_action(reply.text)
        except ValueError as second:
            log.write_text("\n\n".join(entries))
            raise ValueError(f"invalid model JSON twice: {second}") from second
    log.write_text("\n\n".join(entries))
    return action, reply


def _step(receipt: Receipt, ex: Executor, model_fn: ModelFn, goal: str, n: int, max_steps: int, st: _State):
    evidence = receipt.evidence_dir()
    with receipt.stage(f"step-{n}") as stage:
        governor.yield_if_device_pending(f"agent step {n}")
        t0 = time.monotonic()
        tree = ex.ui()
        compact = sim.compact_tree(tree)
        (evidence / f"step-{n}-ui.json").write_text(json.dumps(compact, indent=1, ensure_ascii=False))
        shot = evidence / f"step-{n}.png"
        ex.shot(shot)
        receipt.artefacts.append(str(shot))
        observe_s = time.monotonic() - t0
        prompt = build_prompt(goal, n, max_steps, _fit_ui(compact), st.history, _screen(tree))
        log = evidence / f"step-{n}-model.txt"
        receipt.artefacts.append(str(log))
        t1 = time.monotonic()
        action, reply = _ask(model_fn, prompt, shot, evidence, log)
        model_s = time.monotonic() - t1
        st.harnesses.append(reply.harness)
        stage.data.update(action=action, reason=action["reason"], harness=reply.harness, model=reply.model,
                          observe_s=round(observe_s, 2), model_s=round(model_s, 2))
        result = "ok"
        t2 = time.monotonic()
        if action["action"] in ("done", "fail"):
            st.final = action
            result = action["action"]
        else:
            try:
                ex.act(action)
                st.executed.append({"step": n, "action": action})
            except BlockedError:
                raise
            except Exception as error:
                result = f"error: {type(error).__name__}: {str(error)[:200]}"
        stage.data.update(result=result, act_s=round(time.monotonic() - t2, 2))
        st.history.append({"step": n, "action": {k: v for k, v in action.items() if k != "reason"}, "result": result})
        target = action.get("label") or action.get("id") or action.get("text") or action.get("direction") \
            or action.get("name") or (f"({action['x']},{action['y']})" if "x" in action else "")
        stage.detail = f"{action['action']} {target} → {result} [{reply.harness}] — {action['reason'][:120]}".strip()


def _verdict(receipt: Receipt, ex: Executor, st: _State, success: str | None, max_steps: int):
    with receipt.stage("verdict") as stage:
        claim = (st.final or {}).get("action")
        stage.data.update(model_claim=claim or "none", harnesses=sorted(set(st.harnesses)))
        if receipt.failed and claim is None:
            if any(s.status == "blocked" for s in receipt.stages):
                raise BlockedError("loop blocked before the model reached a conclusion")
            raise RuntimeError("loop aborted before the model reached a conclusion")
        if claim == "fail":
            raise AssertionError(f"model gave up: {st.final['reason']}")
        if claim != "done":
            raise AssertionError(f"no done after {max_steps} steps")
        if success:
            ok, detail = check_success(ex, success)
            stage.data["success_check"] = detail
            if not ok:
                raise AssertionError(f"model claimed done but deterministic check failed: {detail}")
            stage.detail = f"model done + {detail}"
        else:
            stage.detail = "model done (no --success check given: model claim only)"
            stage.data["unverified"] = True


def _write_scenario(receipt: Receipt, app, target, st: _State, success, goal):
    with receipt.stage("scenario") as stage:
        slug = re.sub(r"[^a-z0-9]+", "-", goal.lower()).strip("-")[:40] or "agent"
        spec = to_scenario(f"agent-{slug}", app, target, st.executed, success)
        path = receipt.evidence_dir() / "scenario.json"
        path.write_text(json.dumps(spec, indent=2, ensure_ascii=False))
        receipt.artefacts.append(str(path))
        scenario.load(str(path))  # proves the file is a loadable scenario
        stage.data.update(path=str(path), replay_gaps=len(spec["replay_gaps"]))
        stage.detail = f"{len(spec['steps'])} steps, {len(spec['replay_gaps'])} replay gaps → {path}"


def resolve_app(app: str | None) -> str | None:
    if not app or "." in app:
        return app
    from apple_kit.device import app_cfg  # apple.toml app registry, only for plain slugs
    return app_cfg(app)["bundle"]


def run(goal: str, *, app: str | None = None, target: str = "iphone", max_steps: int = 15,
        success: str | None = None, model_fn: ModelFn | None = None, harness: str = "auto",
        model: str | None = None, developer_dir: str | None = None) -> Receipt:
    receipt = Receipt(command="agent run")
    receipt.context.update(goal=goal, max_steps=max_steps, success=success, harness=harness, model=model)
    with receipt.stage("resolve") as stage:
        developer_dir = xcode_path.stable_developer_dir(developer_dir)
        receipt.context["developer_dir"] = developer_dir
        if not goal.strip():
            raise ValueError("goal must be non-empty")
        if not 1 <= max_steps <= 50:
            raise ValueError("max-steps must be between 1 and 50")
        model_fn = model_fn or harness_chain(harness, model)
        bundle = resolve_app(app)
        udid = sim.resolve(target, developer_dir=developer_dir)
        receipt.context.update(app=bundle, udid=udid)
        stage.detail = f"{bundle or '(current screen)'} on {udid}"
    if receipt.failed:
        return receipt
    st = _State()
    with ExitStack() as stack:
        ex = None
        with receipt.stage("boot") as stage:
            stack.enter_context(scenario._exclusive(udid))
            ex = Executor(udid, developer_dir)
            ex.boot()
            if bundle:
                ex.launch(bundle)
                time.sleep(LAUNCH_SETTLE_S)
            stage.detail = f"simulator lock held; booted; launched {bundle}" if bundle else "simulator lock held; booted"
        if not receipt.failed:
            for n in range(1, max_steps + 1):
                _step(receipt, ex, model_fn, goal, n, max_steps, st)
                if receipt.failed or st.final:
                    break
            _verdict(receipt, ex, st, success, max_steps)
    _write_scenario(receipt, bundle, target, st, success, goal)
    receipt.context["harnesses"] = sorted(set(st.harnesses))
    return receipt


def register(subparsers) -> None:
    group = subparsers.add_parser("agent", help="unattended computer-use loop via a subscription vision model")
    verbs = group.add_subparsers(dest="verb", required=True)
    command = verbs.add_parser("run", help="drive the simulator towards a natural-language goal")
    command.add_argument("--goal", required=True)
    command.add_argument("--app", help="bundle id or apple.toml app slug to launch first")
    command.add_argument("--sim", default="iphone")
    command.add_argument("--max-steps", type=int, default=15)
    command.add_argument("--success", help="exact label or id that must be present (prefix id:/label: to narrow)")
    command.add_argument("--harness", choices=("auto", "codex", "claude"), default="auto")
    command.add_argument("--model", help=f"model for the chosen harness (codex default {DEFAULT_CODEX_MODEL})")
    command.add_argument("--developer-dir")
    command.set_defaults(handler=lambda a: run(a.goal, app=a.app, target=a.sim, max_steps=a.max_steps,
                                               success=a.success, harness=a.harness, model=a.model,
                                               developer_dir=a.developer_dir))
