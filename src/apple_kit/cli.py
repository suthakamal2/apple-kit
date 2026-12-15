"""``apple`` CLI: a lazy group dispatcher. Only ``receipt`` is imported until a group is invoked."""

from __future__ import annotations

import argparse
import importlib
import sys
from typing import Any

from apple_kit import __version__
from apple_kit.receipt import Receipt

PROG = "apple"
USAGE = f"usage: {PROG} [--json] <group> <command> [options]"

# group -> (module name under apple_kit, one-line help)
GROUPS: dict[str, tuple[str, str]] = {
    "init": ("scaffold", "create a portable Swift package, tests and starter apple.toml"),
    "signing": ("signing", "inspect and repair signing: profiles, entitlements, teams"),
    "swift": ("swift_gate", "check, build and test Swift packages"),
    "exec": ("aqua", "run a command in the Mac GUI session"),
    "toolchain": ("toolchain", "select and verify Xcode/Swift toolchains"),
    "sim": ("sim", "manage simulators: boot, install, launch and inspect apps"),
    "device": ("device", "manage physical devices: install, deploy, log"),
    "mac": ("mac", "build, sign and deploy an iOS app natively on Apple silicon"),
    "scenario": ("scenario", "replay scripted simulator scenarios"),
    "agent": ("agent", "drive a simulator using a model and optional UI assertion"),
    "host": ("governor", "inspect and tune host resource governance"),
}


class _Parser(argparse.ArgumentParser):
    """``argparse`` that raises instead of exiting, so ``main`` returns the exit code."""

    def error(self, message: str):  # type: ignore[override]
        raise _ParseError(message)

    def exit(self, status: int = 0, message: str | None = None):  # type: ignore[override]
        raise _ParseError(message or f"exit {status}", status)


class _ParseError(Exception):
    def __init__(self, message: str, status: int = 2) -> None:
        super().__init__(message)
        self.status = status


def _usage_text() -> str:
    lines = [USAGE, "", "groups:"]
    width = max(len(g) for g in GROUPS)
    for group, (_, help_text) in GROUPS.items():
        lines.append(f"  {group:<{width}}  {help_text}")
    lines += ["", "options:", "  -h, --help   show this help and exit", "  --version     print the version and exit",
              "  --json        emit a JSON receipt on stdout"]
    return "\n".join(lines)


def _load_group(group: str) -> Any:
    """Import the backing module for ``group``. Returns None when it is not shipped in this build."""
    module = GROUPS[group][0]
    dotted = f"apple_kit.{module}"
    try:
        return importlib.import_module(dotted)
    except ModuleNotFoundError as e:
        if e.name == dotted:
            return None
        raise


def _blocked_receipt(group: str) -> Receipt:
    receipt = Receipt(command=group)
    receipt.add("load", "blocked", f"group '{group}' is not available in this build")
    return receipt


def _emit(receipt: Receipt, as_json: bool) -> int:
    try:
        evidence = receipt.evidence_dir() / "receipt.json"
        receipt.artefacts.append(str(evidence))
        try:
            evidence.write_text(receipt.to_json(), encoding="utf-8")
        except OSError:
            receipt.artefacts.pop()
            raise
    except OSError as exc:
        print(f"apple: could not save receipt: {exc}", file=sys.stderr)
    if as_json:
        print(receipt.to_json())
    else:
        out = receipt.summary()
        extra = receipt.context.get("stdout")
        if isinstance(extra, str) and extra:
            out = f"{out}\n{extra}"
        print(out)
    return receipt.exit_code


def _split_json(argv: list[str]) -> tuple[list[str], bool]:
    end = argv.index("--") if "--" in argv else len(argv)
    head = argv[:end]
    return [arg for arg in head if arg != "--json"] + argv[end:], "--json" in head


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    args, as_json = _split_json(list(argv))

    if not args:
        print(_usage_text(), file=sys.stderr)
        return 2
    first = args[0]
    if first in ("-h", "--help"):
        print(_usage_text())
        return 0
    if first == "--version":
        print(f"apple-kit {__version__}")
        return 0
    if first.startswith("-"):
        print(f"{PROG}: error: unrecognised option {first!r}\n{USAGE}", file=sys.stderr)
        return 2

    group = first
    if group not in GROUPS:
        print(f"{PROG}: error: unknown group {group!r} (try `{PROG} --help`)\n{USAGE}", file=sys.stderr)
        return 2

    module = _load_group(group)
    if module is None:
        return _emit(_blocked_receipt(group), as_json)

    parser = _Parser(prog=PROG, add_help=False)
    sub = parser.add_subparsers(dest="group", required=True)
    module.register(sub)
    group_parser = next(
        a for a in parser._actions if isinstance(a, argparse._SubParsersAction)
    ).choices[group]
    rest = args[1:]
    if not rest or rest[0] in ("-h", "--help"):
        # `apple <group> --help` (and a bare group name) prints the group's own help —
        # its verbs, not the top-level group list.
        sys.stdout.write(group_parser.format_help())
        return 0
    # A group module may normalise its own argv before argparse sees it
    # (e.g. `apple init <name>` → `apple init core <name>`).
    expand = getattr(module, "expand_shorthand", None)
    if callable(expand) and rest:
        rest = expand(rest)
    try:
        ns = parser.parse_args([group, *rest])  # includes the group word: register() adds a parser named after it
    except _ParseError as e:
        if e.status == 0:  # argparse already printed the help text for `-h`
            return 0
        print(f"{PROG} {group}: error: {e}", file=sys.stderr)
        return 2

    receipt = ns.handler(ns)
    if not isinstance(receipt, Receipt):
        bad = type(receipt).__name__
        receipt = Receipt(command=group)
        receipt.add("run", "failed", f"handler returned {bad}, expected Receipt")
    return _emit(receipt, as_json)
