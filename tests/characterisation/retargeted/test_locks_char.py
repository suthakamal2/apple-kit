"""Characterisation tests for tools/apple/locks.py — pin the oracle's exact current behaviour."""

from __future__ import annotations

import hashlib
import os
import re
import threading

import pytest

from apple_kit import locks


@pytest.fixture
def lockdir(tmp_path, monkeypatch):
    monkeypatch.setattr(locks, "LOCK_DIR", tmp_path / "locks")
    return tmp_path / "locks"


# --- LockTimeout and constants ---------------------------------------------------------------------

def test_lock_timeout_is_timeout_error():
    """LockTimeout subclasses TimeoutError so callers can catch either."""
    assert issubclass(locks.LockTimeout, TimeoutError)


def test_default_lock_dir_matches_contract():
    """LOCK_DIR is the user cache path ~/Library/Caches/apple-kit/locks (module default, pre-fixture)."""
    # relitigate against a pristine import: the expanded path always starts with a '/' on POSIX
    assert str(locks.__dict__.get("LOCK_DIR", "")).endswith("Library/Caches/apple-kit/locks")


# --- _path ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("name,safe", [
    ("plain", "plain"),
    ("sim:UDID-123", "sim_UDID-123"),
    ("a/b/c", "a_b_c"),
    ("with spaces here", "with_spaces_here"),
    ("dots.and-dashes_ok", "dots.and-dashes_ok"),
    ("quote'and\"dquote", "quote_and_dquote"),
    ("back\\slash", "back_slash"),
    ("tab\tchar", "tab_char"),
    ("star*and?query", "star_and_query"),
    ("bracket[s]", "bracket_s_"),
    ("eq=and&amp;", "eq_and_amp_"),
    ("percent%2F", "percent_2F"),
    ("", ""),
])
def test_path_sanitises_name(name, safe, lockdir):
    """Every character not alnum/-/_/. becomes an underscore."""
    p = locks._path(name)
    assert p.name.startswith(safe + "-")
    assert p.parent == lockdir and p.suffix == ".lock"


def test_path_preserves_unicode_alnum(lockdir):
    """str.isalnum() is unicode-aware, so accented letters survive."""
    p = locks._path("sim:café")
    assert p.name.startswith("sim café_".replace(" ", "_") and "sim_café-")


def test_path_truncates_safe_prefix_at_80(lockdir):
    """The sanitised prefix is clamped to 80 characters."""
    name = "x" * 300
    p = locks._path(name)
    prefix = p.name.split("-")[0]
    assert len(prefix) == 80 and prefix == "x" * 80


def test_path_truncation_keeps_leading_then_hash(lockdir):
    """For a >80-char name the prefix is the first 80 safe chars and the hash disambiguates."""
    long_name = "y" * 90
    p = locks._path(long_name)
    h = hashlib.sha1(long_name.encode()).hexdigest()[:8]
    assert p.name == "y" * 80 + f"-{h}.lock"


def test_path_hash_is_sha1_prefix(lockdir):
    """The suffix is the first 8 hex digits of sha1(name)."""
    for name in ("sim:abc", "device:x", "host:build-slot-0"):
        h = hashlib.sha1(name.encode()).hexdigest()[:8]
        assert locks._path(name).name.endswith(f"-{h}.lock")


def test_path_creates_lock_dir(lockdir):
    """_path mkdirs LOCK_DIR with parents."""
    assert not lockdir.exists()
    locks._path("n")
    assert lockdir.is_dir()


def test_path_distinct_names_get_distinct_files(lockdir):
    """Colliding 80-char prefixes are separated by the name hash."""
    a = "a" * 100 + "1"
    b = "a" * 100 + "2"
    assert locks._path(a) != locks._path(b)


def test_path_deterministic(lockdir):
    """Same name yields the same path every time."""
    assert locks._path("weather") == locks._path("weather")


# --- holder ------------------------------------------------------------------------------------------

def test_holder_missing_file_is_question_mark(lockdir):
    """No lock file means holder '?'."""
    assert locks.holder("never-taken") == "?"


def test_holder_empty_file_is_question_mark(lockdir):
    """An blank/whitespace-only holder file reads as '?'."""
    p = locks._path("empty")
    p.write_text("\n  \n")
    assert locks.holder("empty") == "?"


def test_holder_reads_line_stripped(lockdir):
    """holder() strips surrounding whitespace from the file content."""
    p = locks._path("held")
    p.write_text("  pid=42 since=12:00:00 what=build  \n")
    assert locks.holder("held") == "pid=42 since=12:00:00 what=build"


def test_holder_invalid_unicode_replaced(lockdir):
    """Undecodable bytes become U+FFFD instead of raising."""
    p = locks._path("bin")
    p.write_bytes(b"pid=1 \xff\xfe tail")
    assert locks.holder("bin") == "pid=1 \ufffd\ufffd tail"


def test_holder_trailing_newlines_from_real_holds(lockdir):
    """Typical written content round-trips through holder()."""
    with locks.hold("sim:X", note="unit test"):
        assert re.match(r"^pid=\d+ since=\d{2}:\d{2}:\d{2} what=unit test$", locks.holder("sim:X"))


# --- hold ------------------------------------------------------------------------------------------

