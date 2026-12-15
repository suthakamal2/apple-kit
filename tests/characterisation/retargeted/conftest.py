"""Shared guards for the retargeted characterisation tests.

Merged from the originals' ``toolchain__conftest.py`` and ``sim__conftest.py``:

* the toolchain guard keeps its tests off the real machine (no live Aqua, no global Xcode list,
  no ``DEVELOPER_DIR`` selection). It is applied by ``test_toolchain_char.py`` through the
  ``toolchain_sandbox`` fixture below rather than globally: ``monkeypatch.setattr(tc.locks,
  "LOCK_DIR", ...)`` rebinds an attribute on the *shared* ``apple_kit.locks`` module, so a
  directory-wide autouse hook would leak into every other module's tests in this suite;
* the simulator guard needs no shared hook: ``test_sim_char.py`` carries its own autouse fixture.
"""

from __future__ import annotations

import pytest

from apple_kit import toolchain as tc


@pytest.fixture
def toolchain_sandbox(monkeypatch, tmp_path):
    """Keep one toolchain test off the real machine: no env selection, no global Xcode list,
    locks under tmp_path, and an assertion-raising aqua.run unless a test overrides it."""

    def forbidden(*args, **kwargs):
        raise AssertionError(f"unexpected live Aqua command: {args!r} {kwargs!r}")

    monkeypatch.setattr(tc.aqua, "run", forbidden)
    monkeypatch.setattr(tc, "XCODES", [])
    monkeypatch.delenv("DEVELOPER_DIR", raising=False)
    monkeypatch.setattr(tc.locks, "LOCK_DIR", tmp_path / "locks")
