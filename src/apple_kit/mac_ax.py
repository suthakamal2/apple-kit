"""Accessibility worker for Mac-app UI checks (self-contained script and importable module).

Run through the GUI domain, because AX sees nothing from a plain ssh session::

    aqua.run(["/usr/bin/python3", ".../tools/apple/mac_ax.py", '<request JSON>'])

It prints exactly one JSON line (the I1 response of the mac workstream contract) and exits 0
whenever it printed a response, including ``ok: false``.

Constraints: macOS ``/usr/bin/python3`` is 3.9, so no ``match`` statement and no runtime ``X | Y``
unions; only the standard library is imported (never ``apple_kit``, because the file is executed by
path); importing the module loads no framework, since every ``ctypes.CDLL`` call lives in
``CtypesBackend.__init__``.

``handle`` is pure orchestration over a backend object, so the logic is tested with a fake backend.
``CtypesBackend`` is the only code that touches ctypes or subprocess.
"""
from __future__ import annotations

import ctypes
import json
import re
import subprocess
import sys
import time

INTERACTIVE_ROLES = {
    "AXButton", "AXPopUpButton", "AXMenuItem", "AXWindow", "AXTextField", "AXTextArea",
    "AXCheckBox", "AXRadioButton", "AXSlider", "AXLink", "AXMenuButton",
}
CODES = (
    "no_process", "not_trusted", "screen_locked", "not_found", "ambiguous",
    "offscreen", "timeout", "ax_error", "bad_request",
)
OPS = ("tree", "press", "click", "type", "scroll", "wait", "window", "frame")

NOT_TRUSTED_TEXT = (
    "Accessibility permission missing for the interpreter running mac_ax.py (/usr/bin/python3); "
    "grant it in System Settings › Privacy & Security › Accessibility"
)

_CRITERIA_KEYS = ("id", "label", "contains", "role")
_MATCH_KEYS = _CRITERIA_KEYS + ("nth",)
_ACTING_OPS = ("click", "scroll", "type")
_NO_SNAPSHOT_OPS = ("window", "frame")

# A process name is handed to ``pgrep``; keep it to characters a process cannot use to
# smuggle options or shell syntax.
_PROCESS_RE = re.compile(r"[A-Za-z0-9 ._()-]{1,64}")
MAX_TEXT = 4096
MAX_NODES = 5000  # hard ceiling for one accessibility tree walk

# name: (default, minimum, maximum, integer only)
_NUMERIC = {
    "limit": (300, 1, 2000, True),
    "timeout_s": (60, 1, 1800, False),
    "interval_s": (2, 0.2, 60, False),
    "max_rounds": (15, 1, 60, True),
    "steps": (6, 1, 50, True),
    "amount": (5, 1, 50, True),
    "count": (1, 1, 100, True),
    "x_frac": (0.5, 0.0, 1.0, False),
    "y_frac": (0.7, 0.0, 1.0, False),
}
_BOOLEANS = {"all": False, "gone": False, "raise": False, "wake": True}


# ---------------------------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------------------------

def _has_criteria(match):
    return any(match.get(key) is not None for key in _CRITERIA_KEYS)


def _lower_fields(node, keys):
    return [str(node.get(key)).lower() for key in keys if node.get(key) is not None]


def _node_matches(node, match):
    if match.get("id") is not None and node.get("id") != match["id"]:
        return False
    if match.get("label") is not None and match["label"] not in (node.get("title"), node.get("description")):
        return False
    if match.get("role") is not None and node.get("role") != match["role"]:
        return False
    if match.get("contains") is not None:
        needle = str(match["contains"]).lower()
        if not any(needle in field for field in _lower_fields(node, ("id", "title", "description", "value"))):
            return False
    return True


def select(nodes, match):
    """Nodes satisfying every supplied criterion; ``nth`` then indexes the matches (0-based)."""
    match = match or {}
    found = [node for node in nodes if _node_matches(node, match)]
    nth = match.get("nth")
    if nth is None:
        return found
    if nth < 0:
        return []
    return found[nth:nth + 1]


def visible(frame, window, display):
    """True when the centre of ``frame`` ([x, y, w, h]) lies inside both the window and the display."""
    if not frame or len(frame) < 4 or not window or not display:
        return False
    if frame[2] <= 0 or frame[3] <= 0:
        return False
    cx = frame[0] + frame[2] / 2.0
    cy = frame[1] + frame[3] / 2.0
    for rect in (window, display):
        if not (rect["x"] <= cx < rect["x"] + rect["w"] and rect["y"] <= cy < rect["y"] + rect["h"]):
            return False
    return True


