"""Deterministic simulator scenarios, with per-step receipts and assertion evidence.

JSON follows CONTRACT.md. A step may also carry an ``assert`` list, so a scenario
can verify intermediate screens before navigating away. ``tap`` optionally accepts
``scroll: up|down`` and ``max_swipes`` for controls in a scrolling root form, or
``if_present: true`` for first-launch permission prompts (reported as skipped if absent).
"""

from __future__ import annotations

import importlib
import json
import math
import shutil
import time
from contextlib import contextmanager
from pathlib import Path

from apple_kit import aqua, governor, locks, xcode_path
from apple_kit.receipt import BlockedError, Receipt

SCENARIOS = Path(__file__).parent / "scenarios"
ACTIONS = {"tap", "type", "swipe", "wait", "launch", "openurl"}
SELECTOR_KEYS = {"label": ("label", "AXLabel"), "id": ("id", "AXUniqueId", "identifier", "accessibilityIdentifier")}


def _sim_module():
    try:
        return importlib.import_module("apple_kit.sim")
    except ModuleNotFoundError as exc:
        if exc.name != "apple_kit.sim":
            raise
        return None


def _number(value, name: str, lower: float = 0, upper: float = 60) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    if not math.isfinite(value) or not lower <= value <= upper:
        raise ValueError(f"{name} must be between {lower} and {upper}")
    return float(value)


def _selector(spec: dict) -> tuple[str, str]:
    keys = [key for key in SELECTOR_KEYS if key in spec]
    if len(keys) != 1 or not isinstance(spec[keys[0]], str) or not spec[keys[0]]:
        raise ValueError("exactly one non-empty label or id is required")
    return keys[0], spec[keys[0]]


def _validate_assertions(specs) -> None:
    if not isinstance(specs, list):
        raise ValueError("assert must be a list")
    for spec in specs:
        if not isinstance(spec, dict) or spec.get("kind") not in ("ui_contains", "screenshot"):
            raise ValueError("assertion kind must be ui_contains or screenshot")
        if spec["kind"] == "ui_contains":
            _selector(spec)
            _number(spec.get("timeout", 10), "assertion timeout")


def _validate_tap(step: dict) -> None:
    _selector(step)
    if "scroll" in step and step["scroll"] not in ("up", "down"):
        raise ValueError("tap scroll must be up or down")
    if type(step.get("if_present", False)) is not bool:
        raise ValueError("tap if_present must be a boolean")
    count = step.get("max_swipes", 12)
    if type(count) is not int or not 0 <= count <= 30:
        raise ValueError("max_swipes must be an integer between 0 and 30")


def _validate_operand(step: dict, app: str) -> None:
    action = step["action"]
    key = {"type": "text", "openurl": "url", "launch": "bundle"}[action]
    value = step.get(key, app if action == "launch" else None)
    if not isinstance(value, str) or not value or (action != "type" and value.startswith("-")):
        raise ValueError(f"{action} needs non-empty {key}")
    if action == "launch" and (not isinstance(step.get("args", []), list) or
                               not all(isinstance(arg, str) for arg in step.get("args", []))):
        raise ValueError("launch args must be a list of strings")


def _validate_step(step: dict, app: str) -> None:
    if not isinstance(step, dict) or step.get("action") not in ACTIONS:
        raise ValueError("unknown scenario action")
    action = step["action"]
    if action == "tap":
        _validate_tap(step)
    elif action in ("type", "openurl", "launch"):
        _validate_operand(step, app)
    elif action == "wait":
        _number(step.get("seconds", 1), "wait seconds")
    elif action == "swipe" and step.get("direction") not in ("up", "down", "left", "right"):
        raise ValueError("swipe direction must be up, down, left or right")
    _validate_assertions(step.get("assert", []))


def _resolve_scenario_path(name: str) -> Path:
    path = Path(name).expanduser()
    if not path.is_file() and len(path.parts) == 1:
        path = SCENARIOS / (name if name.endswith(".json") else f"{name}.json")
    if not path.is_file():
        raise BlockedError(f"scenario not found: {name}")
    return path

def _validate_spec_basics(spec: dict):
    if not isinstance(spec, dict) or not isinstance(spec.get("name"), str) or not spec["name"]:
        raise ValueError("scenario needs a non-empty name")
    if not isinstance(spec.get("app"), str) or not spec["app"] or spec["app"].startswith("-"):
        raise ValueError("scenario app must be a bundle identifier")
    if not isinstance(spec.get("sim", "iphone"), str) or not spec.get("sim", "iphone"):
        raise ValueError("scenario sim must be a non-empty target")

