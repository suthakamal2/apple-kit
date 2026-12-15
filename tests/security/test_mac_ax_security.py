"""Security regressions for ``apple_kit.mac_ax``.

Covers option-shaped process names, pid/process binding, fail-closed screen-lock detection,
the click re-check, the text cap and the tree node cap.
"""

from __future__ import annotations

import subprocess
import types

import pytest

from apple_kit import mac_ax

WINDOW = {"x": 0.0, "y": 0.0, "w": 1000.0, "h": 800.0}
DISPLAY = {"x": 0.0, "y": 0.0, "w": 1440.0, "h": 900.0}


class Backend:
    def __init__(self, nodes=None, pid=4242, locked=False, trusted=True, owns=(True, True)):
        self.nodes = list(nodes or [])
        self.pid = pid
        self._locked = locked
        self._trusted = trusted
        self.owns = list(owns)
        self.events = []
        self.calls = []

    def pid_for(self, process):
        self.calls.append(("pid_for", process))
        return self.pid

    def trusted(self):
        return self._trusted

    def screen_locked(self):
        return self._locked

    def snapshot(self, pid, max_depth=25, max_children=400):
        return [(i, dict(n)) for i, n in enumerate(self.nodes)]

    def window_frame(self, pid):
        return WINDOW

    def display_frame(self):
        return DISPLAY

    def press(self, handle):
        return 0

    def focus(self, handle):
        return 0

    def owns_point(self, pid, x, y):
        self.calls.append(("owns_point", x, y))
        return self.owns.pop(0) if self.owns else True

    def raise_app(self, pid):
        pass

    def click(self, x, y):
        self.events.append("click")
        return True

    def type_text(self, pid, text):
        self.events.append("type_text")

    def key(self, pid, code, count):
        self.events.append("key")

    def wake(self):
        pass

    def scroll(self, x, y, amount, steps, direction, before_event=None):
        return True


def node(**over):
    base = {"i": 0, "depth": 1, "role": "AXButton", "subrole": None, "id": "b1",
            "title": "B", "description": None, "value": None, "enabled": True,
            "frame": [10.0, 10.0, 20.0, 20.0]}
    base.update(over)
    return base


def run(request, backend=None):
    return mac_ax.handle(request, backend or Backend(), clock=lambda: 0.0, sleep=lambda _s: None)


# -- 9a. pgrep cannot be turned into an option or a command -------------------

@pytest.mark.parametrize("process", ["--help", "-x", "a;b", "a b`id`", "a|b", "a$(id)", "x" * 65,
                                     "a/b", "a\x00b"])
def test_process_names_that_could_steer_pgrep_are_bad_requests(process):
    result = run({"op": "tree", "process": process}, Backend())
    assert result["code"] == "bad_request"
    assert "process must" in result["error"]


def test_legitimate_process_names_are_accepted():
    params, error = mac_ax._validate({"op": "tree", "process": "My App (Helper).x2"})
    assert error is None and params["process"] == "My App (Helper).x2"


def test_a_trailing_newline_is_not_smuggled_past_the_anchor():
    """``$`` alone would accept 'KitHealth\\n'; fullmatch must reject the newline."""
    result = run({"op": "tree", "process": "KitHealth\n"}, Backend())
    assert result["code"] == "bad_request"
    assert "process must" in result["error"]


