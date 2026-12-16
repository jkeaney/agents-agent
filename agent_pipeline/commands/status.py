"""`ap status`: in-flight runs, quota window summary, and orphan check."""
from __future__ import annotations

import json
import time

from .common import _load


def register(sub) -> None:
    p = sub.add_parser("status", help="in-flight runs, quota windows, and orphan check")
    p.add_argument("--json", action="store_true", help="emit JSON output")
    p.add_argument("--quota", action="store_true", help="show detailed per-window quota summary")
    p.add_argument("--driver", action="store_true", help="add the driving session's usage, account windows and reserve")


def run(args) -> int:
    from .. import status
    repo, cfg = _load(args)
    now = time.time()
    st = status.status(repo, cfg, now, driver=args.driver)
    if args.json:
        print(json.dumps(st))
    elif args.quota:
        print(status.format_quota(st, now))
    else:
        print(status.format_compact(st))
    if args.driver and not args.json:
        print(status.format_driver(st["driver"], now))
    return 0