def _validate_spec_steps_and_assertions(spec: dict):
    if not isinstance(spec.get("steps"), list):
        raise ValueError("scenario steps must be a list")
    for step in spec["steps"]:
        _validate_step(step, spec["app"])
    _validate_assertions(spec.get("assert", []))
    if not spec["steps"] and not spec.get("assert"):
        raise ValueError("scenario must contain steps or assertions")

def load(name: str) -> tuple[Path, dict]:
    """Load a bundled name or explicit path; validate everything before using a device."""
    path = _resolve_scenario_path(name)
    spec = json.loads(path.read_text())
    _validate_spec_basics(spec)
    _validate_spec_steps_and_assertions(spec)
    return path.resolve(), spec


def _checked(cmd: list[str], *, developer_dir: str, timeout: float = 60):
    result = aqua.run(cmd, developer_dir=developer_dir, timeout=timeout)
    if result.rc in (125, 127):
        raise BlockedError(result.tail() or f"command unavailable: {cmd[0]}")
    if not result.ok:
        raise RuntimeError(f"rc={result.rc}: {result.tail()[:1000]}")
    return result


def resolve(target: str, developer_dir: str) -> str:
    sim = _sim_module()
    if sim is not None:
        return sim.resolve(target, developer_dir=developer_dir)
    result = _checked(["xcrun", "simctl", "list", "devices", "available", "-j"], developer_dir=developer_dir)
    devices = [d for group in json.loads(result.stdout)["devices"].values() for d in group]
    name = f"kit-{target}" if target in ("iphone", "ipad", "watch") else target
    matches = [d for d in devices if d.get("isAvailable", True) and (d["udid"] == target or d["name"] == name)]
    if len(matches) != 1:
        raise BlockedError(f"simulator {target!r}: expected one available match, found {len(matches)}; run toolchain setup")
    return matches[0]["udid"]


def _contains(tree, key: str, expected: str) -> bool:
    """Match actual label/id fields exactly, never arbitrary JSON substrings."""
    if isinstance(tree, list):
        return any(_contains(node, key, expected) for node in tree)
    if isinstance(tree, dict):
        if any(tree.get(field) == expected for field in SELECTOR_KEYS[key]):
            return True
        return any(_contains(value, key, expected) for value in tree.values() if isinstance(value, (dict, list)))
    return False


def _screen_frame(tree) -> dict:
    frames = []
    pending = list(tree) if isinstance(tree, list) else [tree]
    while pending:
        node = pending.pop()
        if not isinstance(node, dict):
            continue
        frame = node.get("frame")
        if isinstance(frame, dict) and frame.get("width", 0) > 0 and frame.get("height", 0) > 0:
            frames.append(frame)
        pending.extend(node.get("children", node.get("AXChildren", [])) or [])
    if not frames:
        raise BlockedError("UI tree has no screen geometry for swipe")
    # The application root frame is the display. Scroll content frames are larger than the screen
    # and offset, so the largest frame is NOT the screen (it made on-screen controls look hidden).
    roots = [n.get("frame") for n in (tree if isinstance(tree, list) else [tree])
             if isinstance(n, dict) and (n.get("type") == "Application" or n.get("role") == "AXApplication")
             and isinstance(n.get("frame"), dict) and n["frame"].get("width", 0) > 0]
    if roots:
        return roots[0]
    return max(frames, key=lambda frame: frame["width"] * frame["height"])


def _visible(tree, key: str, value: str) -> bool:
    bounds = _screen_frame(tree)
    pending = list(tree) if isinstance(tree, list) else [tree]
    while pending:
        node = pending.pop()
        if not isinstance(node, dict):
            continue
        frame = node.get("frame", {})
        matches = any(node.get(field) == value for field in SELECTOR_KEYS[key])
        if matches and isinstance(frame, dict) and _intersects(frame, bounds):
            return True
        pending.extend(node.get("children", node.get("AXChildren", [])) or [])
    return False


def _intersects(frame: dict, bounds: dict) -> bool:
    x, y, w, h = (frame.get(key, 0) for key in ("x", "y", "width", "height"))
    bx, by, bw, bh = (bounds.get(key, 0) for key in ("x", "y", "width", "height"))
    return w > 0 and h > 0 and x < bx+bw and x+w > bx and y < by+bh and y+h > by


