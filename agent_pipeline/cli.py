"""`aa` command line: argument parsing and dispatch across verb modules."""
from __future__ import annotations

import argparse
import importlib
import pkgutil
import signal
import sys

from . import __version__, commands
from .commands.common import _run_guarded


def _find_verbs() -> dict:
    found = {}
    for info in pkgutil.iter_modules(commands.__path__):
        if info.name == "common":
            continue
        module = importlib.import_module(f"{commands.__name__}.{info.name}")
        if callable(getattr(module, "register", None)) and callable(getattr(module, "run", None)):
            found[getattr(module, "VERB", info.name.replace("_", "-"))] = module
    return dict(sorted(found.items()))


VERBS = _find_verbs()
_ALIASES = {"build": "run"}
_TERM_SIGNALS = ("SIGTERM", "SIGINT", "SIGHUP")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aa",
        description="Lightweight headless executor dispatcher and telemetry CLI.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--repo", default=".", help="repository root (default: current directory)")
    sub = parser.add_subparsers(dest="command", metavar="<command>")
    for module in VERBS.values():
        module.register(sub)
    for verb_parser in sub.choices.values():
        if not any("--repo" in a.option_strings for a in verb_parser._actions):
            verb_parser.add_argument(
                "--repo", metavar="DIR", default=argparse.SUPPRESS,
                help="repository root (default: current directory)",
            )
    return parser


def _on_term(signum, frame):
    for name in _TERM_SIGNALS:
        signal.signal(getattr(signal, name), signal.SIG_IGN)
    raise SystemExit(128 + signum)


def _install_term_handlers() -> None:
    for name in _TERM_SIGNALS:
        signal.signal(getattr(signal, name), _on_term)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    if args.command == "wait":
        _install_term_handlers()
    handler = VERBS[_ALIASES.get(args.command, args.command)].run
    return _run_guarded(handler, args)


if __name__ == "__main__":
    sys.exit(main())
