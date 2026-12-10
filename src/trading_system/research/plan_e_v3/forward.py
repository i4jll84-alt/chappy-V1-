"""Run the independent simulated credit account, or record an operator-authorized resume."""

import argparse
from datetime import datetime
from functools import partial
from pathlib import Path

from ..plan_e_v2 import forward as base
from . import execution, inputs
from . import store as journal

event = base.event
watch_codes = partial(base.watch_codes, journal=journal)
run = partial(base.run, journal=journal, input_reader=inputs, executor=execution)


def present(project):
    return (project / "config/plan-e-v3.json").is_file()


def scheduled(project, *, now=None):
    project = Path(project)
    if not present(project):
        return None
    try:
        result = run(project, now=now)
    except Exception as exc:
        if str(exc) == "broker_state_already_open":
            return {"status": "busy"}
        result = {"status": "error", "error_type": type(exc).__name__, "reason": str(exc)}
    base.dump(
        journal.roots(project)[0] / "batch-status.json",
        dict(result, checked_at=datetime.now(base.JST).isoformat()),
    )
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=Path(__file__).resolve().parents[4])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--due", action="store_true")
    mode.add_argument("--resume", metavar="REASON")
    args = parser.parse_args()
    if args.resume is not None:
        print(journal.encoded(run(args.project, resume_reason=args.resume)))
    print(journal.encoded(scheduled(args.project)))