class Driver:
    """Use package B's driver/primitives when present, otherwise route through Aqua.

    Receipt-returning mutating sim verbs take their own non-reentrant locks. The
    scenario already owns the lock, so use the module's lock-free primitives and
    UIDriver rather than nesting those verbs. ``sim ui`` is read-only and safe.
    """

    def __init__(self, udid: str, developer_dir: str):
        self.udid, self.developer_dir = udid, developer_dir
        self.axe = shutil.which("axe") or str(Path("~/.local/bin/axe").expanduser())
        self.sim = _sim_module()
        factory = getattr(self.sim, "AxeDriver", None)
        self.ui_driver = factory(udid, developer_dir=developer_dir) if factory else None

    def simctl(self, *args, timeout=60):
        primitive = getattr(self.sim, "_simctl", None)
        if primitive:
            return primitive(*args, developer_dir=self.developer_dir, timeout=timeout)
        return _checked(["xcrun", "simctl", *args], developer_dir=self.developer_dir, timeout=timeout)

    def ax(self, *args):
        return _checked([self.axe, *map(str, args), "--udid", self.udid], developer_dir=self.developer_dir)

    def boot(self):
        self.simctl("bootstatus", self.udid, "-b", timeout=300)

    def ui(self):
        if self.sim is not None and callable(getattr(self.sim, "ui", None)):
            receipt = self.sim.ui(self.udid, full=True, developer_dir=self.developer_dir)
            if receipt.failed:
                stage = next(stage for stage in receipt.stages if stage.status in ("failed", "blocked"))
                error = BlockedError if stage.status == "blocked" else RuntimeError
                raise error(stage.detail)
            return receipt.context["ui"]
        return json.loads(self.ax("describe-ui").stdout)

    def shot(self, path: Path):
        self.simctl("io", self.udid, "screenshot", str(path))
        if not path.is_file() or path.stat().st_size == 0:
            raise RuntimeError("screenshot command produced no image")

    def swipe(self, direction: str):
        if self.ui_driver:
            self.ui_driver.swipe(direction=direction)
            time.sleep(.5)
            return
        tree = self.ui()
        # AXe reports the application frame; use its geometry for iPhone/iPad.
        frame = _screen_frame(tree)
        w, h = float(frame["width"]), float(frame["height"])
        points = {"up": (w*.5, h*.8, w*.5, h*.3), "down": (w*.5, h*.3, w*.5, h*.8),
                  "left": (w*.8, h*.5, w*.2, h*.5), "right": (w*.2, h*.5, w*.8, h*.5)}
        sx, sy, ex, ey = points[direction]
        x, y = frame.get("x", 0), frame.get("y", 0)
        self.ax("swipe", f"--start-x={max(0, sx+x):.1f}", f"--start-y={max(0, sy+y):.1f}",
                f"--end-x={max(0, ex+x):.1f}", f"--end-y={max(0, ey+y):.1f}", "--post-delay", .5)

    def tap(self, step: dict):
        key, value = _selector(step)
        if step.get("if_present") and not _contains(self.ui(), key, value):
            return False
        if step.get("scroll"):
            for _ in range(step.get("max_swipes", 12)):
                if _visible(self.ui(), key, value):
                    break
                self.swipe(step["scroll"])
        if self.ui_driver:
            self.ui_driver.tap(**{key: value})
            time.sleep(.5)
            return True
        self.ax("tap", f"--{key}", value, "--wait-timeout", 5, "--post-delay", .5)
        return True

    def execute(self, step: dict, app: str):
        action = step["action"]
        if action == "launch":
            # The app accessibility runtime must be on before launch or AXe sees an empty
            # AXApplication; XCUITest teardown resets it, so set it here as `sim launch` does.
            ensure_ax = getattr(self.sim, "_ensure_ax", None)
            if ensure_ax:
                ensure_ax(self.udid, self.developer_dir)
            self.simctl("launch", "--terminate-running-process", self.udid, step.get("bundle", app), *step.get("args", []))
        elif action == "openurl":
            self.simctl("openurl", self.udid, step["url"])
        elif action == "tap":
            return self.tap(step)
        elif action == "type":
            if self.ui_driver:
                self.ui_driver.type(step["text"])
            else:
                _checked([self.axe, "type", "--udid", self.udid, "--", step["text"]], developer_dir=self.developer_dir)
        elif action == "swipe":
            self.swipe(step["direction"])
        else:
            time.sleep(step.get("seconds", 1))


def _shot(receipt: Receipt, driver: Driver, tag: str):
    path = receipt.evidence_dir() / f"{tag}.png"
    driver.shot(path)
    receipt.artefacts.append(str(path))
    return path


