"""Simulator primitives, with all Apple tools executed in the Aqua domain.

Public verbs return receipts; UIDriver is the replaceable accessibility interface.
Live acceptance uses the CLI. Unit tests mock Aqua and remain runnable on Linux.
"""

from __future__ import annotations

import argparse
import importlib
import json
import math
import os
import plistlib
import re
import time
import shutil
import struct
import sys
import tempfile
import uuid
from abc import ABC, abstractmethod
from contextlib import ExitStack, contextmanager
from pathlib import Path

from apple_kit import aqua, governor, locks, project, xcode_path
from apple_kit.receipt import BlockedError, Receipt

ROLES = ("iphone", "ipad", "watch")
REC_ROOT = Path("~/Library/Caches/apple-kit/rec").expanduser()
DD_ROOT = Path("~/Library/Caches/apple-kit/dd").expanduser()


def _developer_dir(value=None):
    return xcode_path.stable_developer_dir(value)


def _run(cmd, *, developer_dir=None, timeout=120, **kwargs):
    result = aqua.run(cmd, developer_dir=_developer_dir(developer_dir), timeout=timeout, **kwargs)
    environmental = ("invalid active developer path", "invalid DEVELOPER_DIR path",
                     "unable to get developer directory", "No space left on device")
    if result.rc in (125, 127) or (result.rc and any(text in result.stderr for text in environmental)):
        raise BlockedError(result.tail() or "Aqua tool unavailable")
    if result.rc:
        raise RuntimeError(f"rc={result.rc}: {result.tail() or 'command failed'}")
    return result


def _evidence(r):
    # W0's evidence directory has second resolution. Use a unique child so two
    # simultaneous simulator receipts cannot overwrite each other's artefacts.
    identifier = r.context.setdefault("evidence_id", uuid.uuid4().hex[:12])
    path = r.evidence_dir() / identifier
    path.mkdir(parents=True, exist_ok=True)
    return path


def _simctl(*args, **kwargs):
    return _run(["xcrun", "simctl", *map(str, args)], **kwargs)


def _devices(developer_dir=None):
    raw = json.loads(_simctl("list", "devices", "-j", developer_dir=developer_dir).stdout)
    return [d for group in raw["devices"].values() for d in group]


def _matching(devices, target):
    return [d for d in devices if d.get("name") == target or d["udid"].lower() == target.lower()]


def resolve(target: str = "iphone", *, developer_dir=None) -> str:
    """Resolve a fleet role, exact name or UDID, refusing ambiguous/unavailable devices."""
    name = f"kit-{target}" if target in ROLES else target
    matches = _matching(_devices(developer_dir), name)
    if not matches and target in ROLES:
        try:
            toolchain = importlib.import_module("apple_kit.toolchain")
        except ModuleNotFoundError as exc:
            if exc.name != "apple_kit.toolchain":
                raise
            raise BlockedError("run `apple toolchain setup`") from None
        toolchain.ensure_fleet()
        matches = _matching(_devices(developer_dir), name)
    if not matches:
        raise BlockedError(f"simulator {name!r} unavailable; run `apple toolchain setup`")
    if len(matches) != 1:
        raise BlockedError(f"simulator name {name!r} is ambiguous; use a UDID")
    device = matches[0]
    if not device.get("isAvailable", True):
        raise BlockedError(f"simulator {name!r} runtime unavailable")
    return device["udid"]


def _device(udid, developer_dir=None):
    matches = _matching(_devices(developer_dir), udid)
    if not matches or not matches[0].get("isAvailable", True):
        raise BlockedError(f"simulator {udid} unavailable")
    return matches[0]


def _booted(udid, developer_dir=None):
    if _device(udid, developer_dir).get("state") != "Booted":
        raise BlockedError(f"simulator {udid} is not booted; run `apple sim boot`")


@contextmanager
def _hold(udid):
    try:
        with locks.hold(f"sim:{udid}"):
            yield
    except locks.LockTimeout as exc:
        raise BlockedError(str(exc)) from exc


def _receipt(verb, target, action, *, developer_dir=None, mutating=True):
    r = Receipt(f"sim {verb}")
    with r.stage("resolve") as st:
        # Inside the stage, so a missing Xcode becomes a blocked receipt, not a traceback.
        r.context["developer_dir"] = _developer_dir(developer_dir)
        udid = resolve(target, developer_dir=developer_dir)
        r.context["udid"] = udid
        st.detail = udid
    if r.failed:
        return r
    with r.stage(verb) as st:
        if mutating:
            with _hold(udid):
                action(r, st, udid)
        else:
            action(r, st, udid)
    return r


def boot(target="iphone", *, developer_dir=None):
    def action(r, st, udid):
        already = _device(udid, developer_dir).get("state") == "Booted"
        if not already:
            booted = [d["udid"] for d in _devices(developer_dir) if d.get("state") == "Booted"]
            stopped = governor.room_for_sim(
                udid, booted, lambda other: _simctl("shutdown", other, developer_dir=developer_dir))
            st.data.update(stopped_idle_sims=stopped, admit_wait_s=round(governor.admit("sim boot"), 1))
            _simctl("boot", udid, developer_dir=developer_dir)
        _simctl("bootstatus", udid, "-b", developer_dir=developer_dir, timeout=300)
        _booted(udid, developer_dir)
        st.detail = "already booted; bootstatus ready" if already else "booted; bootstatus ready"
    return _receipt("boot", target, action, developer_dir=developer_dir)