def _candidates(nodes, match):
    """Up to five nodes whose id/title/description contains a non-empty criterion string."""
    needles = [str(match[key]).lower() for key in ("id", "label", "contains") if match.get(key)]
    if not needles:
        return []
    near = []
    for node in nodes:
        fields = _lower_fields(node, ("id", "title", "description"))
        if any(needle in field for needle in needles for field in fields):
            near.append(node)
            if len(near) == 5:
                break
    return near


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value


def _check_number(request, name):
    default, low, high, integer = _NUMERIC[name]
    value = request.get(name, default)
    if not _is_number(value) or value < low or value > high:
        return None, "%s must be a number between %s and %s" % (name, low, high)
    if integer and int(value) != value:
        return None, "%s must be an integer" % name
    return (int(value) if integer else value), None


def _check_match(request):
    match = request.get("match", {})
    if match is None:
        match = {}
    if not isinstance(match, dict):
        return None, "match must be an object"
    clean = {}
    for key in _CRITERIA_KEYS:
        value = match.get(key)
        if value is not None and not isinstance(value, str):
            return None, "match.%s must be a string" % key
        clean[key] = value
    nth = match.get("nth")
    if nth is not None and (not _is_number(nth) or int(nth) != nth or nth < 0):
        return None, "match.nth must be an integer >= 0"
    clean["nth"] = None if nth is None else int(nth)
    return clean, None


def _check_pair(request, name):
    value = request.get(name)
    if value is None:
        return None, None
    if not isinstance(value, (list, tuple)) or len(value) != 2 or not all(_is_number(v) for v in value):
        return None, "%s must be [number, number]" % name
    return [float(value[0]), float(value[1])], None


def _check_optional_text(request, name):
    value = request.get(name)
    if value is not None and not isinstance(value, str):
        return None, "%s must be a string" % name
    return value, None


def _check_int(request, name, low=None, high=None):
    """(value, error) for an optional integer field with an optional inclusive range."""
    value = request.get(name)
    if value is None:
        return None, None
    if not _is_number(value) or int(value) != value:
        return None, "%s must be an integer" % name
    if (low is not None and value < low) or (high is not None and value > high):
        return None, "%s must be an integer between %s and %s" % (name, low, high)
    return int(value), None


def _check_identity(request, params):
    process = request.get("process", "KitHealth")
    if not isinstance(process, str) or not process:
        return "process must be a non-empty string"
    if process.startswith("-") or not _PROCESS_RE.fullmatch(process):
        return "process must match %s and must not start with '-'" % _PROCESS_RE.pattern
    params["process"] = process
    params["pid"], error = _check_int(request, "pid", 1, None)
    if error:
        return error
    params["key_code"], error = _check_int(request, "key_code", 0, 255)
    return error


def _check_scalars(request, params):
    error = _check_identity(request, params)
    if error:
        return error
    if request.get("direction", "down") not in ("down", "up"):
        return "direction must be 'down' or 'up'"
    params["direction"] = request.get("direction", "down")
    for name in ("text", "value_contains"):
        params[name], error = _check_optional_text(request, name)
        if error:
            return error
    if params["text"] is not None and len(params["text"]) > MAX_TEXT:
        return "text must be at most %d characters" % MAX_TEXT
    for name, default in _BOOLEANS.items():
        value = request.get(name, default)
        if not isinstance(value, bool):
            return "%s must be a boolean" % name
        params[name] = value
    return None


def _check_requirements(params):
    op = params["op"]
    if op in ("press", "click") and not _has_criteria(params["match"]):
        return "%s needs at least one of match.id/label/contains/role" % op
    if op == "type" and params["text"] is None and params["key_code"] is None:
        return "type needs text or key_code"
    if op == "wait" and not _has_criteria(params["match"]) and params["value_contains"] is None:
        return "wait needs a match criterion or value_contains"
    return None


def _validate(request):
    """Return (params, error). ``error`` is None when the request is acceptable."""
    if not isinstance(request, dict):
        return None, "request must be a JSON object"
    op = request.get("op")
    if op not in OPS:
        return None, "unknown op %r (expected one of %s)" % (op, ", ".join(OPS))
    params = {"op": op}
    params["match"], error = _check_match(request)
    if error:
        return None, error
    for name in _NUMERIC:
        params[name], error = _check_number(request, name)
        if error:
            return None, error
    for name in ("move", "size"):
        params[name], error = _check_pair(request, name)
        if error:
            return None, error
    error = _check_scalars(request, params)
    if error:
        return None, error
    error = _check_requirements(params)
    return (None, error) if error else (params, None)


# ---------------------------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------------------------