def _assert(receipt: Receipt, driver: Driver, spec: dict, tag: str):
    with receipt.stage(tag) as stage:
        if spec["kind"] == "screenshot":
            stage.detail = str(_shot(receipt, driver, tag))
            return
        key, value = _selector(spec)
        deadline = time.monotonic() + spec.get("timeout", 10)
        while True:
            tree = driver.ui()
            matched = _contains(tree, key, value)
            if matched or time.monotonic() >= deadline:
                break
            time.sleep(.25)
        path = receipt.evidence_dir() / f"{tag}-ui.json"
        path.write_text(json.dumps(tree, indent=2))
        receipt.artefacts.append(str(path))
        stage.detail = f"{key}={value!r} present"
        if not matched:
            raise AssertionError(f"{key}={value!r} absent from UI")
    if receipt.failed:
        _failure_shot(receipt, driver, tag)


def _failure_shot(receipt: Receipt, driver: Driver, tag: str):
    path = receipt.evidence_dir() / f"{tag}-failure.png"
    with receipt.stage(f"{tag}-screenshot") as stage:
        try:
            stage.detail = str(_shot(receipt, driver, f"{tag}-failure"))
        finally:
            # A timed-out simctl may still have produced evidence. Retain it while
            # leaving the screenshot stage failed; existence does not turn rc=124 into success.
            if path.is_file() and path.stat().st_size and str(path) not in receipt.artefacts:
                receipt.artefacts.append(str(path))


@contextmanager
def _exclusive(udid: str):
    try:
        with locks.hold(f"sim:{udid}"):
            yield
    except locks.LockTimeout as exc:
        raise BlockedError(str(exc)) from exc


def _execute(receipt: Receipt, driver: Driver, spec: dict):
    with receipt.stage("boot") as stage:
        driver.boot()
        stage.detail = "simulator booted and ready"
    if receipt.failed:
        return
    for index, step in enumerate(spec["steps"], 1):
        tag = f"step-{index}-{step['action']}"
        with receipt.stage(tag) as stage:
            governor.yield_if_device_pending(f"scenario {spec['name']} step {index}")
            delivered = driver.execute(step, spec["app"])
            stage.detail = step.get("id") or step.get("label") or step["action"]
            if delivered is False:
                stage.status, stage.detail = "skipped", f"optional selector absent: {stage.detail}"
        if receipt.failed:
            if stage.status == "failed":
                _failure_shot(receipt, driver, tag)
            return
        for number, assertion in enumerate(step.get("assert", []), 1):
            _assert(receipt, driver, assertion, f"step-{index}-assert-{number}")
            if receipt.failed:
                return
    for number, assertion in enumerate(spec.get("assert", []), 1):
        _assert(receipt, driver, assertion, f"assert-{number}")
        if receipt.failed:
            return


def run(name: str, *, target: str | None = None, developer_dir: str | None = None) -> Receipt:
    receipt = Receipt(command="scenario run")
    with receipt.stage("load") as stage:
        developer_dir = xcode_path.stable_developer_dir(developer_dir)
        receipt.context.update(developer_dir=developer_dir)
        path, spec = load(name)
        receipt.context.update(scenario=spec["name"], path=str(path), app=spec["app"])
        stage.detail = spec["name"]
    if receipt.failed:
        return receipt
    with receipt.stage("resolve") as stage:
        udid = resolve(target or spec.get("sim", "iphone"), developer_dir)
        receipt.context["udid"] = udid
        stage.detail = udid
    if receipt.failed:
        return receipt
    with receipt.stage("run") as stage:
        with _exclusive(udid):
            _execute(receipt, Driver(udid, developer_dir), spec)
        if receipt.failed:
            failure = next(st for st in receipt.stages if st.status in ("failed", "blocked"))
            stage.status, stage.detail = failure.status, f"stopped at {failure.name}"
        else:
            stage.detail = "scenario execution complete"
    return receipt


def register(subparsers) -> None:
    parser = subparsers.add_parser("scenario", help="run deterministic simulator scenarios")
    verbs = parser.add_subparsers(dest="verb", required=True)
    command = verbs.add_parser("run", help="run a bundled scenario name or JSON path")
    command.add_argument("name")
    command.add_argument("--sim", default=None, help="fleet role, name or UDID (default: scenario's sim or iphone)")
    command.add_argument("--developer-dir")
    command.set_defaults(handler=lambda args: run(args.name, target=args.sim, developer_dir=args.developer_dir))
