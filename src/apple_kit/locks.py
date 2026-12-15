"""Cross-process locks for simulators, devices and DerivedData, shared by direct sessions and workers."""

from __future__ import annotations

import fcntl
import hashlib
import os
import time
from contextlib import contextmanager
from pathlib import Path

LOCK_DIR = Path("~/Library/Caches/apple-kit/locks").expanduser()


class LockTimeout(TimeoutError):
    pass


def _path(name: str) -> Path:
    LOCK_DIR.mkdir(parents=True, exist_ok=True)
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in name)[:80]
    return LOCK_DIR / f"{safe}-{hashlib.sha1(name.encode()).hexdigest()[:8]}.lock"


def holder(name: str) -> str:
    """The current (or last) holder line of lock ``name``: ``pid=.. since=..[ what=..]``, or ``?``."""
    try:
        return _path(name).read_text(errors="replace").strip() or "?"
    except OSError:
        return "?"


@contextmanager
def hold(name: str, timeout: float = 600, poll: float = 0.5, note: str | None = None):
    """Exclusive lock on ``name`` (e.g. ``sim:<udid>``). Raises LockTimeout after ``timeout`` seconds.

    ``note`` (what the holder is doing) is recorded beside the pid so waiters can name the holder.
    """
    path = _path(name)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    holder = path.read_text(errors="replace").strip() if path.exists() else "?"
                    raise LockTimeout(f"lock {name!r} busy for {timeout:.0f}s (holder: {holder})") from None
                time.sleep(poll)
        os.ftruncate(fd, 0)
        text = f"pid={os.getpid()} since={time.strftime('%H:%M:%S')}"
        if note:
            text += f" what={' '.join(note.split())}"
        os.write(fd, text.encode())
        yield path
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
