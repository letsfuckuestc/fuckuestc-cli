"""Ultra-lightweight console entry point avoiding heavy imports for `--version` / `-V`."""

from __future__ import annotations

import sys

from . import __version__


def run() -> None:
    """Console script entry point for both `fu` and `fuckuestc`."""
    args = sys.argv[1:]
    if len(args) == 1 and args[0] in ("-V", "--version"):
        sys.stdout.write(f"fu (fuckuestc-cli) {__version__}\n")
        sys.stdout.flush()
        return

    from .main import run as _main_run

    _main_run()