def test_pid_for_passes_the_double_dash_separator(monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = list(argv)
        return types.SimpleNamespace(stdout="123\n", returncode=0)

    monkeypatch.setattr(mac_ax.subprocess, "run", fake_run)
    backend = object.__new__(mac_ax.CtypesBackend)
    assert mac_ax.CtypesBackend.pid_for(backend, "MyApp") == 123
    assert seen["argv"] == ["pgrep", "-x", "--", "MyApp"]


def test_a_process_name_cannot_reach_pid_for_through_handle(monkeypatch):
    called = []
    monkeypatch.setattr(mac_ax.subprocess, "run",
                        lambda argv, **kw: called.append(argv) or types.SimpleNamespace(stdout=""))
    result = run({"op": "tree", "process": "--help"}, Backend())
    assert result["code"] == "bad_request" and called == []


# -- 9b. a supplied pid must belong to the named process ----------------------

def test_supplied_pid_must_match_the_named_process():
    backend = Backend(pid=4242)
    result = run({"op": "frame", "pid": 99}, backend)
    assert result["ok"] is False and result["code"] == "not_permitted"
    assert backend.calls == [("pid_for", "KitHealth")]


def test_supplied_pid_that_matches_is_used():
    backend = Backend(pid=4242)
    result = run({"op": "frame", "pid": 4242}, backend)
    assert result["ok"] is True and result["pid"] == 4242


def test_pid_mismatch_blocks_input_delivery():
    backend = Backend(nodes=[node()], pid=4242)
    result = run({"op": "type", "text": "x", "pid": 7}, backend)
    assert result["code"] == "not_permitted"
    assert backend.events == []


# -- 9c. screen_locked fails closed -------------------------------------------

def test_screen_locked_is_true_when_the_session_dictionary_is_missing():
    backend = object.__new__(mac_ax.CtypesBackend)
    backend.cg = types.SimpleNamespace(CGSessionCopyCurrentDictionary=lambda: None)
    backend.cf = types.SimpleNamespace()
    assert mac_ax.CtypesBackend.screen_locked(backend) is True


def test_screen_locked_is_true_when_the_session_probe_raises():
    def boom():
        raise OSError("no window server")

    backend = object.__new__(mac_ax.CtypesBackend)
    backend.cg = types.SimpleNamespace(CGSessionCopyCurrentDictionary=boom)
    backend.cf = types.SimpleNamespace()
    assert mac_ax.CtypesBackend.screen_locked(backend) is True


def test_screen_locked_is_true_when_the_lock_key_is_missing():
    released = []
    backend = object.__new__(mac_ax.CtypesBackend)
    backend.cg = types.SimpleNamespace(CGSessionCopyCurrentDictionary=lambda: object())
    backend.cf = types.SimpleNamespace(CFDictionaryGetValue=lambda session, key: None,
                                       CFRelease=released.append)
    backend._key = lambda name: name
    assert mac_ax.CtypesBackend.screen_locked(backend) is True
    assert len(released) == 1


# -- 9d. the click path re-checks ownership just before mouse-down ------------

def test_click_rechecks_ownership_immediately_before_posting():
    backend = Backend(nodes=[node()], owns=[True, False])
    result = run({"op": "click", "match": {"id": "b1"}}, backend)
    assert result["ok"] is False and result["code"] == "ax_error"
    assert backend.events == []  # no click was posted
    assert [c for c in backend.calls if c[0] == "owns_point"] == [
        ("owns_point", 20.0, 20.0), ("owns_point", 20.0, 20.0)]


def test_guarded_backend_rechecks_between_move_and_press(monkeypatch):
    """The real backend runs the guard after the mouse-move and before the button press."""
    events = []

    backend = object.__new__(mac_ax.CtypesBackend)
    backend._mouse = lambda kind, x, y: events.append(kind)
    monkeypatch.setattr(mac_ax.time, "sleep", lambda _s: None)

    def guard():
        events.append("guard")
        return False

    assert mac_ax.CtypesBackend.click(backend, 5, 6, before_event=guard) is False
    assert events == [mac_ax._MOUSE_MOVED, "guard"]


def test_click_is_posted_when_ownership_still_holds():
    backend = Backend(nodes=[node()], owns=[True, True])
    result = run({"op": "click", "match": {"id": "b1"}}, backend)
    assert result["ok"] is True
    assert backend.events == ["click"]


# -- 9e. input size caps ------------------------------------------------------

def test_type_text_longer_than_4096_characters_is_a_bad_request():
    backend = Backend()
    result = run({"op": "type", "text": "a" * 4097}, backend)
    assert result["code"] == "bad_request"
    assert backend.events == []


def test_type_text_at_the_cap_is_accepted():
    backend = Backend()
    result = run({"op": "type", "text": "a" * 4096}, backend)
    assert result["ok"] is True and backend.events == ["type_text"]


class _StubCF:
    def __init__(self, children):
        self._children = children

    def CFArrayGetCount(self, children):
        return len(self._children)

    def CFArrayGetValueAtIndex(self, children, index):
        return self._children[index]

    def CFRetain(self, element):
        return element

    def CFRelease(self, value):
        pass


class _TreeBackend:
    """Just enough of CtypesBackend for the real ``_walk`` recursion."""

    def __init__(self):
        self._element = object()
        self._children = [self._element] * 400
        self.cf = _StubCF(self._children)
        self._held = []

    def _text(self, element, name):
        return "AXGroup"

    def _attr(self, element, name):
        return self._children

    def _node(self, element, index, depth):
        return {"i": index, "depth": depth}

    def _walk(self, element, depth, limits, out):
        mac_ax.CtypesBackend._walk(self, element, depth, limits, out)


def test_tree_walk_stops_at_the_global_node_cap():
    backend = _TreeBackend()
    out = []
    backend._walk(backend._element, 0, (25, 400), out)
    assert len(out) == mac_ax.MAX_NODES == 5000
