"""Manually collect a dated cross-section after the close, using only J-Quants market data."""

import argparse
import hashlib
import json
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from time import sleep
from uuid import uuid4
from zoneinfo import ZoneInfo

from trading_system.brokers.locking import single_writer
from trading_system.data_sources.jquants import APIError, JQuantsClient
from trading_system.market_financial import ingest_market_financial
from trading_system.plan_forward_hook import run_scheduled
from trading_system.reference import ingest_reference
from trading_system.settings import Settings, api_key
from trading_system.storage.store import atomic_write, canonical
from trading_system.validation.prices import validate_price

JST = ZoneInfo("Asia/Tokyo")
DAILY_TRANSPORT_DELAYS = (1, 2, 4, 15, 30, 30)


def wait_for_daily_pages(path):
    """A verified page is usable one second after observation, even on fast disks."""
    pages = json.loads(path.read_bytes())["pages"]
    available = max(datetime.fromisoformat(p["available_at"]) for p in pages)
    delay = (available - datetime.now(UTC)).total_seconds()
    if delay > 1:
        raise ValueError("prices_not_yet_available")
    if delay > 0:
        sleep(delay)


def verify_pages(folder, manifest, day, expected_codes=None):
    """Re-read the complete immutable response chain before treating the date as covered."""
    if manifest["source"] != JQuantsClient.URL or manifest["params"] != {"date": day}:
        raise ValueError("wrong_daily_request")
    codes = set()
    count = 0
    issues = Counter()
    cursors = set()
    pages = manifest["pages"]
    if not pages:
        raise ValueError("no_daily_pages")
    for n, meta in enumerate(pages, 1):
        if meta["file"] != f"page-{n:03d}.json":
            raise ValueError("unexpected_daily_path")
        body = (folder / meta["file"]).read_bytes()
        if hashlib.sha256(body).hexdigest() != meta["sha256"]:
            raise ValueError("daily_hash_mismatch")
        obj = json.loads(body)
        rows = obj["data"]
        cursor = obj.get("pagination_key")
        if (
            len(rows) != meta["rows"]
            or bool(cursor) != (n < len(pages))
            or (cursor and cursor in cursors)
        ):
            raise ValueError("incomplete_daily_page_chain")
        if cursor:
            cursors.add(cursor)
        for row in rows:
            if row["Date"] != day or row["Code"] in codes:
                raise ValueError("invalid_daily_identity")
            codes.add(row["Code"])
            count += 1
            for issue in validate_price(row):
                issues[issue["severity"] + "/" + issue["rule"]] += 1
    if any(k.startswith("error/") for k in issues):
        raise ValueError("daily_price_quality")
    if count and expected_codes is not None and codes != expected_codes:
        raise ValueError("daily_master_code_mismatch")
    return count, dict(issues)


def snapshot(root, day, client, refresh=False, expected_codes=None):
    base = root / "daily-snapshots" / day
    if not refresh:
        for path in sorted(base.glob("*/manifest.json"), reverse=True):
            m = json.loads(path.read_bytes())
            if m.get("state") == "verified":
                count, issues = verify_pages(path.parent, m, day, expected_codes)
                if not count or count != m["rows"]:
                    raise ValueError("invalid_cached_count")
                return path, count
    folder = base / (datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8])
    folder.mkdir(parents=True, exist_ok=False)
    params = {"date": day}
    pages = []
    cursors = set()
    for n in range(1, 101):
        result = client.get_page(params)
        body = client.last_response_bytes
        now = datetime.now(UTC)
        name = f"page-{n:03d}.json"
        atomic_write(folder / name, body)
        cur = result.get("pagination_key")
        pages.append(
            dict(
                file=name,
                rows=len(result["data"]),
                sha256=hashlib.sha256(body).hexdigest(),
                observed_at=now.isoformat(),
                available_at=(now + timedelta(seconds=1)).isoformat(),
                has_next=bool(cur),
            )
        )
        if not cur:
            break
        if cur in cursors:
            raise ValueError("daily_pagination_cycle")
        cursors.add(cur)
        params = {"date": day, "pagination_key": cur}
    else:
        raise ValueError("daily_page_limit")
    m = dict(source=JQuantsClient.URL, params={"date": day}, pages=pages, source_published_at=None)
    count, issues = verify_pages(folder, m, day, expected_codes)
    m.update(state="verified" if count else "empty", rows=count, issues=issues)
    path = folder / "manifest.json"
    atomic_write(path, canonical(m).encode())
    return path, count


