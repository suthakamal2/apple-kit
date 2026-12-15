"""Scaffold a new Apple-platform app: the Core/Shell split, generated from bundled templates.

Every native watch/phone/tablet/Vision Pro app starts as a Foundation-only **Core** SwiftPM
package that builds and unit-tests on Linux. The Mac-only Shell (the Xcode/SwiftUI target) is
added later, only when you need pixels or a device. This group generates the Core so the
Core/Shell split is the default, not an act of discipline.

What it writes under ``<apps-dir>/<slug>/``::

    Core/Package.swift                                  Foundation-only, no Apple frameworks
    Core/Sources/<Module>Core/<Module>Core.swift        a pure type + a capability protocol
    Core/Tests/<Module>CoreTests/<Module>CoreTests.swift  a passing test using a fake
    Core/.gitignore                                     .build/, .swiftpm/, Package.resolved
    README.md                                           Core/Shell convention + how to ship
    apple.toml                                          starter project file (only if absent)

The generated package is "born green": ``swift build`` and ``swift test`` pass immediately.
"""

from __future__ import annotations

import re
from pathlib import Path

from apple_kit.receipt import Receipt

TEMPLATES = Path(__file__).parent / "templates" / "core-shell"

# Apple platform → SwiftPM minimum-version literal for Package.swift.
PLATFORM_MAP = {
    "macos": ".macOS(.v13)",
    "ios": ".iOS(.v16)",
    "watchos": ".watchOS(.v9)",
    "visionos": ".visionOS(.v1)",
    "tvos": ".tvOS(.v16)",
}
DEFAULT_PLATFORMS = ["macos", "ios", "watchos", "visionos"]

# (template path, output path) relative to the app folder; both may carry __MODULE__.
FILES = (
    ("Package.swift.tmpl", "Core/Package.swift"),
    ("Sources/__MODULE__Core/__MODULE__Core.swift.tmpl", "Core/Sources/__MODULE__Core/__MODULE__Core.swift"),
    ("Tests/__MODULE__CoreTests/__MODULE__CoreTests.swift.tmpl",
     "Core/Tests/__MODULE__CoreTests/__MODULE__CoreTests.swift"),
    ("gitignore.tmpl", "Core/.gitignore"),
    ("README.md.tmpl", "README.md"),
)
PROJECT_TEMPLATE = "apple.toml.tmpl"
PROJECT_FILE = "apple.toml"


def slugify(name: str) -> str:
    """A kebab-case directory name, matching the app folder convention (demo-app)."""
    s = re.sub(r"[^0-9A-Za-z]+", "-", name).strip("-").lower()
    return s or "app"


def module_name(name: str) -> str:
    """PascalCase Swift module base (internal caps preserved): demo-vision → DemoVision."""
    parts = [p for p in re.split(r"[^0-9A-Za-z]+", name) if p]
    return "".join(p[:1].upper() + p[1:] for p in parts) or "App"


def render(text: str, values: dict[str, str]) -> str:
    """Substitute ``__SLUG__``, ``__MODULE__`` and ``__PLATFORMS__`` (no template engine)."""
    for key, value in values.items():
        text = text.replace(f"__{key}__", value)
    return text


def _validate_name(name: str) -> None:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must be a non-empty string")
    if not re.match(r"[^a-zA-Z0-9]*[a-zA-Z]", name):
        raise ValueError(f"invalid name {name!r}: first alphanumeric character must be an ASCII letter (e.g. demo-app)")


def _values(name: str, platforms: list[str]) -> dict[str, str]:
    return {
        "SLUG": slugify(name),
        "MODULE": module_name(name),
        "PLATFORMS": ", ".join(PLATFORM_MAP[p] for p in platforms),
    }


def _check_target(app_dir: Path, target: Path) -> None:
    """Never replace linked files or descend through links inside the generated tree."""
    current = target
    while current != app_dir.parent:
        if current.is_symlink():
            raise ValueError(f"refusing to write through symlink: {current}")
        current = current.parent
    if target.exists() and not target.is_file():
        raise FileExistsError(f"{target} is not a regular file")