class _Ctx(object):
    """One request's state: parameters, backend, and the latest annotated snapshot."""

    def __init__(self, params, backend, clock, sleep):
        self.p = params
        self.match = params["match"]
        self.backend = backend
        self.clock = clock
        self.sleep = sleep
        self.pid = params["pid"]
        self.window = None
        self.display = None
        self.nodes = []
        self._handles = {}

    def refresh(self, take_nodes=True):
        self.window = self.backend.window_frame(self.pid)
        self.display = self.backend.display_frame()
        self.nodes = []
        self._handles = {}
        if not take_nodes:
            return
        for position, (handle, raw) in enumerate(self.backend.snapshot(self.pid)):
            node = dict(raw)
            node.setdefault("i", position)
            node["visible"] = visible(node.get("frame"), self.window, self.display)
            self.nodes.append(node)
            self._handles[id(node)] = handle

    def handle_of(self, node):
        return self._handles[id(node)]

    def response(self, ok, code=None, error=None, **extra):
        out = {
            "ok": ok, "code": code, "error": error, "pid": self.pid,
            "window": self.window, "display": self.display,
            "nodes": [], "element": None, "candidates": [],
            "rounds": 0, "elapsed_s": 0.0, "ax_code": None, "total": 0,
        }
        out.update(extra)
        return out

    def fail(self, code, error, **extra):
        return self.response(False, code, error, **extra)

    def pick(self):
        """(node, None) for a unique match, else (None, failure response)."""
        matches = select(self.nodes, self.match)
        if len(matches) == 1:
            return matches[0], None
        if not matches:
            return None, self.fail("not_found", "no element matches %s" % _describe(self.match),
                                   candidates=_candidates(self.nodes, self.match))
        return None, self.fail(
            "ambiguous",
            "%d elements match %s; add label, role or nth" % (len(matches), _describe(self.match)),
            candidates=matches[:5], total=len(matches))


def _describe(match):
    given = dict((key, match[key]) for key in _MATCH_KEYS if match.get(key) is not None)
    return json.dumps(given, sort_keys=True, ensure_ascii=False)


def _op_tree(ctx):
    nodes = ctx.nodes
    if _has_criteria(ctx.match):
        nodes = select(nodes, ctx.match)
    elif not ctx.p["all"]:
        nodes = [n for n in nodes if n.get("id") or n.get("role") in INTERACTIVE_ROLES]
    return ctx.response(True, nodes=nodes[:ctx.p["limit"]], total=len(nodes))


def _op_press(ctx):
    node, failure = ctx.pick()
    if failure:
        return failure
    code = ctx.backend.press(ctx.handle_of(node))
    if code != 0:
        return ctx.fail("ax_error", "AXPress returned %s" % code, element=node, ax_code=code)
    return ctx.response(True, element=node, ax_code=code)


def _click_backend(backend, pid, x, y):
    """Post the click, re-checking ownership immediately before mouse-down where supported.

    Backends that expose ``supports_click_guard`` (the real ``CtypesBackend``) run the check
    inside ``click`` between the mouse-move and the button press; others get an equivalent
    check just before the click is posted.
    """
    guard = lambda: backend.owns_point(pid, x, y)
    if getattr(backend, "supports_click_guard", False):
        return backend.click(x, y, before_event=guard)
    if not guard():
        return False
    backend.click(x, y)
    return True


def _op_click(ctx):
    node, failure = ctx.pick()
    if failure:
        return failure
    if not node.get("visible"):
        return ctx.fail("offscreen", "element centre is outside the window or display; scroll or move the window",
                        element=node)
    frame = node["frame"]
    ctx.backend.raise_app(ctx.pid)
    ctx.sleep(0.2)
    cx, cy = frame[0] + frame[2] / 2.0, frame[1] + frame[3] / 2.0
    if not ctx.backend.owns_point(ctx.pid, cx, cy):
        return ctx.fail("ax_error", "target window is not the click recipient", element=node)
    if _click_backend(ctx.backend, ctx.pid, cx, cy) is False:
        return ctx.fail("ax_error", "target window is no longer the click recipient", element=node)
    return ctx.response(True, element=node)


def _op_type(ctx):
    element = None
    ax_code = None
    if _has_criteria(ctx.match):
        element, failure = ctx.pick()
        if failure:
            return failure
        ax_code = ctx.backend.focus(ctx.handle_of(element))
        if ax_code != 0:
            return ctx.fail("ax_error", "focusing the element returned %s" % ax_code,
                            element=element, ax_code=ax_code)
        ctx.sleep(0.3)
    if ctx.p["text"] is not None:
        ctx.backend.type_text(ctx.pid, ctx.p["text"])
    if ctx.p["key_code"] is not None:
        ctx.backend.key(ctx.pid, ctx.p["key_code"], ctx.p["count"])
    return ctx.response(True, element=element, ax_code=ax_code)


