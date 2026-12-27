"""Additional quarter-end evidence. Never change an existing daily snapshot."""

import hashlib
import json
from datetime import datetime, time
from time import sleep
from zoneinfo import ZoneInfo

from trading_system.research.a0_5_inputs import market_pages
from trading_system.research.plan_f_sources import daily, timestamp
from trading_system.storage.store import atomic_write

JST = ZoneInfo("Asia/Tokyo")
ARCHIVE = "data/jquants/plan-e-quarter"


def checked_rows(project, day, signal, cutoff, early, refs):
    verified = daily(project, "summary", day, cutoff, required=False)
    if verified:
        full, ref = verified
    elif day == signal:
        root = project / ARCHIVE
        path = root / "receipts" / f"{day}.json"
        if not path.is_file():
            raise ValueError("v_evening_financial_pending:" + day)
        raw = path.read_bytes()
        rec = json.loads(raw)
        observed = timestamp(rec["completed_at"]).astimezone(JST)
        if rec["date"] != day or observed > cutoff or observed.date().isoformat() != day:
            raise ValueError("v_evening_financial_time:" + day)
        pages = []
        full = market_pages(root, rec, "financials", "DiscDate", cutoff, pages)
        if (
            not full
            or not pages
            or any(
                not datetime.fromisoformat(day + "T18:00:00+09:00")
                <= timestamp(p["observed_at"])
                <= observed
                for p in pages
            )
        ):
            raise ValueError("v_evening_financial_unconfirmed:" + day)
        refs.extend(pages)
        ref = dict(
            dataset="v_evening_financial",
            date=day,
            sha256=hashlib.sha256(raw).hexdigest(),
            completed_at=rec["completed_at"],
            rows=len(full),
        )
    else:
        return None
    ids = {(r["Code"], str(r["DiscNo"])) for r in full}
    prior = {(r["Code"], str(r["DiscNo"])) for r in early}
    if len(ids) != len(full) or len(prior) != len(early) or not prior.issubset(ids):
        raise ValueError("v_financial_id_mismatch:" + day)
    refs.append(dict(ref, early_rows=len(early), added=len(ids - prior)))
    return full


def capture(project):
    """Called by the real evening schedule only. Share one receipt across E books."""
    from trading_system.plan_e_accounts import present_specs
    from trading_system.research.daytrade_universe import calendar_days

    now = datetime.now(JST)
    data = project / "data"
    if (
        now.time() < time(18)
        or now.weekday() >= 5
        or any(
            path.exists()
            for path in (
                data / "plan-forward/STOP",
                data / "swing-forward/STOP",
                data / "jquants/history/STOP",
            )
        )
    ):
        return
    if not any(
        now.month in json.loads((project / "config" / filename).read_bytes())["v"]["months"]
        and not (data / "plan-forward/accounts" / ("E_v2" if key == "E" else key) / "STOP").exists()
        for key, _, filename, _ in present_specs(project)
    ):
        return
    day = now.date().isoformat()
    root = project / ARCHIVE
    path = root / "receipts" / f"{day}.json"
    if path.exists():
        return
    days, _ = calendar_days(data / "jquants", now.date(), now)
    if days[day] not in ("1", "2"):
        return
    following = min(d for d, flag in days.items() if d > day and flag in ("1", "2"))
    if following[:7] == day[:7]:
        return
    from trading_system.data_sources.jquants import JQuantsClient
    from trading_system.market_financial import ingest_market_financial
    from trading_system.settings import Settings, api_key

    secret = api_key()
    if not secret:
        raise ValueError("v_financial_key_unavailable")
    plan = Settings.load(project / "config/stage1.toml").plan

    def bounded_wait(delay):
        if delay > 8:
            raise TimeoutError("financial retry deferred")
        sleep(delay)

    with JQuantsClient(
        secret.get_secret_value(), plan=plan, endpoint="financials", sleep=bounded_wait
    ) as client:
        result = ingest_market_financial(root, client, "financials", {"date": day}, plan, True)
    if result["state"] != "complete" or not result["rows_received"]:
        raise ValueError("v_evening_financial_pending")
    sleep(1)
    finished = datetime.now(JST)
    if finished.date() != now.date():
        raise ValueError("v_evening_financial_late")
    info = {k: result[k] for k in ("job_id", "state", "rows_received")}
    doc = dict(date=day, completed_at=finished.isoformat(), jobs={"financials": info})
    atomic_write(path, json.dumps(doc).encode())
