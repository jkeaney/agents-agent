"""`ap init`: create a minimal `.agent-pipeline.toml`."""
from __future__ import annotations

import json
from pathlib import Path

from .common import _fail


def register(sub) -> None:
    p = sub.add_parser("init", help="write a minimal .agent-pipeline.toml for this repository")
    p.add_argument("--trunk", metavar="BR", help="trunk branch (default: current git branch)")
    p.add_argument("--gate", metavar="CMD", help="gate/test command (default: auto-detected)")
    p.add_argument("--force", action="store_true", help="overwrite an existing .agent-pipeline.toml")
    p.add_argument("--agents", action="store_true", help="add the orchestrate loop to AGENTS.md")
    p.add_argument("--json", action="store_true", help="emit JSON output")


def run(args) -> int:
    from .. import init
    if args.gate is not None and not args.gate.strip():
        return _fail("--gate needs a non-empty command", 2)
    try:
        if args.agents:
            init._guard_inside(Path(args.repo), Path(args.repo) / "AGENTS.md")
        res = init.run(Path(args.repo), trunk=args.trunk, gate=args.gate, force=args.force)
    except init.InitRefused as exc:
        return _fail(str(exc), 2)
    if args.agents:
        try:
            path, action = init.write_agents(Path(args.repo))
        except init.InitRefused as exc:
            return _fail(str(exc), 2)
        if action == "unavailable":
            res.lines.append("orchestrate skill unavailable in this installation; install the plugin to use --agents")
            res.data["agents_message"] = res.lines[-1]
        else:
            res.lines.append(f"AGENTS.md: {action}")
            res.data.update(agents_path=path, agents_action=action)
    if args.json:
        print(json.dumps(res.data))
    else:
        for line in res.lines:
            print(line)
    return res.code