def _scroll_once(ctx, point):
    ctx.backend.raise_app(ctx.pid)
    ctx.sleep(0.2)
    ctx.refresh(take_nodes=False)
    # Use a positive frame centred on the event point; zero-size elements are invisible.
    if not visible([point[0] - 0.5, point[1] - 0.5, 1, 1], ctx.window, ctx.display):
        return ctx.fail("offscreen", "scroll point is outside the window or display")
    if not ctx.backend.owns_point(ctx.pid, point[0], point[1]):
        return ctx.fail("ax_error", "target window is not the scroll recipient")
    scrolled = ctx.backend.scroll(point[0], point[1], ctx.p["amount"], ctx.p["steps"], ctx.p["direction"],
                                  before_event=lambda: ctx.backend.owns_point(ctx.pid, point[0], point[1]))
    if scrolled is False:
        return ctx.fail("ax_error", "target window is not the scroll recipient")
    return None


def _visible_matches(ctx):
    matches = select(ctx.nodes, ctx.match)
    if ctx.match.get("nth") is not None:
        return matches
    return [node for node in matches if node.get("visible")]


def _scroll_until(ctx, point):
    rounds = 0
    while True:
        found = _visible_matches(ctx)
        if len(found) == 1 and found[0].get("visible"):
            return ctx.response(True, element=found[0], rounds=rounds)
        if len(found) > 1:
            return ctx.fail("ambiguous", "%d visible elements match %s" % (len(found), _describe(ctx.match)),
                            candidates=found[:5], total=len(found), rounds=rounds)
        if rounds >= ctx.p["max_rounds"]:
            return ctx.fail("not_found", "no visible element matched after %d scroll rounds" % rounds,
                            candidates=_candidates(ctx.nodes, ctx.match), rounds=rounds)
        failure = _scroll_once(ctx, point)
        if failure:
            failure["rounds"] = rounds
            return failure
        rounds += 1
        ctx.sleep(0.3)
        ctx.refresh()


def _op_scroll(ctx):
    window = ctx.window
    if not window:
        return ctx.fail("not_found", "no window")
    point = (window["x"] + window["w"] * ctx.p["x_frac"], window["y"] + window["h"] * ctx.p["y_frac"])
    if not _has_criteria(ctx.match):
        failure = _scroll_once(ctx, point)
        return failure or ctx.response(True, rounds=1)
    return _scroll_until(ctx, point)


def _wait_matches(ctx):
    matches = select(ctx.nodes, ctx.match)
    needle = ctx.p["value_contains"]
    if needle is None:
        return matches
    needle = needle.lower()
    return [n for n in matches
            if any(needle in field for field in _lower_fields(n, ("title", "description", "value")))]


def _op_wait(ctx):
    start = ctx.clock()
    deadline = start + ctx.p["timeout_s"]
    while True:
        matches = _wait_matches(ctx)
        met = (len(matches) == 0) if ctx.p["gone"] else (len(matches) > 0)
        if met:
            return ctx.response(True, nodes=matches[:5], element=matches[0] if matches else None,
                                elapsed_s=round(ctx.clock() - start, 3), total=len(matches))
        if ctx.clock() >= deadline:
            return ctx.fail("timeout", "condition not met within %s s" % ctx.p["timeout_s"],
                            candidates=matches[:5], elapsed_s=round(ctx.clock() - start, 3),
                            total=len(matches))
        ctx.sleep(ctx.p["interval_s"])
        ctx.refresh()


def _op_window(ctx):
    if ctx.p["move"] is not None or ctx.p["size"] is not None:
        code = ctx.backend.set_window(ctx.pid, ctx.p["move"], ctx.p["size"])
        if code != 0:
            return ctx.fail("ax_error", "setting the window frame returned %s" % code, ax_code=code)
    if ctx.p["raise"]:
        ctx.backend.raise_app(ctx.pid)
    ctx.window = ctx.backend.window_frame(ctx.pid)
    if ctx.window is None:
        return ctx.fail("not_found", "no window")
    return ctx.response(True)


def _op_frame(ctx):
    if ctx.window is None:
        return ctx.fail("not_found", "no window")
    return ctx.response(True)


_OP_TABLE = {
    "tree": _op_tree, "press": _op_press, "click": _op_click, "type": _op_type,
    "scroll": _op_scroll, "wait": _op_wait, "window": _op_window, "frame": _op_frame,
}


