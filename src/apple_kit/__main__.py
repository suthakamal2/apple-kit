from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    """Forward to the Mac on a non-Darwin host, else run the CLI locally."""
    args = list(sys.argv[1:]) if argv is None else list(argv)
    from apple_kit import remote

    if remote.should_forward(args):
        return remote.forward(args)
    from apple_kit.cli import main as cli_main

    return cli_main(args)


if __name__ == "__main__":
    sys.exit(main())
