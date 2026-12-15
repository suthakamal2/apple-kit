"""Drive a running Mac app through its accessibility tree: ``python -m apple_kit mac tree|press|click|...``.

Each verb is one ``aqua.run`` round trip to ``mac_ax.py`` (run by ``/usr/bin/python3`` in the GUI domain,
where Accessibility works), which prints one JSON response. This module turns that response into a receipt.
Request/response protocol: see the ``mac_ax.py`` docstring. Stdlib and ``apple_kit`` siblings only.
"""

from __future__ import annotations

import json
import os
import platform
import shlex
from pathlib import Path

from apple_kit import aqua, project
from apple_kit.receipt import BlockedError, Receipt

AX_PYTHON = os.environ.get("KIT_APPLE_AX_PYTHON", "/usr/bin/python3")
HELPER = Path(__file__).with_name("mac_ax.py")

DEFAULT_APP: str | None = None
HELPER_TIMEOUT = 60.0
BLOCKING_CODES = ("no_process", "not_trusted", "screen_locked")
MATCH_FIELDS = ("id", "label", "contains", "role", "nth")
NOT_DARWIN = "mac UI verbs run on the Mac; from a remote host, python -m apple_kit forwards over ssh automatically"
WINDOW_HINT = "mac window --move 0,40 --size 1024,1000"
VERBS = ("tree", "press", "click", "type", "scroll", "wait", "window", "shot")
NO_APP = "pass --app <slug> or --process <name>"


# --- helper transport --------------------------------------------------------------------------------------

def call_helper(request: dict, *, timeout: float = HELPER_TIMEOUT) -> dict:
    """Run ``mac_ax.py`` once in the Aqua domain and parse the last non-empty stdout line as JSON."""
    result = aqua.run([AX_PYTHON, str(HELPER), json.dumps(request)], cwd=Path.home(), timeout=timeout)
    if result.timed_out:
        raise RuntimeError(f"mac_ax.py timed out after {timeout:g}s")
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    try:
        response = json.loads(lines[-1]) if lines else None
    except ValueError:
        response = None
    if not isinstance(response, dict):
        raise RuntimeError(f"mac_ax.py gave no response (rc={result.rc}): {result.tail()[-200:]}")
    return response


# --- formatting --------------------------------------------------------------------------------------------

def _label(node: dict) -> str:
    return node.get("title") or node.get("description") or ""


def _num(value) -> str:
    return f"{value:g}" if isinstance(value, (int, float)) else str(value)


def _window_text(window: dict | None) -> str:
    if not window:
        return "no window"
    text = f"{_num(window.get('w'))}x{_num(window.get('h'))}@{_num(window.get('x'))},{_num(window.get('y'))}"
    return f"{text} id={window['id']}" if window.get("id") else text


def _node_line(node: dict) -> str:
    label = _label(node)[:100]
    line = f"{node.get('role')} {node.get('id') or '-'}  {label!r}"
    value = node.get("value")
    if value and value != label:
        line += f" value={str(value)[:60]}"
    if node.get("enabled") is False:
        line += " [disabled]"
    if not node.get("visible", True):
        line += " [offscreen]"
    return line


def _node_lines(nodes: list) -> str:
    return "\n".join(_node_line(n) for n in nodes)


def _describe_node(node: dict | None) -> str:
    node = node or {}
    return f"{node.get('role')} {node.get('id')} {_label(node)!r}"


def _candidates(response: dict) -> str:
    found = response.get("candidates") or []
    if not found:
        return ""
    shown = " | ".join(f"{n.get('role')} {n.get('id') or '-'} {_label(n)!r}" for n in found[:5])
    return f" — candidates: {shown}"


def _centre(node: dict | None) -> tuple[float, float]:
    frame = (node or {}).get("frame") or [0, 0, 0, 0]
    return frame[0] + frame[2] / 2, frame[1] + frame[3] / 2


# --- request building --------------------------------------------------------------------------------------