def _preconditions(ctx):
    """Failure response if the target cannot be driven, else None."""
    backend = ctx.backend
    if ctx.pid is None:
        ctx.pid = backend.pid_for(ctx.p["process"])
        if ctx.pid is None:
            return ctx.fail("no_process", "no running process named %s" % ctx.p["process"])
    elif backend.pid_for(ctx.p["process"]) != ctx.pid:
        # A caller-chosen pid must be the process the request names, else input would be
        # delivered to a different application.
        return ctx.fail("not_permitted", "pid %s does not belong to %s" % (ctx.pid, ctx.p["process"]))
    if not backend.trusted():
        return ctx.fail("not_trusted", NOT_TRUSTED_TEXT)
    if ctx.p["op"] in _ACTING_OPS:
        if backend.screen_locked():
            return ctx.fail("screen_locked", "the screen is locked; input events would not reach the app")
        if ctx.p["wake"]:
            backend.wake()
    return None


def _bad_request(request, error):
    pid = request.get("pid") if isinstance(request, dict) else None
    out = _Ctx({"match": {}, "pid": pid if isinstance(pid, int) and not isinstance(pid, bool) else None},
               None, None, None)
    return out.fail("bad_request", error)


def handle(request, backend, clock=time.monotonic, sleep=time.sleep):
    """Run one I1 request against ``backend`` and return the I1 response dict."""
    params, error = _validate(request)
    if error:
        return _bad_request(request, error)
    ctx = _Ctx(params, backend, clock, sleep)
    failure = _preconditions(ctx)
    if failure:
        return failure
    ctx.refresh(take_nodes=params["op"] not in _NO_SNAPSHOT_OPS)
    return _OP_TABLE[params["op"]](ctx)


# ---------------------------------------------------------------------------------------------
# ctypes backend: the only code that touches frameworks and subprocess
# ---------------------------------------------------------------------------------------------

_CF_PATH = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
_AS_PATH = "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
_CG_PATH = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
_UTF8 = 0x08000100  # kCFStringEncodingUTF8
_P = ctypes.c_void_p


class _Point(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class _Size(ctypes.Structure):
    _fields_ = [("w", ctypes.c_double), ("h", ctypes.c_double)]


class _Rect(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double),
                ("w", ctypes.c_double), ("h", ctypes.c_double)]


# (library attribute, function, argtypes, restype)
_SIGNATURES = [
    ("cf", "CFStringCreateWithCString", [_P, ctypes.c_char_p, ctypes.c_uint32], _P),
    ("cf", "CFStringGetCString", [_P, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32], ctypes.c_bool),
    ("cf", "CFArrayGetCount", [_P], ctypes.c_long),
    ("cf", "CFArrayGetValueAtIndex", [_P, ctypes.c_long], _P),
    ("cf", "CFGetTypeID", [_P], ctypes.c_ulong),
    ("cf", "CFStringGetTypeID", [], ctypes.c_ulong),
    ("cf", "CFNumberGetTypeID", [], ctypes.c_ulong),
    ("cf", "CFNumberIsFloatType", [_P], ctypes.c_bool),
    ("cf", "CFNumberGetValue", [_P, ctypes.c_int, _P], ctypes.c_bool),
    ("cf", "CFDictionaryGetValue", [_P, _P], _P),
    ("cf", "CFRetain", [_P], _P),
    ("cf", "CFRelease", [_P], None),
    ("cf", "CFEqual", [_P, _P], ctypes.c_bool),
    ("ax", "AXIsProcessTrusted", [], ctypes.c_bool),
    ("ax", "AXUIElementCreateApplication", [ctypes.c_int], _P),
    ("ax", "AXUIElementCreateSystemWide", [], _P),
    ("ax", "AXUIElementCopyElementAtPosition", [_P, ctypes.c_float, ctypes.c_float,
                                               ctypes.POINTER(_P)], ctypes.c_int),
    ("ax", "AXUIElementCopyAttributeValue", [_P, _P, ctypes.POINTER(_P)], ctypes.c_int),
    ("ax", "AXUIElementPerformAction", [_P, _P], ctypes.c_int),
    ("ax", "AXUIElementSetAttributeValue", [_P, _P, _P], ctypes.c_int),
    ("ax", "AXUIElementSetMessagingTimeout", [_P, ctypes.c_float], ctypes.c_int),
    ("ax", "AXValueGetValue", [_P, ctypes.c_int, _P], ctypes.c_bool),
    ("ax", "AXValueCreate", [ctypes.c_int, _P], _P),
    ("cg", "CGEventCreateKeyboardEvent", [_P, ctypes.c_uint16, ctypes.c_bool], _P),
    ("cg", "CGEventKeyboardSetUnicodeString", [_P, ctypes.c_ulong, _P], None),
    ("cg", "CGEventPostToPid", [ctypes.c_int, _P], None),
    ("cg", "CGEventPost", [ctypes.c_uint32, _P], None),
    ("cg", "CGEventCreateMouseEvent", [_P, ctypes.c_uint32, _Point, ctypes.c_uint32], _P),
    ("cg", "CGEventCreateScrollWheelEvent", [_P, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int32], _P),
    ("cg", "CGMainDisplayID", [], ctypes.c_uint32),
    ("cg", "CGDisplayBounds", [ctypes.c_uint32], _Rect),
    ("cg", "CGSessionCopyCurrentDictionary", [], _P),
]

