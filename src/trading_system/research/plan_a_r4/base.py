"""Frozen identity, paths and shared primitives. This account cannot route orders."""

import hashlib
import json
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from trading_system.storage.store import atomic_write

JST = ZoneInfo("Asia/Tokyo")
KEY = "A_R4_M2"
NAME = "プランA（R4_M2・増配品質）"
VERSION = "a-r4-m2-cash-20270104-v2"
START = "2027-01-04"
INITIAL = 5_000_000
CONFIG = "config/plan-a-r4.json"
POLICY = "data/plan-forward/engines/A_R4_M2/policy.json"
CONFIG_HASH = "cb758223f6c74ed7a3b140e3e3a9f3dd2e6224d2a790003220a53c1e37d12c58"
SPEC = dict(
    id=KEY,
    adapter="plan_a_r4",
    name=NAME,
    display_name=NAME,
    stage="active",
    start=START,
    version=VERSION,
    capital=INITIAL,
    initial_capital=INITIAL,
    execution_model="mufg_tse_paper_r4_m2",
    paper_only=True,
    live_orders=False,
)


def now():
    return datetime.now(JST)


def stamp(day, hour, minute=0):
    return datetime.combine(datetime.fromisoformat(day).date(), time(hour, minute), JST)


def body(value):
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()


def seal(value):
    return hashlib.sha256(body(value)).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def save(path, value):
    data = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2).encode()
    atomic_write(path, data, sharing_retries=10)


def root(project):
    folder = Path(project).resolve() / "data/plan-forward/accounts" / KEY
    resolved = folder.resolve()
    if (
        str(resolved).startswith(("//", "\\\\"))
        or any(part.lower().startswith("onedrive") for part in resolved.parts)
        or resolved != folder
    ):
        raise ValueError("plan_a_local_storage_required")
    return folder


def present(project):
    return (Path(project) / CONFIG).is_file()


def settings(project):
    cfg = read(project / CONFIG)
    if (
        seal(cfg) != CONFIG_HASH
        or cfg.get("version") != VERSION
        or cfg.get("capital") != INITIAL
        or cfg.get("paper_only") is not True
        or cfg.get("live_orders") is not False
    ):
        raise ValueError("plan_a_configuration_changed")
    policy = read(project / POLICY)
    if seal(policy) != cfg["policy_sha256"]:
        raise ValueError("plan_a_frozen_policy_changed")
    return {**policy, **cfg}


def stops(project):
    return (
        folder / marker
        for folder in (
            root(project),
            project / "data/plan-forward",
            project / "data/swing-forward",
            project / "data/plan-forward/mufg-sor",
            project / "data/plan-forward/accounts/E/mufg",
            project / "data/intraday-health",
        )
        for marker in ("STOP", "STOP.resuming")
    )


def stopped(project):
    return any(marker.exists() for marker in stops(project))


def remember_stop(project, day, at):
    """Latch an observed interruption of A's entry window, even if resumed before close."""
    if day < START or not stamp(day, 8, 15) <= at < stamp(day, 9) or not present(project):
        return
    session = root(project) / "sessions" / day
    path = session / "entry_stop.json"
    if path.is_file() or not (session / "decision.json").is_file() or not stopped(project):
        return
    save(path, dict(day=day, observed_at=at.isoformat(), paper_only=True))


def entry_stop(project, day):
    """A stop after the open must not erase an execution already in the market."""
    path = root(project) / "sessions" / day / "entry_stop.json"
    if path.is_file():
        doc = read(path)
        at = datetime.fromisoformat(doc["observed_at"])
        if (
            doc["day"] != day
            or doc["paper_only"] is not True
            or not stamp(day, 8, 15) <= at < stamp(day, 9)
        ):
            raise ValueError("plan_a_audit_stop_time")
        return doc
    # Global STOP can terminate both captures. Preserve the dating of any marker
    # still present at settlement without backdating an observation.
    for marker in stops(project):
        try:
            changed = datetime.fromtimestamp(marker.stat().st_mtime, JST)
        except FileNotFoundError:
            continue
        if changed < stamp(day, 9):
            return dict(day=day, marker_at=changed.isoformat(), paper_only=True)
    return None