def shutdown(target="iphone", *, developer_dir=None):
    def action(r, st, udid):
        if _device(udid, developer_dir).get("state") != "Shutdown":
            _simctl("shutdown", udid, developer_dir=developer_dir)
        if _device(udid, developer_dir).get("state") != "Shutdown":
            raise RuntimeError("shutdown did not reach Shutdown state")
        st.detail = "shutdown"
    return _receipt("shutdown", target, action, developer_dir=developer_dir)


def erase(target="iphone", *, developer_dir=None):
    def action(r, st, udid):
        device = _device(udid, developer_dir)
        if not device.get("name", "").startswith("kit-"):
            raise BlockedError("erase is restricted to simulators named kit-*")
        if device.get("state") != "Shutdown":
            _simctl("shutdown", udid, developer_dir=developer_dir)
        _simctl("erase", udid, developer_dir=developer_dir)
        st.detail = f"erased {device['name']}"
    return _receipt("erase", target, action, developer_dir=developer_dir)


def _install(udid, path, developer_dir=None):
    path = Path(path).expanduser().resolve()
    if not path.is_dir() or path.suffix != ".app":
        raise BlockedError(f"app bundle unavailable: {path}")
    _booted(udid, developer_dir)
    _simctl("install", udid, path, developer_dir=developer_dir)
    return str(path)


def install(path, target="iphone", *, developer_dir=None):
    def action(r, st, udid):
        st.detail = _install(udid, path, developer_dir)
    return _receipt("install", target, action, developer_dir=developer_dir)


_AX_READY: set[str] = set()


def _ensure_ax(udid, developer_dir=None):
    """Turn on the simulator's app accessibility runtime. Without it AXe sees third-party apps as an
    empty AXApplication node (0 children, zero frame); Apple's own apps are unaffected. Takes effect for
    apps launched afterwards, so it runs before every launch (idempotent, once per process)."""
    if udid in _AX_READY:
        return
    for key in ("AccessibilityEnabled", "ApplicationAccessibilityEnabled"):
        _simctl("spawn", udid, "defaults", "write", "com.apple.Accessibility", key, "-bool", "true",
                developer_dir=developer_dir)
    _AX_READY.add(udid)


def running_pid(udid, bundle, developer_dir=None) -> int | None:
    """PID of ``bundle`` per the simulator's launchd, or None if not running."""
    out = _simctl("spawn", udid, "launchctl", "list", developer_dir=developer_dir).stdout
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and f"UIKitApplication:{bundle}[" in parts[2] and parts[0].isdigit():
            return int(parts[0])
    return None


def _launch(udid, bundle, args=(), developer_dir=None):
    _booted(udid, developer_dir)
    _ensure_ax(udid, developer_dir)
    result = _simctl("launch", udid, bundle, *args, developer_dir=developer_dir)
    match = re.search(r":\s*(\d+)\s*$", result.stdout)
    if not match:
        raise RuntimeError(f"launch returned no PID: {result.stdout.strip()}")
    return int(match[1])


def launch(bundle, target="iphone", *, args=(), developer_dir=None):
    def action(r, st, udid):
        pid = _launch(udid, bundle, args, developer_dir)
        r.context.update(bundle=bundle, pid=pid)
        st.data["pid"] = pid
        st.detail = f"{bundle} pid={pid}"
    return _receipt("launch", target, action, developer_dir=developer_dir)


def _simple(verb, operands, target, developer_dir=None):
    def action(r, st, udid):
        _booted(udid, developer_dir)
        _simctl(verb, udid, *operands, developer_dir=developer_dir)
        st.detail = " ".join(map(str, operands))
    return _receipt(verb, target, action, developer_dir=developer_dir)


def terminate(bundle, target="iphone", *, developer_dir=None):
    return _simple("terminate", [bundle], target, developer_dir)


def openurl(url, target="iphone", *, developer_dir=None):
    return _simple("openurl", [url], target, developer_dir)


def location(lat, lon, target="iphone", *, developer_dir=None):
    def action(r, st, udid):
        if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError("latitude/longitude must be finite and within ±90/±180")
        _booted(udid, developer_dir)
        _simctl("location", udid, "set", f"{lat},{lon}", developer_dir=developer_dir)
        st.detail = f"{lat},{lon}"
    return _receipt("location", target, action, developer_dir=developer_dir)


def appearance(style, target="iphone", *, developer_dir=None):
    def action(r, st, udid):
        if style not in ("light", "dark"):
            raise ValueError("appearance must be light or dark")
        _booted(udid, developer_dir)
        _simctl("ui", udid, "appearance", style, developer_dir=developer_dir)
        st.detail = style
    return _receipt("appearance", target, action, developer_dir=developer_dir)


def _frame(node):
    frame = node.get("frame", node.get("AXFrame", []))
    if isinstance(frame, dict):
        return [frame.get(k, 0) for k in ("x", "y", "width", "height")]
    if isinstance(frame, (list, tuple)) and len(frame) == 4:
        return list(frame)
    if isinstance(frame, str):
        numbers = re.findall(r"-?\d+(?:\.\d+)?", frame)
        if len(numbers) == 4:
            return [float(n) for n in numbers]
    return []


def _nodes(raw):
    pending = list(reversed(raw if isinstance(raw, list) else [raw]))
    while pending:
        node = pending.pop()
        if not isinstance(node, dict):
            continue
        children = node.get("children", node.get("AXChildren", [])) or []
        pending.extend(reversed(children))
        yield node