def collect(day, settings, refresh=False, *, run_paper=True):
    now = datetime.now(JST)
    if day > now.date() or (day == now.date() and now.time() < time(16, 30)):
        raise ValueError("daily_data_after_1630_only")
    root = settings.data_root.resolve()
    iso = day.isoformat()
    secret = api_key()
    if secret is None:
        raise ValueError("market_data_key_missing")
    args = {
        "calendar": {"from": iso, "to": iso},
        "master": {"date": iso},
        "topix": {"from": iso, "to": iso},
        "financials": {"date": iso},
    }
    report = {"date": iso, "jobs": {}, "real_execution_enabled": False}
    with single_writer(root / "daily-snapshots"):
        for kind, params in args.items():
            ingest = ingest_reference if kind in ("calendar", "master") else ingest_market_financial
            with JQuantsClient(
                secret.get_secret_value(),
                plan=settings.plan,
                endpoint=kind,
                transport_retry_delays=DAILY_TRANSPORT_DELAYS,
            ) as client:
                result = ingest(root, client, kind, params, settings.plan, refresh)
                if not refresh and result.get("state") == "empty" and kind != "financials":
                    result = ingest(root, client, kind, params, settings.plan, True)
            state = result["state"]
            report["jobs"][kind] = {k: result.get(k) for k in ("job_id", "state", "rows_received")}
            if state != "complete" and not (kind == "financials" and state == "empty"):
                raise ValueError(kind + "_not_complete")
            if kind in ("calendar", "master"):
                import duckdb

                with duckdb.connect(
                    str(root / "reference" / kind / "catalog.duckdb"), read_only=True
                ) as db:
                    pages = db.execute(
                        "SELECT raw_path,raw_sha256 FROM pages WHERE job_id=?", [result["job_id"]]
                    ).fetchall()
                records = []
                for rel, sha in pages:
                    path = (root / "reference" / kind / rel).resolve()
                    if not path.is_relative_to(root / "reference" / kind):
                        raise ValueError("unsafe_reference_path")
                    body = path.read_bytes()
                    if hashlib.sha256(body).hexdigest() != sha:
                        raise ValueError("reference_hash")
                    records.extend(json.loads(body)["data"])
                if not records or any(row["Date"] != iso for row in records):
                    raise ValueError("reference_date")
                if kind == "master":
                    codes = {row["Code"] for row in records}
                    if len(codes) != len(records):
                        raise ValueError("duplicate_master")
                elif len(records) != 1:
                    raise ValueError("calendar_count")
                elif records[0]["HolDiv"] not in ("1", "2"):
                    return {**report, "state": "closed_day"}
        with JQuantsClient(
            secret.get_secret_value(),
            plan=settings.plan,
            transport_retry_delays=DAILY_TRANSPORT_DELAYS,
        ) as client:
            path, count = snapshot(root, iso, client, refresh, expected_codes=codes)
        if not count:
            raise ValueError("daily_not_yet_available")
        report.update(
            state="complete",
            daily_rows=count,
            daily_manifest=str(path),
            completed_at=datetime.now(UTC).isoformat(),
        )
        receipt = root / "daily-snapshots" / iso / "last_collection.json"
        if receipt.exists():
            old = json.loads(receipt.read_bytes())
            if all(
                old.get(k) == report[k]
                for k in ("date", "state", "jobs", "daily_manifest", "daily_rows")
            ):
                report["completed_at"] = old["completed_at"]
        atomic_write(receipt, canonical(report).encode())
        if not run_paper:
            # Morning recovery advances both plans before building the optional intraday panel.
            wait_for_daily_pages(path)
            return report
        from trading_system.research.daytrade_universe import prepare

        panel_root = root.parent / "rss-panel"
        policy = panel_root.parent.parent / "config/daytrade-universe.json"
        if policy.is_file() and day >= date.fromisoformat(
            json.loads(policy.read_bytes())["first_decision"]
        ):
            try:
                wait_for_daily_pages(path)
                path = prepare(root, panel_root, day)
                report["next_panel"] = {"state": "ready", "target_session": path.name}
            except Exception as exc:
                report["next_panel"] = {"state": "failed", "error_type": type(exc).__name__}
                if isinstance(exc, ValueError) and str(exc) in {
                    "incomplete_exchange_calendar",
                    "insufficient_daily_candidates",
                    "panel_deadline_passed",
                    "daily_hash_mismatch",
                    "unverified_daily_prices",
                    "invalid_panel_configuration",
                    "master_price_coverage_mismatch",
                    "calendar_archive_busy",
                    "prices_not_yet_available",
                    "invalid_day_receipt",
                }:
                    report["next_panel"]["reason"] = str(exc)
            atomic_write(
                root / "daily-snapshots" / iso / "last_collection.json", canonical(report).encode()
            )
    from trading_system.plan_e_preview import collect as plan_e_preview
    from trading_system.research.a0_5 import after_daily

    if day == now.date():
        plan_e_preview(root.parent.parent)
    paper = after_daily(root.parent.parent, iso)
    if paper is not None:
        report["a0_5"] = paper
    return report


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--date", type=date.fromisoformat, default=datetime.now(JST).date())
    p.add_argument("--refresh", action="store_true")
    p.add_argument(
        "--latest-closed-session",
        action="store_true",
        help="Scheduled evening collection, including a missed run before the next open.",
    )
    args = p.parse_args()
    try:
        settings = Settings.load()
        if args.latest_closed_session:
            from trading_system.research.daytrade_universe import latest_closed_session

            data_root = settings.data_root.resolve()

            def scheduled_collection():
                day = latest_closed_session(data_root, datetime.now(JST))
                return collect(day, settings, args.refresh)

            result = run_scheduled(data_root.parent.parent, scheduled_collection)
        else:
            result = collect(args.date, settings, args.refresh)
        print(json.dumps(result, ensure_ascii=False))
    except APIError as exc:
        print(
            json.dumps(
                {
                    "state": "failed",
                    "error_type": "APIError",
                    "reason": exc.category,
                    "http_status": exc.status_code,
                }
            )
        )
        return 2
    except Exception as exc:
        print(json.dumps({"state": "failed", "error_type": type(exc).__name__}))
        return 2
    return 2 if result.get("next_panel", {}).get("state") == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