_AX_POINT, _AX_SIZE = 1, 2  # AXValueType kAXValueCGPointType, kAXValueCGSizeType
_NUM_SINT64, _NUM_DOUBLE = 4, 13  # CFNumberType
_MOUSE_MOVED, _MOUSE_DOWN, _MOUSE_UP = 5, 1, 2


class CtypesBackend(object):
    """Real accessibility backend. Needs macOS and the Accessibility permission."""

    supports_click_guard = True

    def __init__(self):
        self.cf = ctypes.CDLL(_CF_PATH)
        self.ax = ctypes.CDLL(_AS_PATH)
        self.cg = ctypes.CDLL(_CG_PATH)
        libraries = {"cf": self.cf, "ax": self.ax, "cg": self.cg}
        for library, name, argtypes, restype in _SIGNATURES:
            function = getattr(libraries[library], name)
            function.argtypes = argtypes
            function.restype = restype
        self._true = ctypes.c_void_p.in_dll(self.cf, "kCFBooleanTrue")
        self._buffer = ctypes.create_string_buffer(8192)
        self._keys = {}
        self._held = []

    # -- CoreFoundation helpers ------------------------------------------------------------

    def _key(self, name):
        if name not in self._keys:
            self._keys[name] = self.cf.CFStringCreateWithCString(None, name.encode("utf-8"), _UTF8)
        return self._keys[name]

    def _attr(self, element, name):
        """Copy of an attribute value (caller releases), or None."""
        result = _P()
        code = self.ax.AXUIElementCopyAttributeValue(element, self._key(name), ctypes.byref(result))
        return result.value if code == 0 and result.value else None

    def _string(self, value):
        if self.cf.CFGetTypeID(value) != self.cf.CFStringGetTypeID():
            return None
        if self.cf.CFStringGetCString(value, self._buffer, len(self._buffer), _UTF8):
            return self._buffer.value.decode("utf-8", "replace")
        return "<too long>"

    def _number(self, value):
        if self.cf.CFGetTypeID(value) != self.cf.CFNumberGetTypeID():
            return None
        if self.cf.CFNumberIsFloatType(value):
            holder = ctypes.c_double()
            if not self.cf.CFNumberGetValue(value, _NUM_DOUBLE, ctypes.byref(holder)):
                return None
            return "%g" % holder.value
        holder = ctypes.c_int64()
        if not self.cf.CFNumberGetValue(value, _NUM_SINT64, ctypes.byref(holder)):
            return None
        return str(holder.value)

    def _text(self, element, name):
        value = self._attr(element, name)
        if value is None:
            return None
        try:
            return self._string(value)
        finally:
            self.cf.CFRelease(value)

    def _value_text(self, element):
        value = self._attr(element, "AXValue")
        if value is None:
            return None
        try:
            text = self._string(value)
            if text is None:
                text = self._number(value)
            return None if text is None else text[:500]
        finally:
            self.cf.CFRelease(value)

    def _enabled(self, element):
        value = self._attr(element, "AXEnabled")
        if value is None:
            return None
        try:
            return value == self._true.value
        finally:
            self.cf.CFRelease(value)

    def _ax_struct(self, element, name, kind, struct):
        value = self._attr(element, name)
        if value is None:
            return None
        try:
            holder = struct()
            if not self.ax.AXValueGetValue(value, kind, ctypes.byref(holder)):
                return None
            return holder
        finally:
            self.cf.CFRelease(value)

    def _frame(self, element):
        point = self._ax_struct(element, "AXPosition", _AX_POINT, _Point)
        size = self._ax_struct(element, "AXSize", _AX_SIZE, _Size)
        if point is None or size is None:
            return None
        return [round(point.x, 1), round(point.y, 1), round(size.w, 1), round(size.h, 1)]

    def _set_ax_struct(self, element, name, kind, holder):
        value = self.ax.AXValueCreate(kind, ctypes.byref(holder))
        if not value:
            return -1
        try:
            return self.ax.AXUIElementSetAttributeValue(element, self._key(name), value)
        finally:
            self.cf.CFRelease(value)

    def _release_held(self):
        while self._held:
            self.cf.CFRelease(self._held.pop())

    def close(self):
        self._release_held()

    # -- process and session state ---------------------------------------------------------

    def pid_for(self, process):
        result = subprocess.run(["pgrep", "-x", "--", process], stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, universal_newlines=True)
        words = result.stdout.split()
        return int(words[0]) if words else None

    def trusted(self):
        return bool(self.ax.AXIsProcessTrusted())

    def screen_locked(self):
        try:
            session = self.cg.CGSessionCopyCurrentDictionary()
            if not session:
                return True  # fail closed: input must not be posted when the session is unknown
            try:
                value = self.cf.CFDictionaryGetValue(session, self._key("CGSSessionScreenIsLocked"))
                if not value:
                    return True  # fail closed: a missing lock key is not evidence of an unlocked screen
                if value == self._true.value:
                    return True
                number = self._number(value)
                return number not in (None, "0")
            finally:
                self.cf.CFRelease(session)
        except Exception:
            return True  # fail closed on any session-state error

    # -- tree ------------------------------------------------------------------------------

    def _node(self, element, index, depth):
        return {
            "i": index, "depth": depth,
            "role": self._text(element, "AXRole"), "subrole": self._text(element, "AXSubrole"),
            "id": self._text(element, "AXIdentifier"), "title": self._text(element, "AXTitle"),
            "description": self._text(element, "AXDescription"),
            "value": self._value_text(element), "enabled": self._enabled(element),
            "frame": self._frame(element),
        }

    def _walk(self, element, depth, limits, out):
        if (len(out) >= MAX_NODES or depth > limits[0]
                or self._text(element, "AXRole") == "AXMenuBar"):
            return
        self._held.append(self.cf.CFRetain(element))
        out.append((element, self._node(element, len(out), depth)))
        children = self._attr(element, "AXChildren")
        if children is None:
            return
        try:
            for index in range(min(self.cf.CFArrayGetCount(children), limits[1])):
                if len(out) >= MAX_NODES:
                    break  # one request must not walk an unbounded tree
                self._walk(self.cf.CFArrayGetValueAtIndex(children, index), depth + 1, limits, out)
        finally:
            self.cf.CFRelease(children)

    def snapshot(self, pid, max_depth=25, max_children=400):
        self._release_held()
        app = self.ax.AXUIElementCreateApplication(pid)
        try:
            self.ax.AXUIElementSetMessagingTimeout(app, 3.0)
            out = []
            self._walk(app, 0, (max_depth, max_children), out)
            return out
        finally:
            self.cf.CFRelease(app)

    def _window_element(self, pid):
        """Retained first AXWindow child of the application (caller releases), or None."""
        app = self.ax.AXUIElementCreateApplication(pid)
        try:
            self.ax.AXUIElementSetMessagingTimeout(app, 3.0)
            children = self._attr(app, "AXChildren")
            if children is None:
                return None
            try:
                for index in range(self.cf.CFArrayGetCount(children)):
                    child = self.cf.CFArrayGetValueAtIndex(children, index)
                    if self._text(child, "AXRole") == "AXWindow":
                        return self.cf.CFRetain(child)
                return None
            finally:
                self.cf.CFRelease(children)
        finally:
            self.cf.CFRelease(app)

    def window_frame(self, pid):
        window = self._window_element(pid)
        if window is None:
            return None
        try:
            frame = self._frame(window)
            window_id = self._window_id(window)
        finally:
            self.cf.CFRelease(window)
        if frame is None:
            return None
        out = {"x": frame[0], "y": frame[1], "w": frame[2], "h": frame[3]}
        if window_id:
            out["id"] = window_id  # CGWindowID: lets screencapture -l grab this window alone
        return out

    def _window_id(self, window):
        """The window's CGWindowID via HIServices' _AXUIElementGetWindow, or None."""
        try:
            function = self.ax._AXUIElementGetWindow
        except AttributeError:
            return None
        function.argtypes = [_P, ctypes.POINTER(ctypes.c_uint32)]
        function.restype = ctypes.c_int32
        number = ctypes.c_uint32(0)
        if function(window, ctypes.byref(number)) != 0:
            return None
        return int(number.value) or None

    def display_frame(self):
        bounds = self.cg.CGDisplayBounds(self.cg.CGMainDisplayID())
        return {"x": bounds.x, "y": bounds.y, "w": bounds.w, "h": bounds.h}

    # -- actions ---------------------------------------------------------------------------

    def press(self, handle):
        return self.ax.AXUIElementPerformAction(handle, self._key("AXPress"))

    def focus(self, handle):
        return self.ax.AXUIElementSetAttributeValue(handle, self._key("AXFocused"), self._true)

    def owns_point(self, pid, x, y):
        """Fail closed unless the topmost element at the point belongs to our target window."""
        window = self._window_element(pid)
        if window is None:
            return False
        system = self.ax.AXUIElementCreateSystemWide()
        element = _P()
        hit_window = None
        try:
            code = self.ax.AXUIElementCopyElementAtPosition(system, x, y, ctypes.byref(element))
            if code != 0 or not element.value:
                return False
            if self.cf.CFEqual(element.value, window):
                return True
            hit_window = self._attr(element.value, "AXWindow")
            return bool(hit_window and self.cf.CFEqual(hit_window, window))
        finally:
            for value in (hit_window, element.value, system, window):
                if value:
                    self.cf.CFRelease(value)

    def _post_to_pid(self, pid, event):
        try:
            self.cg.CGEventPostToPid(pid, event)
        finally:
            self.cf.CFRelease(event)

    def type_text(self, pid, text):
        for char in text:
            units = char.encode("utf-16-le")
            count = len(units) // 2
            buffer = (ctypes.c_uint16 * count).from_buffer_copy(units)
            for down in (True, False):
                event = self.cg.CGEventCreateKeyboardEvent(None, 0, down)
                self.cg.CGEventKeyboardSetUnicodeString(event, count, buffer)
                self._post_to_pid(pid, event)
            time.sleep(0.02)

    def key(self, pid, code, count):
        for _ in range(count):
            for down in (True, False):
                self._post_to_pid(pid, self.cg.CGEventCreateKeyboardEvent(None, code, down))
            time.sleep(0.15)

    def _mouse(self, kind, x, y):
        event = self.cg.CGEventCreateMouseEvent(None, kind, _Point(x, y), 0)
        try:
            self.cg.CGEventPost(0, event)
        finally:
            self.cf.CFRelease(event)

    def click(self, x, y, before_event=None):
        for kind in (_MOUSE_MOVED, _MOUSE_DOWN, _MOUSE_UP):
            if kind == _MOUSE_DOWN and before_event is not None and not before_event():
                return False
            self._mouse(kind, x, y)
            time.sleep(0.08)
        return True

    def scroll(self, x, y, amount, steps, direction, before_event=None):
        self._mouse(_MOUSE_MOVED, x, y)
        time.sleep(0.05)
        delta = -int(amount) if direction == "down" else int(amount)
        for _ in range(int(steps)):
            event = self.cg.CGEventCreateScrollWheelEvent(None, 0, 1, delta)
            try:
                if before_event is not None and not before_event():
                    return False
                self.cg.CGEventPost(0, event)
            finally:
                self.cf.CFRelease(event)
            time.sleep(0.05)

    def raise_app(self, pid):
        window = self._window_element(pid)
        if window is not None:
            try:
                self.ax.AXUIElementPerformAction(window, self._key("AXRaise"))
            finally:
                self.cf.CFRelease(window)
        app = self.ax.AXUIElementCreateApplication(pid)
        try:
            self.ax.AXUIElementSetAttributeValue(app, self._key("AXFrontmost"), self._true)
        finally:
            self.cf.CFRelease(app)

    def set_window(self, pid, move, size):
        window = self._window_element(pid)
        if window is None:
            return -1
        try:
            code = 0
            if move is not None:
                code = self._set_ax_struct(window, "AXPosition", _AX_POINT, _Point(move[0], move[1]))
            if code == 0 and size is not None:
                code = self._set_ax_struct(window, "AXSize", _AX_SIZE, _Size(size[0], size[1]))
            return code
        finally:
            self.cf.CFRelease(window)

    def wake(self):
        subprocess.Popen(["caffeinate", "-u", "-t", "2"], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        time.sleep(0.5)


# ---------------------------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------------------------

def _error_response(code, error):
    return {
        "ok": False, "code": code, "error": error, "pid": None, "window": None, "display": None,
        "nodes": [], "element": None, "candidates": [], "rounds": 0, "elapsed_s": 0.0,
        "ax_code": None, "total": 0,
    }


def _parse_request(argv):
    if not argv:
        return None, _error_response("bad_request", "usage: mac_ax.py '<request JSON>'")
    try:
        request = json.loads(argv[0])
    except ValueError as exc:
        return None, _error_response("bad_request", "request is not valid JSON: %s" % exc)
    if not isinstance(request, dict):
        return None, _error_response("bad_request", "request must be a JSON object")
    return request, None


def _run(request, backend_factory):
    backend = (backend_factory or CtypesBackend)()
    try:
        return handle(request, backend)
    finally:
        close = getattr(backend, "close", None)
        if callable(close):
            close()


def main(argv=None, backend_factory=None):
    """Print one JSON response line; return 0 whenever a response was printed."""
    argv = sys.argv[1:] if argv is None else argv
    request, response = _parse_request(argv)
    if response is None:
        try:
            response = _run(request, backend_factory)
        except Exception as exc:  # noqa: BLE001 - the contract is one JSON line, never a traceback
            response = _error_response("ax_error", "%s: %s" % (type(exc).__name__, exc))
    sys.stdout.write(json.dumps(response) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