def _match(args) -> dict:
    return {k: getattr(args, k) for k in MATCH_FIELDS if getattr(args, k, None) is not None}


def _matcher_flags(args) -> str:
    """The matcher as CLI flags, for hints that tell the user to re-run with the same element."""
    return " ".join(f"--{k} {shlex.quote(str(v))}" for k, v in _match(args).items())


def _require_matcher(args) -> None:
    if args.id is None and args.label is None and args.contains is None:
        raise ValueError(f"mac {args.verb} needs one of --id, --label or --contains")


def _pair(text: str | None, name: str) -> list[float] | None:
    if text is None:
        return None
    try:
        first, second = (float(part) for part in text.split(","))
    except ValueError:
        raise ValueError(f"{name} must be two numbers like 0,40 (got {text!r})") from None
    return [first, second]


def _req_tree(args) -> tuple[dict, float]:
    return {"all": args.all, "limit": args.limit}, HELPER_TIMEOUT


def _req_press(args) -> tuple[dict, float]:
    _require_matcher(args)
    return {}, HELPER_TIMEOUT


def _req_click(args) -> tuple[dict, float]:
    _require_matcher(args)
    return {"wake": True}, HELPER_TIMEOUT


def _req_type(args) -> tuple[dict, float]:
    if args.text is None and args.key is None:
        raise ValueError("mac type needs --text or --key")
    return {"text": args.text, "key_code": args.key, "count": args.count, "wake": True}, HELPER_TIMEOUT


def _req_scroll(args) -> tuple[dict, float]:
    req = {"direction": "up" if args.up else "down", "amount": args.amount, "steps": args.steps,
           "max_rounds": args.max_rounds, "x_frac": args.x_frac, "y_frac": args.y_frac, "wake": True}
    return req, 30 + 5 * args.max_rounds


def _req_wait(args) -> tuple[dict, float]:
    if not _match(args) and args.value_contains is None:
        raise ValueError("mac wait needs a matcher (--id/--label/--contains/--role) or --value-contains")
    req = {"value_contains": args.value_contains, "gone": args.gone,
           "timeout_s": args.timeout, "interval_s": args.interval}
    return req, args.timeout + 30


def _req_window(args) -> tuple[dict, float]:
    req = {"move": _pair(args.move, "--move"), "size": _pair(args.size, "--size"), "raise": args.raise_window}
    return req, HELPER_TIMEOUT


def _req_frame(args) -> tuple[dict, float]:
    return {}, HELPER_TIMEOUT


REQUESTS = {"tree": _req_tree, "press": _req_press, "click": _req_click, "type": _req_type,
            "scroll": _req_scroll, "wait": _req_wait, "window": _req_window, "shot": _req_frame}
OPS = {verb: verb for verb in VERBS} | {"shot": "frame"}


# --- response → stage --------------------------------------------------------------------------------------

def _check(response: dict, args, process: str, slug: str) -> None:
    """Raise for a helper failure: blocked for environment codes, failed for the rest."""
    if response.get("ok"):
        return
    code = response.get("code") or "error"
    error = response.get("error") or code
    if code == "no_process":
        raise BlockedError(f"{process} is not running: start it with python -m apple_kit mac deploy --app {slug}")
    if code in BLOCKING_CODES:
        raise BlockedError(error)
    hint = ""
    if code == "offscreen":
        hint = (f" — run `python -m apple_kit mac scroll {_matcher_flags(args)}` to bring it into view, "
                f"or `python -m apple_kit {WINDOW_HINT}`")
    raise RuntimeError(f"{code}: {error}{_candidates(response)}{hint}")


def _out_tree(response, args, r, st) -> str:
    nodes = response.get("nodes") or []
    st.data["nodes"] = nodes
    r.context["stdout"] = _node_lines(nodes)
    return f"{len(nodes)}/{response.get('total', len(nodes))} elements, window {_window_text(response.get('window'))}"


