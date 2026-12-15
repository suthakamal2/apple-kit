"""Resolve the stable Xcode developer directory without pinning a version.

Order: an explicit override (argument, then ``DEVELOPER_DIR``), then the newest installed
release ``/Applications/Xcode-<version>.app`` (betas never qualify), then ``xcode-select -p``.
No install found raises ``BlockedError``. Shell callers should not rely on ``/usr/bin/python3``
for this: it is an xcrun shim that fails when the active Xcode is gone.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from apple_kit.receipt import BlockedError

APPLICATIONS = Path("/Applications")
_RELEASE = re.compile(r"^Xcode-(\d+(?:\.\d+)*)\.app$")


def _key(app: Path) -> tuple[int, ...]:
    return tuple(int(p) for p in _RELEASE.match(app.name).group(1).split("."))


def release_apps(applications: Path | None = None) -> list[Path]:
    """Installed release Xcodes (``Xcode-<digits.dots>.app`` with a Developer dir), newest first."""
    root = applications or APPLICATIONS
    apps = [p for p in root.glob("Xcode-*.app")
            if _RELEASE.match(p.name) and (p / "Contents/Developer").is_dir()]
    return sorted(apps, key=_key, reverse=True)


def beta_apps(applications: Path | None = None) -> list[Path]:
    root = applications or APPLICATIONS
    return sorted(p for p in root.glob("Xcode*.app")
                  if "beta" in p.name.lower() and (p / "Contents/Developer").is_dir())


def _xcode_select() -> str | None:
    try:
        res = subprocess.run(["xcode-select", "-p"], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    path = res.stdout.strip()
    return path if res.returncode == 0 and path and Path(path).is_dir() else None


def stable_developer_dir(override: str | None = None, *, applications: Path | None = None) -> str:
    """Override, else newest release Xcode, else ``xcode-select -p``; BlockedError when none exist."""
    explicit = override or os.environ.get("DEVELOPER_DIR")
    if explicit:
        return explicit
    releases = release_apps(applications)
    if releases:
        return str(releases[0] / "Contents/Developer")
    selected = _xcode_select()
    if selected:
        return selected
    raise BlockedError(
        f"no Xcode found: DEVELOPER_DIR is unset, no release Xcode-<version>.app in "
        f"{applications or APPLICATIONS}, and `xcode-select -p` gave no usable path"
    )


def device_candidates(applications: Path | None = None) -> list[str]:
    """Developer dirs to try for physical-device SDK coverage: releases newest first, then betas."""
    return [str(p / "Contents/Developer") for p in (*release_apps(applications), *beta_apps(applications))]
