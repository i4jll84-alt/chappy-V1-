"""Local Plan A administration. No trade routing, date overrides or credentials."""

import argparse
import json
from pathlib import Path

from . import forward
from .base import now, settings
from .refresh import collect


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    for action in ("prepare", "status", "due", "check"):
        group.add_argument("--" + action, action="store_true")
    args = parser.parse_args(argv)
    project = Path(__file__).resolve().parents[4]
    settings(project)
    if args.prepare:
        from .base import START, stamp

        if now() >= stamp(START, 8, 15):
            parser.error("Preparation deadline passed")
        collect(project, START, now)
        result = forward.prepare(project)
    elif args.due:
        result = forward.scheduled(project)
    elif args.check:
        from .journal import writer

        with writer(project, settings(project)):
            result = forward.snapshot(project)
    else:
        result = forward.snapshot(project)
    print(
        json.dumps(
            {
                k: v
                for k, v in result.items()
                if k not in ("picks", "exits", "positions", "reviews")
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 2 if result["status"] in ("needs_review", "error", "waiting_for_inputs") else 0


if __name__ == "__main__":
    raise SystemExit(main())