def generate(name: str, platforms: list[str], apps_dir: Path, force: bool) -> Path:
    """Write the Core package skeleton. Returns the package dir. Raises on conflict."""
    _validate_name(name)
    if len(set(platforms)) != len(platforms):
        raise ValueError("duplicate platforms: specify each platform once")
    for p in platforms:
        if p not in PLATFORM_MAP:
            raise ValueError(f"unknown platform '{p}' (choose from {', '.join(PLATFORM_MAP)})")
    values = _values(name, platforms)
    app_dir = Path(apps_dir) / slugify(name)
    pkg_dir = app_dir / "Core"
    if not force:
        for path in (pkg_dir, app_dir / "README.md"):
            if path.exists() or path.is_symlink():
                raise FileExistsError(f"{path} already exists (use --force to overwrite)")

    files = [(template, app_dir / render(output, values)) for template, output in FILES]
    project = app_dir / PROJECT_FILE
    if not project.exists():
        files.append((PROJECT_TEMPLATE, project))
    for _, target in files:
        _check_target(app_dir, target)

    for template, target in files:
        content = render((TEMPLATES / template).read_text(encoding="utf-8"), values)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w" if force and target != project else "x", encoding="utf-8") as stream:
            stream.write(content)
    return pkg_dir


def template_names() -> list[str]:
    """The bundled template sets (directories beside ``scaffold.py`` that hold ``*.tmpl`` files)."""
    root = TEMPLATES.parent
    if not root.is_dir():
        return []
    return sorted(p.name for p in root.iterdir() if p.is_dir() and any(p.rglob("*.tmpl")))


def _platforms(raw: str) -> list[str]:
    return [p.strip().lower() for p in raw.split(",") if p.strip()]


# The verbs of the `init` group; the first word after `init` matches one of these,
# otherwise it is a shorthand app name for the default `core` template.
_INIT_VERBS = ("core", "list-templates")


def expand_shorthand(argv: list[str]) -> list[str]:
    """Rewrite `init <name> ...` into `init core <name> ...` (argv preprocessing, pre-argparse).

    Only a first argument that is none of the registered verb/template names and does
    not start with ``-`` counts as the shorthand; `init core`, `init list-templates`
    and flag-invocations (`init --help`) pass through unchanged.
    """
    if not argv:
        return argv
    first = argv[0]
    if first in _INIT_VERBS or first.startswith("-"):
        return argv
    return ["core", *argv]


def _core(args) -> Receipt:
    receipt = Receipt(command="init core")
    platforms = _platforms(args.platforms)
    with receipt.stage("scaffold") as stage:
        pkg_dir = generate(args.name, platforms, Path(args.apps_dir), args.force)
        receipt.artefacts.append(str(pkg_dir))
        stage.data.update(package=str(pkg_dir), platforms=platforms)
        stage.detail = f"scaffolded {pkg_dir}"
    return receipt


def _list(_args) -> Receipt:
    receipt = Receipt(command="init list-templates")
    with receipt.stage("scaffold") as stage:
        names = template_names()
        receipt.context["stdout"] = "\n".join(names)
        stage.data["templates"] = names
        stage.detail = f"{len(names)} template set(s)"
    return receipt


def register(subparsers) -> None:
    group = subparsers.add_parser("init", help="scaffold a new app project")
    verbs = group.add_subparsers(dest="verb", required=True)
    core = verbs.add_parser("core", help="generate a Foundation-only Core SwiftPM package")
    core.add_argument("name", help="app name, e.g. demo-app")
    core.add_argument(
        "--platforms",
        default=",".join(DEFAULT_PLATFORMS),
        help=f"comma-separated (default: {','.join(DEFAULT_PLATFORMS)}; choices: {','.join(PLATFORM_MAP)})",
    )
    core.add_argument("--apps-dir", default="apps", help="directory that holds app folders (default: ./apps)")
    core.add_argument("--force", action="store_true", help="overwrite template files including README.md, preserving apple.toml")
    core.set_defaults(handler=_core)
    listing = verbs.add_parser("list-templates", help="list the bundled template sets")
    listing.set_defaults(handler=_list)