def test_hold_writes_pid_since_line(lockdir):
    """A held lock records pid= and since=HH:MM:SS in its file."""
    with locks.hold("sim:HOLD"):
        text = locks._path("sim:HOLD").read_text()
        m = re.fullmatch(r"pid=(\d+) since=(\d{2}:\d{2}:\d{2})", text)
        assert m
        assert int(m.group(1)) == os.getpid()


def test_hold_note_recorded_with_whitespace_normalised(lockdir):
    """note words are joined with single spaces, collapsing runs of whitespace."""
    with locks.hold("n", note="a b   c\td\ne"):
        assert "what=a b c d e" in locks.holder("n")


def test_hold_without_note_leaves_no_what(lockdir):
    """Without note the file holds only pid/since."""
    with locks.hold("n2"):
        assert " what=" not in locks.holder("n2")


def test_hold_timeout_zero_on_free_lock(lockdir):
    """timeout=0 acquires immediately when nobody holds the lock."""
    with locks.hold("free1", timeout=0):
        pass


def test_hold_contention_raises_lock_timeout(lockdir):
    """A second hold of the same name fails immediately with LockTimeout."""
    with locks.hold("contested"):
        with pytest.raises(locks.LockTimeout) as ei:
            with locks.hold("contested", timeout=0):
                pass
    assert str(ei.value).startswith("lock 'contested' busy for 0s (holder: pid=")


def test_hold_timeout_message_includes_holder_text(lockdir):
    """The LockTimeout message names the lock, elapsed seconds and the recorded holder."""
    with locks.hold("msg-lock", note="watching tv"):
        with pytest.raises(locks.LockTimeout) as ei:
            with locks.hold("msg-lock", timeout=0):
                pass
    msg = str(ei.value)
    assert msg.startswith("lock 'msg-lock' busy for 0s (holder: pid=")
    assert "what=watching tv" in msg


def test_hold_timeout_message_reports_seconds_formatted(lockdir):
    """The wait duration is rendered with :.0f (round half even)."""
    with locks.hold("fmt"):
        with pytest.raises(locks.LockTimeout) as ei:
            with locks.hold("fmt", timeout=0.5):
                pass
    assert "busy for 0s" in str(ei.value)


def test_hold_different_names_do_not_conflict(lockdir):
    """Two distinct names hold simultaneously."""
    with locks.hold("one", timeout=0.5), locks.hold("two", timeout=0.5):
        pass


def test_hold_released_lock_is_reacquirable(lockdir):
    """After the context exits the lock file can be taken again."""
    with locks.hold("again", timeout=0.5):
        pass
    with locks.hold("again", timeout=0.5):
        pass


def test_hold_replaces_prior_holder_content(lockdir):
    """A fresh hold truncates any previous holder line."""
    p = locks._path("truncate")
    p.write_text("pid=999 since=00:00:00 what=stale")
    with locks.hold("truncate"):
        text = p.read_text()
        assert "stale" not in text and str(os.getpid()) in text


def test_hold_cross_process_contention(lockdir):
    """Another thread holding the lock blocks this one, then releases."""
    got, release, errors = threading.Event(), threading.Event(), []
    t = threading.Thread(target=lambda: (lambda: (
        [locks.hold("cc", timeout=5).__enter__()],
    ))() if False else _hold(got, release, errors))
    t.start()
    assert got.wait(5)
    with pytest.raises(locks.LockTimeout):
        with locks.hold("cc", timeout=0.2):
            pass
    release.set()
    t.join()
    assert not errors
    with locks.hold("cc", timeout=2):
        pass


def _hold(got, release, errors):
    try:
        with locks.hold("cc", timeout=5):
            got.set()
            release.wait(5)
    except Exception as e:  # pragma: no cover
        errors.append(e)


def test_hold_lock_file_mode_is_owner_only(lockdir):
    """The lock file is created 0o600 (umask permitting)."""
    with locks.hold("perm"):
        assert locks._path("perm").stat().st_mode & 0o777 in (0o600, 0o000)


def test_hold_exclusive_fd_released_after_exit(lockdir):
    """Leaving the with block frees the flock: a re-hold in the same process succeeds."""
    with locks.hold("ffd"):
        pass
    p = locks._path("ffd")
    fd = os.open(p, os.O_RDONLY)
    try:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


def test_hold_body_exception_still_releases(lockdir):
    """An exception in the body releases the lock and propagates."""
    with pytest.raises(RuntimeError):
        with locks.hold("boom", timeout=1):
            raise RuntimeError("inside")
    with locks.hold("boom", timeout=0.5):
        pass


def test_hold_returns_the_path(lockdir):
    """hold() yields the lock file path."""
    with locks.hold("yielded") as path:
        assert path == locks._path("yielded")


def test_hold_note_multiline_normalisation_write(lockdir):
    """The written what= run contains no tabs or newlines."""
    with locks.hold("norm", note="line1\nline2\ttab"):
        text = locks._path("norm").read_text()
        assert "line1 line2 tab" in text and "\n" not in text and "\t" not in text


def test_hold_empty_note_is_like_no_note(lockdir):
    """An empty note records nothing (falsy note check)."""
    with locks.hold("n3", note=""):
        assert "what=" not in locks._path("n3").read_text()


def test_hold_poll_uses_short_sleep(lockdir):
    """The default poll interval is 0.5 s (constant documented in the signature)."""
    import inspect
    sig = inspect.signature(locks.hold)
    assert sig.parameters["poll"].default == 0.5
    assert sig.parameters["timeout"].default == 600
    assert sig.parameters["note"].default is None