def compact_tree(raw) -> list[dict]:
    """Flatten AXe's tree, retaining controls and discarding empty/decorative containers."""
    result, seen = [], set()
    for node in _nodes(raw):
        label = (node.get("AXLabel", node.get("label")) or "").strip()
        identifier = node.get("AXUniqueId", node.get("id")) or ""
        role = node.get("type", node.get("AXRole", node.get("role", ""))) or ""
        value = node.get("AXValue", node.get("value"))
        frame = [round(n, 2) for n in _frame(node)]
        if not (label or identifier or value not in (None, "")):
            if role.lower() not in ("button", "textfield", "switch", "slider") or not any(frame):
                continue
        element = {"label": label, "id": identifier, "role": role, "value": value,
                   "frame": frame, "enabled": node.get("enabled", node.get("AXEnabled", True))}
        key = json.dumps(element, sort_keys=True)
        if key not in seen:
            seen.add(key)
            result.append(element)
    return result


class UIDriver(ABC):
    @abstractmethod
    def describe(self, full: bool = False): ...

    @abstractmethod
    def tap(self, *, label=None, id=None, x=None, y=None): ...

    @abstractmethod
    def type(self, text): ...

    @abstractmethod
    def swipe(self, *, direction=None, coords=None): ...

    @abstractmethod
    def button(self, name): ...

    @abstractmethod
    def screenshot(self, path): ...


class AxeDriver(UIDriver):
    def __init__(self, udid, *, developer_dir=None):
        self.udid, self.developer_dir = udid, developer_dir
        self.executable = shutil.which("axe")
        if not self.executable:
            path = Path("~/.local/bin/axe").expanduser()
            if path.is_file() and os.access(path, os.X_OK):
                self.executable = str(path)
        if not self.executable:
            raise BlockedError("AXe unavailable; install axe or provide ~/.local/bin/axe")

    def _axe(self, verb, *args):
        return _run([self.executable, verb, *map(str, args), "--udid", self.udid],
                    developer_dir=self.developer_dir, timeout=60)

    def describe(self, full: bool = False):
        raw = json.loads(self._axe("describe-ui").stdout)
        return raw if full else compact_tree(raw)

    def tap(self, *, label=None, id=None, x=None, y=None):
        coordinate = x is not None or y is not None
        if sum((label is not None, id is not None, coordinate)) != 1:
            raise ValueError("choose one of label, id or x/y")
        if coordinate and (x is None or y is None):
            raise ValueError("both x and y are required")
        args = ["-x", x, "-y", y] if coordinate else ["--label", label] if label is not None else ["--id", id]
        # AXe's default (automatic) style uses FBSimulator tapAt for most targets, which can leave a
        # SwiftUI text field unfocused so typed text is dropped; a physical touch down/up focuses it.
        return self._axe("tap", *args, "--tap-style", "physical")

    def type(self, text):
        # Place positional text after -- to preserve leading dashes as literal input.
        return _run([self.executable, "type", "--udid", self.udid, "--", text],
                    developer_dir=self.developer_dir, timeout=60)

    def swipe(self, *, direction=None, coords=None):
        if (direction is None) == (coords is None):
            raise ValueError("choose direction or four coordinates")
        if direction is not None:
            if direction not in ("up", "down", "left", "right"):
                raise ValueError("invalid swipe direction")
            nodes = _nodes(self.describe(full=True))
            roots = [_frame(e) for e in nodes if (e.get("role") == "AXApplication" or e.get("type") == "Application") and len(_frame(e)) == 4
                     and _frame(e)[2] > 0 and _frame(e)[3] > 0]
            frames = roots or [f for f in (_frame(e) for e in nodes) if len(f) == 4 and f[0] >= 0 and f[1] >= 0]
            if not frames:
                raise BlockedError("AXe returned no screen geometry; specify swipe coordinates")
            # The application root frame is the display in points. Scroll content frames can extend
            # off-screen (negative origin), so never derive the gesture from the largest frame.
            x, y, w, h = roots[0] if roots else max(frames, key=lambda f: f[2] * f[3])
            pairs = {"up": (.5, .75, .5, .25), "down": (.5, .25, .5, .75),
                     "left": (.75, .5, .25, .5), "right": (.25, .5, .75, .5)}
            sx, sy, ex, ey = pairs[direction]
            coords = (x + w * sx, y + h * sy, x + w * ex, y + h * ey)
        if len(coords) != 4:
            raise ValueError("swipe requires four coordinates")
        sx, sy, ex, ey = (max(0.0, float(v)) for v in coords)
        # --flag=value form: a negative or odd value must never be parsed as another option.
        return self._axe("swipe", f"--start-x={sx:.1f}", f"--start-y={sy:.1f}", f"--end-x={ex:.1f}",
                         f"--end-y={ey:.1f}")

    def button(self, name):
        if name not in ("home", "lock", "siri"):
            raise ValueError("button must be home, lock or siri")
        return self._axe("button", name)

    def screenshot(self, path):
        path = Path(path).expanduser().resolve()
        _capture(path, lambda p: self._axe("screenshot", "--output", p))
        return str(path)


