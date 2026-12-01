"""Point-in-time JSF input selection and receipt evidence for the V21 family."""

import hashlib
import json
from datetime import datetime, time
from zoneinfo import ZoneInfo

JST = ZoneInfo("Asia/Tokyo")


def settings(project):
    config = json.loads((project / "config/forward-plans.json").read_bytes())["jsf_morning"]
    slots = [time.fromisoformat(s) for s in [*config["fetch_times"], config["receipt_cutoff"]]]
    if slots != sorted(set(slots)) or len(slots) != 4 or slots[-1] >= time(9):
        raise ValueError("invalid_jsf_schedule")
    return config


def cutoff_at(project, target):
    return datetime.fromisoformat(f"{target}T{settings(project)['receipt_cutoff']}:00+09:00")


def journal(project, target):
    return project / "data/plan-forward/jsf" / target


def attempts(project, target, asof):
    result = []
    for path in sorted(journal(project, target).glob("*/attempt.json")):
        attempt = json.loads(path.read_bytes())
        if datetime.fromisoformat(attempt["started_at"]) <= asof:
            result.append({k: attempt[k] for k in ("slot", "started_at")})
    return result


def latest_source(project, target, day, cutoff):
    paths = [
        project / "data/swing-forward/credit" / day / "manifest.json",
        *journal(project, target).glob(f"*/credit/{day}/manifest.json"),
    ]
    sources = []
    for path in paths:
        if not path.is_file():
            continue
        body = path.read_bytes()
        meta = json.loads(body)
        available, observed = (
            datetime.fromisoformat(meta[k]) for k in ("available_at", "observed_at")
        )
        if (
            meta["date"] != day
            or observed.utcoffset() is None
            or available.utcoffset() is None
            or observed > available
        ):
            raise ValueError("invalid_jsf_manifest")
        if available <= cutoff:
            sources.append(
                (
                    available,
                    path.as_posix(),
                    dict(
                        date=day,
                        observed_at=observed.isoformat(),
                        available_at=available.isoformat(),
                        manifest=path.relative_to(project).as_posix(),
                        sha256=hashlib.sha256(body).hexdigest(),
                    ),
                )
            )
    if not sources:
        raise ValueError(f"no_timely_jsf_receipt:{day}")
    return max(sources)[2]
