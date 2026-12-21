"""Publish the next session's D price signals from the saved closing data."""

import json
from datetime import date, datetime, time
from hashlib import sha256
from pathlib import Path
from zoneinfo import ZoneInfo

from trading_system.brokers.locking import single_writer
from trading_system.storage.store import atomic_write

JST = ZoneInfo("Asia/Tokyo")
AFTER_CLOSE = time(16, 30)


def preview_path(project):
    return Path(project) / "data/plan-forward/evening-preview/latest.json"


def current_preview(project, now):
    """Keep Friday's preview over a holiday and expire it at the target close."""
    try:
        record = json.loads(preview_path(project).read_bytes())
        signal = date.fromisoformat(record["signal"])
        target = date.fromisoformat(record["target"])
        observed = datetime.fromisoformat(record["checked_at"])
        local = now.astimezone(JST)
        day = local.date()
        if (
            signal < target
            and signal <= day <= target
            and observed <= local
            and (day != target or local.time() < AFTER_CLOSE)
            and (
                record["state"] == "waiting"
                or (record["state"] == "ready" and isinstance(record["candidates"], list))
            )
        ):
            return record
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def collect(project, *, now=None):
    """Use the production D screen and existing archives without updating paper accounts."""
    project = Path(project).resolve()
    now = (now or datetime.now(JST)).astimezone(JST)
    if now.time() < AFTER_CLOSE or not (project / "config/plan-e-v2.json").is_file():
        return None

    from trading_system.research import plan_e_inputs as rules
    from trading_system.research import shared_c_inputs as source
    from trading_system.research.plan_e_v2 import forward, store

    path = preview_path(project)
    day = now.date().isoformat()
    try:
        cfg = store.config(project)
        sessions = forward.calendar(project, day, now)
        signal = max((d for d in sessions if d <= day), default=None)
        target = min((d for d in sessions if d > day), default=None)
        if signal is None or target is None or signal < cfg["seed_date"]:
            return None
        receipt = project / "data/jquants/daily-snapshots" / signal / "last_collection.json"
        with single_writer(path.parent):
            existing = current_preview(project, now)
            record = dict(signal=signal, target=target, checked_at=now.isoformat(), state="waiting")
            try:
                digest = sha256(receipt.read_bytes()).hexdigest()
                if (
                    existing
                    and existing["signal"] == signal
                    and existing["target"] == target
                    and existing["state"] == "ready"
                    and existing.get("daily_receipt_sha256") == digest
                    and existing.get("config_hash") == store.CONFIG_HASH
                ):
                    return existing
                market, dates, bars, master = source._market(project, signal, now)
                raw = rules._d_raw(source._features(bars, dates, master), cfg)
                names = {row["Code"]: row.get("CoName") for row in market.daily(signal)["master"]}
                if sha256(receipt.read_bytes()).hexdigest() != digest:
                    raise ValueError("daily_receipt_changed")
                record.update(
                    state="ready",
                    daily_receipt_sha256=digest,
                    config_hash=store.CONFIG_HASH,
                    candidates=[dict(code=code, name=names.get(code)) for code in sorted(raw.Code)],
                )
            except rules.ERRORS + (RuntimeError,) as exc:
                record["issue"] = type(exc).__name__
            atomic_write(path, store.encoded(record).encode("utf-8"), sharing_retries=3)
            return record
    except rules.ERRORS + (RuntimeError,):
        # The preview is optional and must not hold up the existing scheduled work.
        return None