def ui(target="iphone", *, full=False, developer_dir=None):
    def action(r, st, udid):
        _booted(udid, developer_dir)
        driver = AxeDriver(udid, developer_dir=developer_dir)
        # Just after a launch or boot the AX translation service can be not yet ready and AXe
        # fails with "No translation object returned"; it clears within seconds, so retry it.
        for attempt in range(5):
            try:
                tree = driver.describe(full)
                break
            except RuntimeError as exc:
                if "No translation object" not in str(exc) or attempt == 4:
                    raise
                time.sleep(2)
        # A freshly launched app exposes an empty AXApplication node for a few seconds.
        for _ in range(4):
            if full or tree:
                break
            time.sleep(2)
            tree = driver.describe(full)
        r.context["ui"] = tree
        if not full:
            st.data["element_count"] = len(tree)
        st.detail = "raw accessibility tree" if full else f"{len(tree)} compact elements"
    return _receipt("ui", target, action, developer_dir=developer_dir, mutating=False)


def _interaction(verb, target, developer_dir, **kwargs):
    def action(r, st, udid):
        _booted(udid, developer_dir)
        driver = AxeDriver(udid, developer_dir=developer_dir)
        getattr(driver, verb)(**kwargs)
        st.detail = "input delivered"
    return _receipt(verb, target, action, developer_dir=developer_dir)


def tap(target="iphone", *, label=None, id=None, x=None, y=None, developer_dir=None):
    return _interaction("tap", target, developer_dir, label=label, id=id, x=x, y=y)


def type_text(text, target="iphone", *, developer_dir=None):
    return _interaction("type", target, developer_dir, text=text)


def swipe(target="iphone", *, direction=None, coords=None, developer_dir=None):
    return _interaction("swipe", target, developer_dir, direction=direction, coords=coords)


def button(name, target="iphone", *, developer_dir=None):
    return _interaction("button", target, developer_dir, name=name)


def _file_exists(path):
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError(f"tool produced no nonempty artefact: {path}")