def _out_press(response, args, r, st) -> str:
    code = response.get("ax_code")
    return (f"pressed {_describe_node(response.get('element'))} ax_code={0 if code is None else code} "
            "(AXPress; if nothing changes use `mac click`)")


def _out_click(response, args, r, st) -> str:
    cx, cy = _centre(response.get("element"))
    node = response.get("element") or {}
    return f"clicked {node.get('role')} {node.get('id')} at {cx:.0f},{cy:.0f}"


def _out_type(response, args, r, st) -> str:
    parts = []
    if args.text is not None:
        parts.append(f"typed {len(args.text)} chars")  # never echo the text: it may be private
    if args.key is not None:
        parts.append(f"key {args.key} x{args.count}")
    return "; ".join(parts)


def _out_scroll(response, args, r, st) -> str:
    if _match(args):
        return f"visible after {response.get('rounds')} round(s): {_describe_node(response.get('element'))}"
    return "scrolled 1 round"


def _out_wait(response, args, r, st) -> str:
    nodes = response.get("nodes") or []
    if nodes:
        r.context["stdout"] = _node_lines(nodes)
    element = response.get("element")
    found = _describe_node(element) if element else "no matching element left"
    return f"met after {response.get('elapsed_s') or 0:.1f}s: {found}"


def _out_window(response, args, r, st) -> str:
    return f"window {_window_text(response.get('window'))}"


def _capture(response: dict, args, r) -> Path:
    window = response.get("window")
    if not window:
        raise RuntimeError("no window to capture: the app has no on-screen window")
    out = Path(args.out).expanduser() if args.out else r.evidence_dir() / "mac-shot.png"
    out = out.absolute()
    out.parent.mkdir(parents=True, exist_ok=True)
    if not window.get("id"):
        # Never fall back to a screen-rectangle capture: it records whatever else is on screen there
        # (another app's window, which may be private). A window-id capture holds this window alone.
        raise RuntimeError("cannot capture the app window alone: no CGWindowID for it")
    region = ["-o", f"-l{int(window['id'])}"]
    shot = aqua.run(["/usr/sbin/screencapture", "-x", *region, str(out)], cwd=Path.home(), timeout=60)
    if shot.rc != 0:
        raise BlockedError("screencapture produced no image: grant Screen Recording to the broker's "
                           "interpreter or wake the display")
    if not out.is_file() or out.stat().st_size == 0:
        raise RuntimeError(f"screencapture produced no image at {out}")
    if args.max_px > 0:
        resized = aqua.run(["/usr/bin/sips", "-Z", str(args.max_px), str(out)], cwd=Path.home(), timeout=60)
        if resized.rc != 0:
            raise RuntimeError(f"sips resize failed (rc={resized.rc}): {resized.tail()[-200:]}")
    return out


def _out_shot(response, args, r, st) -> str:
    out = _capture(response, args, r)
    r.artefacts.append(str(out))
    return f"{out} ({_window_text(response.get('window'))})"


OUTCOMES = {"tree": _out_tree, "press": _out_press, "click": _out_click, "type": _out_type,
            "scroll": _out_scroll, "wait": _out_wait, "window": _out_window, "shot": _out_shot}


# --- verb driver -------------------------------------------------------------------------------------------

def _only_app() -> str:
    """The single app in ``apple.toml``, for verbs invoked without ``--app``."""
    try:
        proj = project.load_project()
    except project.ProjectError as exc:
        raise BlockedError(f"{NO_APP} ({exc})") from exc
    if len(proj.apps) != 1:
        raise BlockedError(NO_APP)
    return next(iter(proj.apps))


def _target(args) -> tuple[str, str]:
    """(process name, app slug). ``--process`` skips ``apple.toml``."""
    if args.process:
        return args.process, args.app
    from apple_kit.device import app_cfg

    slug = args.app if args.app is not None else _only_app()
    cfg = app_cfg(slug)
    return cfg.get("process") or cfg["product"], cfg["slug"]