def _capture(path, capture):
    """Verify a fresh output before replacing a caller's existing screenshot."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.stem}-{uuid.uuid4().hex}{path.suffix}")
    try:
        capture(temporary)
        _file_exists(temporary)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def shot(target="iphone", *, out=None, developer_dir=None):
    def action(r, st, udid):
        _booted(udid, developer_dir)
        path = Path(out).expanduser().resolve() if out else _evidence(r) / "screenshot.png"
        _capture(path, lambda p: _simctl("io", udid, "screenshot", p, developer_dir=developer_dir))
        r.artefacts.append(str(path))
        st.detail = str(path)
    return _receipt("shot", target, action, developer_dir=developer_dir)


# This helper itself runs via Aqua. A detached recorder survives the broker request;
# subsequent stop requests verify process identity before signalling only that PID.
_RECORD_HELPER = r'''
import json, os, signal, subprocess, sys, time
from pathlib import Path
mode, state_path, udid, output = sys.argv[1:]
state_path = Path(state_path)
def identity(pid):
    r = subprocess.run(["ps", "-p", str(pid), "-o", "lstart=", "-o", "args="], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""
def alive(pid):
    r = subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True)
    return r.returncode == 0 and not r.stdout.strip().startswith("Z")
def blocked(detail):
    print(json.dumps({"blocked": detail})); sys.exit(2)
if mode == "start":
    if state_path.exists():
        blocked("recording pidfile already exists; run `apple sim record stop`")
    log = output + ".log"
    cmd = ["xcrun", "simctl", "io", udid, "recordVideo", "--codec=h264", output]
    with open(log, "wb") as f:
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=f, stderr=f, start_new_session=True)
    state = {"pid": p.pid, "udid": udid, "path": output, "log": log, "identity": identity(p.pid)}
    temporary = state_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state)); temporary.replace(state_path)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if p.poll() is not None:
            state_path.unlink(missing_ok=True)
            raise RuntimeError(Path(log).read_text(errors="replace"))
        if "Recording started" in Path(log).read_text(errors="replace"):
            state["identity"] = identity(p.pid)
            state_path.write_text(json.dumps(state))
            print(json.dumps(state)); sys.exit(0)
        time.sleep(.1)
    p.send_signal(signal.SIGINT)
    try: p.wait(timeout=10)
    except subprocess.TimeoutExpired: pass
    if p.poll() is not None: state_path.unlink(missing_ok=True)
    raise RuntimeError("recordVideo did not report Recording started within 20s; " + log)
else:
    if not state_path.exists(): blocked("no recording pidfile for this simulator")
    state = json.loads(state_path.read_text())
    if state["udid"] != udid: blocked("recording pidfile simulator mismatch")
    pid = int(state["pid"])
    if alive(pid):
        if not state.get("identity") or identity(pid) != state["identity"]:
            blocked("recorder PID identity changed; refusing to signal another process")
        os.kill(pid, signal.SIGINT)
        deadline = time.monotonic() + 30
        while alive(pid) and time.monotonic() < deadline: time.sleep(.1)
        if alive(pid): raise RuntimeError("recorder did not exit after SIGINT")
    print(json.dumps(state))
'''


def _mp4_complete(path):
    _file_exists(path)
    atoms = set()
    size = path.stat().st_size
    with path.open("rb") as stream:
        while stream.tell() < size:
            start = stream.tell()
            header = stream.read(8)
            if len(header) != 8:
                break
            length, kind = struct.unpack(">I4s", header)
            if length == 1:
                extra = stream.read(8)
                if len(extra) != 8:
                    break
                length = struct.unpack(">Q", extra)[0]
            elif length == 0:
                length = size - start
            if length < stream.tell() - start or start + length > size:
                break
            atoms.add(kind)
            stream.seek(start + length)
    if not {b"ftyp", b"moov", b"mdat"}.issubset(atoms):
        raise RuntimeError(f"recording MP4 is not finalised: {path}")


def record(mode, target="iphone", *, developer_dir=None):
    def action(r, st, udid):
        if mode not in ("start", "stop"):
            raise ValueError("record mode must be start or stop")
        if mode == "start":
            _booted(udid, developer_dir)
        REC_ROOT.mkdir(parents=True, exist_ok=True)
        pidfile = REC_ROOT / f"{udid}.json"
        output = _evidence(r) / "recording.mp4" if mode == "start" else ""
        result = aqua.run([sys.executable, "-c", _RECORD_HELPER, mode, str(pidfile), udid, str(output)],
                          developer_dir=_developer_dir(developer_dir), timeout=70)
        if result.rc == 2:
            raise BlockedError(json.loads(result.stdout)["blocked"])
        if result.rc in (125, 127):
            raise BlockedError(result.tail())
        if result.rc:
            raise RuntimeError(result.tail())
        state = json.loads(result.stdout)
        st.data.update(pid=state["pid"], path=state["path"], pidfile=str(pidfile))
        r.context.update(recording=state["path"], pid=state["pid"])
        r.artefacts.append(state["log"])
        if mode == "stop":
            # The helper has confirmed process exit. Clear lifecycle state even
            # if the video is corrupt, so a failed recording cannot wedge start.
            pidfile.unlink(missing_ok=True)
            r.artefacts.append(state["path"])
            _mp4_complete(Path(state["path"]))
            st.detail = f"stopped; finalised {state['path']}"
        else:
            st.detail = f"Recording started; pid={state['pid']} {state['path']}"
    return _receipt("record", target, action, developer_dir=developer_dir)


def _guard_xcodebuild(cmd: list[str]) -> list[str]:
    """Ensure -collect-test-diagnostics never is passed for xcodebuild test invocations."""
    cmd = list(cmd)
    if cmd and Path(cmd[0]).name == "xcodebuild":
        if any(action in cmd for action in ("test", "test-without-building")):
            if "-collect-test-diagnostics" not in cmd:
                cmd = [cmd[0], "-collect-test-diagnostics", "never", *cmd[1:]]
    return cmd


def _build_stage(r, name, cmd, developer_dir, cwd, timeout):
    with r.stage(name) as st:
        log = _evidence(r) / f"{name}.log"
        st.log_path = str(log)
        r.artefacts.append(str(log))
        with governor.heavy(f"sim {name}") as slot:
            st.data["governor"] = slot
            cmd = _guard_xcodebuild(cmd)
            result = _run(governor.wrap(governor.xcodebuild(cmd)), cwd=str(cwd), developer_dir=developer_dir,
                          timeout=timeout, log_path=str(log))
        st.detail = f"rc=0 via={result.via} domain={result.domain}"


def _product(derived, bundle):
    matches = []
    for path in (derived / "Build/Products").glob("*-iphonesimulator/*.app"):
        info = path / "Info.plist"
        if info.is_file():
            with info.open("rb") as stream:
                if plistlib.load(stream).get("CFBundleIdentifier") == bundle:
                    matches.append(path)
    if len(matches) != 1:
        raise RuntimeError(f"expected one simulator .app for {bundle}, found {len(matches)}")
    return matches[0]


def _project_app(app_slug):
    """The ``apple.toml`` entry for ``app_slug``, its canonical slug and its source directory."""
    try:
        loaded = project.load_project()
        found = project.app(loaded, app_slug)
    except project.ProjectError as exc:
        raise BlockedError(str(exc)) from None
    table = {
        "bundle": found.bundle,
        "dir": found.dir,
        "project": found.project,
        "scheme": found.scheme,
        "bundle_id_setting": "PRODUCT_BUNDLE_IDENTIFIER",
    }
    cwd = Path(loaded.root) / found.dir
    if not cwd.is_dir():
        raise BlockedError(f"app directory unavailable: {cwd}")
    return found.slug, table, cwd


def build_run(slug, target="iphone", *, developer_dir=None):
    """Load app metadata from ``apple.toml`` at invocation time."""
    r = Receipt("sim build-run")
    developer_dir = _developer_dir(developer_dir)
    r.context.update(app=slug, developer_dir=developer_dir)
    with r.stage("resolve") as st:
        key, app, cwd = _project_app(slug)
        cache_slug = key
        udid = resolve(target, developer_dir=developer_dir)
        r.context.update(udid=udid, bundle=app["bundle"], scheme=app["scheme"])
        st.detail = f"{key} → {udid}"
    if r.failed:
        return r
    # One simulator lock spans generation, build, install and launch. DerivedData is
    # separately locked because builds for two sims may share the app's cache.
    with ExitStack() as stack:
        with r.stage("prepare") as st:
            stack.enter_context(_hold(udid))
            try:
                stack.enter_context(locks.hold(f"derived:{DD_ROOT / ('sim-' + cache_slug)}"))
            except locks.LockTimeout as exc:
                raise BlockedError(str(exc)) from exc
            _booted(udid, developer_dir)
            st.detail = "simulator ready; simulator and DerivedData locks held"
        if not r.failed:
            _build_run_locked(r, app, cwd, udid, cache_slug, developer_dir)
    return r


# Ad-hoc "Sign to Run Locally": embeds entitlements (App Groups, keychain groups) without a profile.
# CODE_SIGNING_ALLOWED=NO strips them, and apps that require their App Group container trap at launch.
SIM_SIGNING = ("CODE_SIGN_IDENTITY=-", "CODE_SIGN_STYLE=Manual", "PROVISIONING_PROFILE_SPECIFIER=",
               "PROVISIONING_PROFILE=", "CODE_SIGNING_REQUIRED=NO", "CODE_SIGNING_ALLOWED=YES")


def _build_run_locked(r, app, cwd, udid, key, developer_dir):
    if (cwd / "project.yml").is_file():
        _build_stage(r, "generate", ["xcodegen", "generate"], developer_dir, cwd, 120)
    else:
        r.add("generate", "skipped", "no project.yml")
    if r.failed:
        return
    derived = DD_ROOT / f"sim-{key}"
    cmd = ["xcodebuild", "-project", app["project"], "-scheme", app["scheme"],
           "-destination", f"id={udid}", "-derivedDataPath", str(derived), *SIM_SIGNING,
           *([f"{app['bundle_id_setting']}={app['bundle']}"] if app.get("bundle_id_setting") else []),
           "build"]
    _build_stage(r, "build", cmd, developer_dir, cwd, 900)
    if r.failed:
        return
    with r.stage("install") as st:
        product = _product(derived, app["bundle"])
        st.detail = _install(udid, product, developer_dir)
        r.artefacts.append(str(product))
    if r.failed:
        return
    with r.stage("launch") as st:
        pid = _launch(udid, app["bundle"], developer_dir=developer_dir)
        r.context["pid"] = pid
        st.data["pid"] = pid
        st.detail = f"{app['bundle']} pid={pid}"
    if r.failed:
        return
    with r.stage("verify") as st:
        time.sleep(3)  # launch-time traps (e.g. missing App Group container) fire within ~1 s
        live = running_pid(udid, app["bundle"], developer_dir)
        if live is None:
            raise RuntimeError(f"{app['bundle']} exited after launch (check ~/Library/Logs/DiagnosticReports)")
        st.detail = f"still running pid={live} after 3s"


PRIVACY_ACTIONS = ("grant", "revoke", "reset")
PRIVACY_SERVICES = (
    "all", "calendar", "contacts-limited", "contacts", "location", "location-always",
    "photos-add", "photos", "media-library", "microphone", "motion", "reminders",
    "siri", "health",
)


def _make_push_payload(
    bundle: str,
    *,
    title: str | None = None,
    body: str | None = None,
    badge: int | None = None,
    sound: str | None = None,
    category: str | None = None,
    thread_id: str | None = None,
    content_available: bool = False,
    route: str | None = None,
    data_json: str | dict | None = None,
) -> dict:
    aps: dict = {}
    if title is not None or body is not None:
        alert: dict = {}
        if title is not None:
            alert["title"] = title
        if body is not None:
            alert["body"] = body
        aps["alert"] = alert
    if badge is not None:
        aps["badge"] = int(badge)
    if sound is not None:
        aps["sound"] = sound
    if category is not None:
        aps["category"] = category
    if thread_id is not None:
        aps["thread-id"] = thread_id
    if content_available:
        aps["content-available"] = 1

    payload: dict = {"aps": aps, "Simulator Target Bundle": bundle}
    if route is not None:
        payload["route"] = route
    if data_json is not None:
        extra = json.loads(data_json) if isinstance(data_json, str) else data_json
        for k, v in extra.items():
            if k == "aps" and isinstance(v, dict):
                aps.update(v)
            else:
                payload[k] = v
    return payload


def push(
    bundle: str,
    target: str = "iphone",
    *,
    payload_file: str | Path | None = None,
    title: str | None = None,
    body: str | None = None,
    badge: int | None = None,
    sound: str | None = None,
    category: str | None = None,
    thread_id: str | None = None,
    content_available: bool = False,
    route: str | None = None,
    data_json: str | dict | None = None,
    developer_dir: str | None = None,
) -> Receipt:
    def action(r: Receipt, st: Stage, udid: str):
        _booted(udid, developer_dir)
        temp_file = None
        try:
            if payload_file is not None:
                p = Path(payload_file).expanduser().resolve()
                if not p.is_file():
                    raise BlockedError(f"payload file unavailable: {payload_file}")
                payload_path = str(p)
                st.data["payload_file"] = payload_path
            else:
                payload = _make_push_payload(
                    bundle,
                    title=title,
                    body=body,
                    badge=badge,
                    sound=sound,
                    category=category,
                    thread_id=thread_id,
                    content_available=content_available,
                    route=route,
                    data_json=data_json,
                )
                with tempfile.NamedTemporaryFile("w", suffix=".apns", delete=False) as f:
                    temp_file = Path(f.name)
                    json.dump(payload, f)
                payload_path = str(temp_file)
                st.data["payload"] = payload
                st.data["payload_file"] = payload_path
            _simctl("push", udid, bundle, payload_path, developer_dir=developer_dir)
            st.detail = f"pushed to {bundle}"
        finally:
            if temp_file is not None and temp_file.exists():
                temp_file.unlink(missing_ok=True)

    return _receipt("push", target, action, developer_dir=developer_dir)


def privacy(
    action: str,
    service: str,
    bundle: str | None = None,
    target: str = "iphone",
    *,
    developer_dir: str | None = None,
) -> Receipt:
    def act(r: Receipt, st: Stage, udid: str):
        if action not in PRIVACY_ACTIONS:
            raise ValueError(f"action must be one of {PRIVACY_ACTIONS}, got {action!r}")
        if service not in PRIVACY_SERVICES:
            raise ValueError(f"service must be one of {PRIVACY_SERVICES}, got {service!r}")
        if action in ("grant", "revoke") and not bundle:
            raise ValueError(f"bundle_id is required for privacy {action}")
        _booted(udid, developer_dir)
        cmd_args = ["privacy", udid, action, service]
        if bundle:
            cmd_args.append(bundle)
        _simctl(*cmd_args, developer_dir=developer_dir)
        st.data.update(action=action, service=service, bundle=bundle)
        st.detail = " ".join(cmd_args[2:])

    return _receipt("privacy", target, act, developer_dir=developer_dir)


def pair(
    watch: str = "watch",
    phone: str = "iphone",
    *,
    list_pairs: bool = False,
    developer_dir: str | None = None,
) -> Receipt:
    r = Receipt("sim pair")
    r.context["developer_dir"] = _developer_dir(developer_dir)
    if list_pairs:
        with r.stage("list") as st:
            raw = json.loads(_simctl("list", "pairs", "-j", developer_dir=developer_dir).stdout)
            pairs = raw.get("pairs", {})
            r.context["pairs"] = pairs
            st.data["pairs"] = pairs
            st.detail = f"{len(pairs)} pairs"
        return r

    with r.stage("resolve") as st:
        watch_udid = resolve(watch, developer_dir=developer_dir)
        phone_udid = resolve(phone, developer_dir=developer_dir)
        r.context.update(watch_udid=watch_udid, phone_udid=phone_udid)
        st.data.update(watch_udid=watch_udid, phone_udid=phone_udid)
        st.detail = f"watch={watch_udid} phone={phone_udid}"
    if r.failed:
        return r

    with r.stage("pair") as st:
        with ExitStack() as stack:
            for u in sorted([watch_udid, phone_udid]):
                stack.enter_context(_hold(u))
            res = _simctl("pair", watch_udid, phone_udid, developer_dir=developer_dir)
            pair_id = res.stdout.strip()
            r.context["pair_id"] = pair_id
            st.data["pair_id"] = pair_id
            st.detail = f"paired {watch_udid} + {phone_udid}" + (f": {pair_id}" if pair_id else "")
    return r


def verify_binary(
    bundle: str,
    target: str = "iphone",
    *,
    expected_uuid: str | None = None,
    expected_version: str | None = None,
    developer_dir: str | None = None,
) -> Receipt:
    def action(r: Receipt, st: Stage, udid: str):
        _booted(udid, developer_dir)
        container_res = _simctl("get_app_container", udid, bundle, "app", developer_dir=developer_dir)
        app_path = Path(container_res.stdout.strip())
        info_plist = app_path / "Info.plist"
        plutil_res = _run(["plutil", "-convert", "json", "-o", "-", str(info_plist)],
                          developer_dir=developer_dir)
        info = json.loads(plutil_res.stdout)
        executable = info.get("CFBundleExecutable")
        if not executable:
            raise RuntimeError(f"CFBundleExecutable not found in {info_plist}")
        bundle_version = info.get("CFBundleVersion")
        short_version = info.get("CFBundleShortVersionString")

        exec_path = app_path / executable
        dwarf_res = _run(["xcrun", "dwarfdump", "--uuid", str(exec_path)],
                         developer_dir=developer_dir)
        uuids = re.findall(r"\b([0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12})\b",
                           dwarf_res.stdout)
        uuids = [u.upper() for u in uuids]

        r.context.update(
            app_path=str(app_path),
            executable=executable,
            bundle_version=bundle_version,
            short_version=short_version,
            uuids=uuids,
        )
        st.data.update(
            app_path=str(app_path),
            executable=executable,
            bundle_version=bundle_version,
            short_version=short_version,
            uuids=uuids,
        )

        if expected_version is not None:
            if expected_version not in (bundle_version, short_version):
                raise RuntimeError(
                    f"version mismatch: expected {expected_version}, "
                    f"got CFBundleVersion={bundle_version!r}, CFBundleShortVersionString={short_version!r}"
                )

        if expected_uuid is not None:
            exp_norm = expected_uuid.strip().upper()
            if exp_norm not in uuids:
                raise RuntimeError(
                    f"UUID mismatch: expected {expected_uuid}, got {uuids}"
                )

        version_display = short_version or bundle_version or "unknown-version"
        st.detail = f"{bundle} {version_display} ({', '.join(uuids)})"

    return _receipt("verify-binary", target, action, developer_dir=developer_dir, mutating=False)


def _handler(args):
    common = {"target": args.sim, "developer_dir": args.developer_dir}
    verb = args.verb
    operations = {
        "boot": lambda: boot(**common), "shutdown": lambda: shutdown(**common), "erase": lambda: erase(**common),
        "install": lambda: install(args.path, **common),
        "launch": lambda: launch(args.bundle, args=args.app_args, **common),
        "terminate": lambda: terminate(args.bundle, **common), "openurl": lambda: openurl(args.url, **common),
        "ui": lambda: ui(full=args.full, **common), "shot": lambda: shot(out=args.out, **common),
        "tap": lambda: tap(label=args.label, id=args.id, x=args.x, y=args.y, **common),
        "type": lambda: type_text(args.text, **common),
        "swipe": lambda: swipe(direction=args.direction, coords=args.coords, **common),
        "button": lambda: button(args.name, **common), "record": lambda: record(args.mode, **common),
        "location": lambda: location(args.lat, args.lon, **common),
        "appearance": lambda: appearance(args.style, **common), "build-run": lambda: build_run(args.app, **common),
        "push": lambda: push(
            getattr(args, "bundle_opt", None) or getattr(args, "bundle", None),
            payload_file=args.payload_file,
            title=args.title,
            body=args.body,
            badge=args.badge,
            sound=args.sound,
            category=args.category,
            thread_id=args.thread_id,
            content_available=args.content_available,
            route=args.route,
            data_json=args.data_json,
            **common,
        ),
        "privacy": lambda: privacy(
            args.action,
            args.service,
            bundle=getattr(args, "bundle_opt", None) or getattr(args, "bundle", None),
            **common,
        ),
        "pair": lambda: pair(
            watch=getattr(args, "watch_opt", None) or getattr(args, "watch", None) or "watch",
            phone=getattr(args, "phone_opt", None) or getattr(args, "phone", None) or "iphone",
            list_pairs=args.list,
            developer_dir=args.developer_dir,
        ),
        "verify-binary": lambda: verify_binary(
            getattr(args, "bundle_opt", None) or getattr(args, "bundle", None),
            expected_uuid=args.expected_uuid,
            expected_version=args.expected_version,
            **common,
        ),
    }
    return operations[verb]()


def register(subparsers) -> None:
    group = subparsers.add_parser("sim", help="simctl and AXe simulator driver")
    group.add_argument("--sim", default="iphone")
    group.add_argument("--developer-dir")
    verbs = group.add_subparsers(dest="verb", required=True)
    parsers = {}
    for name in ("boot", "shutdown", "erase", "install", "launch", "terminate", "openurl", "ui", "shot",
                 "tap", "type", "swipe", "button", "record", "location", "appearance", "build-run",
                 "push", "privacy", "pair", "verify-binary"):
        p = verbs.add_parser(name)
        # SUPPRESS preserves a group-level value when the option is absent at verb level.
        p.add_argument("--sim", default=argparse.SUPPRESS)
        p.add_argument("--developer-dir", default=argparse.SUPPRESS)
        p.set_defaults(handler=_handler)
        parsers[name] = p
    parsers["install"].add_argument("path")
    parsers["launch"].add_argument("bundle")
    parsers["launch"].add_argument("--args", dest="app_args", nargs=argparse.REMAINDER, default=[])
    parsers["terminate"].add_argument("bundle")
    parsers["openurl"].add_argument("url")
    parsers["ui"].add_argument("--full", action="store_true")
    parsers["shot"].add_argument("--out")
    selectors = parsers["tap"].add_mutually_exclusive_group(required=True)
    selectors.add_argument("--label")
    selectors.add_argument("--id")
    selectors.add_argument("-x", type=float)
    parsers["tap"].add_argument("-y", type=float)
    gesture = parsers["swipe"].add_mutually_exclusive_group(required=True)
    gesture.add_argument("--direction", choices=("up", "down", "left", "right"))
    gesture.add_argument("--coords", type=float, nargs=4, metavar=("X1", "Y1", "X2", "Y2"))
    parsers["type"].add_argument("text")
    parsers["button"].add_argument("name", choices=("home", "lock", "siri"))
    parsers["record"].add_argument("mode", choices=("start", "stop"))
    parsers["location"].add_argument("lat", type=float)
    parsers["location"].add_argument("lon", type=float)
    parsers["appearance"].add_argument("style", choices=("light", "dark"))
    parsers["build-run"].add_argument("--app", required=True)
    parsers["push"].add_argument("bundle", nargs="?", default=None, help="target bundle identifier")
    parsers["push"].add_argument("--bundle", dest="bundle_opt", default=None)
    parsers["push"].add_argument("--payload-file", help="path to APNs JSON payload file")
    parsers["push"].add_argument("--title", help="notification title")
    parsers["push"].add_argument("--body", help="notification body")
    parsers["push"].add_argument("--badge", type=int, help="app icon badge number")
    parsers["push"].add_argument("--sound", help="sound file name or 'default'")
    parsers["push"].add_argument("--category", help="notification category identifier")
    parsers["push"].add_argument("--thread-id", help="thread identifier for grouping")
    parsers["push"].add_argument("--content-available", action="store_true", help="background update notification")
    parsers["push"].add_argument("--route", help="custom route key in payload")
    parsers["push"].add_argument("--data-json", help="extra JSON payload dictionary")
    parsers["privacy"].add_argument("action", choices=PRIVACY_ACTIONS, help="grant, revoke, or reset")
    parsers["privacy"].add_argument("service", choices=PRIVACY_SERVICES, help="TCC service name")
    parsers["privacy"].add_argument("bundle", nargs="?", default=None, help="bundle identifier (required for grant/revoke)")
    parsers["privacy"].add_argument("--bundle", dest="bundle_opt", default=None)
    parsers["pair"].add_argument("watch", nargs="?", default=None, help="watch simulator role/name/UDID")
    parsers["pair"].add_argument("phone", nargs="?", default=None, help="phone simulator role/name/UDID")
    parsers["pair"].add_argument("--watch", dest="watch_opt", default=None)
    parsers["pair"].add_argument("--phone", dest="phone_opt", default=None)
    parsers["pair"].add_argument("--list", action="store_true", help="list active simulator pairs")
    parsers["verify-binary"].add_argument("bundle", nargs="?", default=None, help="installed app bundle identifier")
    parsers["verify-binary"].add_argument("--bundle", dest="bundle_opt", default=None)
    parsers["verify-binary"].add_argument("--expected-uuid", help="expected Mach-O UUID")
    parsers["verify-binary"].add_argument("--expected-version", help="expected CFBundleVersion or CFBundleShortVersionString")