def run_verb(args) -> Receipt:
    verb = args.verb
    r = Receipt(command=f"mac {verb}")
    with r.stage(verb) as st:
        if platform.system() != "Darwin":
            raise BlockedError(NOT_DARWIN)
        process, slug = _target(args)
        r.context.update(app=slug, process=process)
        extra, timeout = REQUESTS[verb](args)
        request = {"op": OPS[verb], "process": process, "pid": args.pid, "match": _match(args), **extra}
        response = call_helper(request, timeout=timeout)
        r.context["pid"] = response.get("pid")
        _check(response, args, process, slug)
        st.detail = OUTCOMES[verb](response, args, r, st)
    return r


# --- argument parsing --------------------------------------------------------------------------------------

def _common(parser) -> None:
    parser.add_argument("--app", default=DEFAULT_APP,
                        help="apple.toml app slug (default: the only app when there is exactly one)")
    parser.add_argument("--process", help="process name; skips apple.toml")
    parser.add_argument("--pid", type=int)


def _matcher(parser) -> None:
    parser.add_argument("--id", help="accessibility identifier (exact)")
    parser.add_argument("--label", help="title or description (exact)")
    parser.add_argument("--contains", help="case-insensitive substring of id/title/description/value")
    parser.add_argument("--role", help="e.g. AXButton")
    parser.add_argument("--nth", type=int, help="0-based index among the matches")


def _add_tree(parser) -> None:
    parser.add_argument("--all", action="store_true", help="include non-interactive, id-less nodes")
    parser.add_argument("--limit", type=int, default=200)


def _add_type(parser) -> None:
    parser.add_argument("--text")
    parser.add_argument("--key", type=int, help="virtual key code")
    parser.add_argument("--count", type=int, default=1)


def _add_scroll(parser) -> None:
    parser.add_argument("--up", action="store_true")
    parser.add_argument("--amount", type=int, default=5)
    parser.add_argument("--steps", type=int, default=6)
    parser.add_argument("--max-rounds", dest="max_rounds", type=int, default=15)
    parser.add_argument("--x-frac", dest="x_frac", type=float, default=0.5)
    parser.add_argument("--y-frac", dest="y_frac", type=float, default=0.7)


def _add_wait(parser) -> None:
    parser.add_argument("--value-contains", dest="value_contains")
    parser.add_argument("--gone", action="store_true", help="wait until the element disappears")
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument("--interval", type=float, default=2)


def _add_window(parser) -> None:
    parser.add_argument("--move", metavar="X,Y")
    parser.add_argument("--size", metavar="W,H")
    parser.add_argument("--raise", dest="raise_window", action="store_true")


def _add_shot(parser) -> None:
    parser.add_argument("--out", help="PNG path (default: the receipt's evidence directory)")
    parser.add_argument("--max-px", dest="max_px", type=int, default=1400, help="longest side; 0 keeps full size")


# verb -> (help, has matcher, extra arguments)
SPECS = {
    "tree": ("list accessibility elements of the running app", True, _add_tree),
    "press": ("AXPress one element (no side effects outside the app)", True, None),
    "click": ("real mouse click at one on-screen element's centre", True, None),
    "type": ("type text or a key code into the app (optionally focusing a field first)", True, _add_type),
    "scroll": ("scroll the window, until an element is visible when a matcher is given", True, _add_scroll),
    "wait": ("block until an element appears, disappears or shows a value", True, _add_wait),
    "window": ("move, resize or raise the app's front window", False, _add_window),
    "shot": ("screenshot the app's window to a PNG", False, _add_shot),
}


def register_verbs(verbs) -> None:
    """Add the eight UI verbs to the existing ``mac`` sub-parsers."""
    for name, (help_text, has_matcher, extra) in SPECS.items():
        parser = verbs.add_parser(name, help=help_text)
        _common(parser)
        if has_matcher:
            _matcher(parser)
        if extra:
            extra(parser)
        parser.set_defaults(handler=run_verb)
