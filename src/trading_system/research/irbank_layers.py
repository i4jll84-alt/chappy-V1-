"""Offline source coverage for supply layers; never acquires data or runs a strategy."""

import csv
import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

import duckdb

from trading_system.brokers.locking import single_writer

from . import irbank_supplement as supplement
from .irbank_jsf import Client, Halt, load_key, now, save

PHASE = "supply_inventory"
SPECS = {
    "shares": ("/fins/summary", "DiscDate", ("ShOutFY", "TrShFY")),
    "earnings_history": ("/fins/earnings-date", "PubDate", ("SchDate",)),
    "margin_regulations": ("/markets/margin-alert", "PubDate", ("TSEMrgnRegCls",)),
    "institutional_shorts": (
        "/markets/short-sale-report",
        "DiscDate",
        ("ShrtPosToSO", "ShrtPosShares"),
    ),
    "weekly_credit": ("/markets/margin-interest", "Date", ("ShrtVol", "LongVol")),
    "industry_short_flow": ("/markets/short-ratio", "Date", ("ShrtWithResVa", "ShrtNoResVa")),
    "daily_price_volume": ("/equities/bars/daily", "Date", ("H", "Vo", "Va")),
}
TEXT_FIELDS = {"SchDate", "TSEMrgnRegCls"}


def _read_db(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True))


def _inside(root, relative):
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError("source_path_outside_root")
    return path


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _unavailable(reason):
    return {"status": "unavailable", "reason": reason}


def _bulk(project, key):
    endpoint, date_column, required = SPECS[key]
    history = project / "data/jquants/history"
    with _read_db(history / "history.sqlite") as db:
        rows = db.execute(
            "SELECT parquet_path,parquet_sha256,available_at FROM bulk_files "
            "WHERE endpoint=? AND state='complete' ORDER BY parquet_path",
            (endpoint,),
        ).fetchall()
    if not rows:
        return _unavailable("no_complete_local_bulk_files")
    paths = [_inside(history, row[0]) for row in rows]
    if any(not path.is_file() for path in paths):
        return _unavailable("catalogued_parquet_missing")
    with duckdb.connect() as db:
        db.execute("SET threads=2")
        db.from_parquet([str(p) for p in paths], union_by_name=True).create_view("source")
        columns = [row[0] for row in db.execute("DESCRIBE source").fetchall()]
        missing = [name for name in (date_column, *required) if name not in columns]
        if missing:
            return {**_unavailable("required_columns_missing"), "missing_columns": missing}
        expressions = []
        for name in required:
            predicate = f"NULLIF(trim(cast(\"{name}\" AS VARCHAR)), '') IS NOT NULL"
            if name not in TEXT_FIELDS:
                predicate = f'try_cast("{name}" AS DOUBLE) IS NOT NULL'
            expressions.append(f"count(*) FILTER (WHERE {predicate})")
        code = 'count(DISTINCT "Code")' if "Code" in columns else "NULL"
        result = db.execute(
            f'SELECT count(*), min(try_cast("{date_column}" AS DATE)), '
            f'max(try_cast("{date_column}" AS DATE)), {code}, '
            + ",".join(expressions)
            + " FROM source"
        ).fetchone()
    counts = dict(zip(required, result[4:], strict=True))
    available = [row[2] for row in rows if row[2]]
    return {
        "status": "supported"
        if result[0] and all(n == result[0] for n in counts.values())
        else "partial",
        "endpoint": endpoint,
        "files": [{"path": str(path), "catalog_sha256": row[1]} for path, row in zip(paths, rows)],
        "columns": columns,
        "rows": result[0],
        "codes": result[3],
        "date_column": date_column,
        "first_date": str(result[1]) if result[1] else None,
        "last_date": str(result[2]) if result[2] else None,
        "nonempty_values": counts,
        "first_local_available_at": min(available) if available else None,
        "last_local_available_at": max(available) if available else None,
        "historical_point_in_time_verified": False,
        "integrity": "actual parquet schema/values queried; catalog hashes recorded, not rehashed",
        "query": (
            f"SELECT * FROM read_parquet($paths, union_by_name=true) "
            f'WHERE "{date_column}" BETWEEN $start AND $end'
        ),
        "limits": [
            "Coverage dates are observed endpoints, not proof of all dates or all issuers.",
            "Local receipt time does not prove historical availability.",
        ],
    }


def _earnings(project):
    root = project / "data/swing-forward/earnings"
    snapshots, issues = [], []
    for path in sorted(root.glob("*/*/manifest.json")):
        try:
            meta = json.loads(path.read_bytes())
            events = path.parent / "events.json"
            if _digest(events) != meta["events_sha256"]:
                raise ValueError("earnings_event_hash_mismatch")
            for item in meta["sources"]:
                if _digest(_inside(path.parent, item["file"])) != item["sha256"]:
                    raise ValueError("earnings_original_hash_mismatch")
            data = json.loads(events.read_bytes())
            dates = [row[0] for values in data.values() for row in values if row[0]]
            snapshots.append(
                {
                    "manifest": str(path),
                    "available_at": meta["available_at"],
                    "companies": len(data),
                    "first_scheduled_date": min(dates) if dates else None,
                    "last_scheduled_date": max(dates) if dates else None,
                }
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            issues.append({"path": str(path), "error": type(exc).__name__})
    return {
        "status": "partial" if issues else "supported" if snapshots else "unavailable",
        "snapshots": snapshots,
        "issues": issues,
        "query": ("swing_earnings.asof(project / 'data/swing-forward', aware_cutoff)"),
        "limits": [
            "Only captured snapshots before cutoff; unknown publication time stays unknown."
        ],
    }


def _restrictions(project):
    root = project / "data/free-market/public"
    with _read_db(root / "public.sqlite") as db:
        rows = db.execute(
            "SELECT url,raw_path,sha256,available_at FROM observations WHERE state='complete' "
            "AND url LIKE '%taisyaku.jp/data/seigenichiran.csv' ORDER BY available_at"
        ).fetchall()
    valid, issues = [], []
    for url, relative, digest, available in rows:
        try:
            path = _inside(root, relative)
            if _digest(path) != digest:
                raise ValueError("restriction_hash_mismatch")
            text = path.read_bytes().decode("cp932")
            if "銘柄コード" not in text:
                raise ValueError("restriction_header_missing")
            valid.append(
                {"url": url, "raw_path": str(path), "available_at": available, "sha256": digest}
            )
        except (OSError, ValueError, TypeError) as exc:
            issues.append(type(exc).__name__)
    return {
        "status": "partial" if valid else "unavailable",
        "snapshots": valid,
        "issues": issues,
        "query": "PublicInputs(project, aware_cutoff).restrictions(prior_day, entry_day)",
        "limits": [
            "Snapshots do not reconstruct unobserved historical restrictions.",
            "Also requires dated membership and JPX short-price restrictions; missing is unknown.",
        ],
    }


def _forward(project):
    files, issues = [], []
    root = project / "data/research/shared-market"
    for path in sorted(root.glob("????-??-??.sqlite")):
        try:
            with _read_db(path) as db:
                record = {"path": str(path), "tables": {}}
                for table in ("quotes", "book_levels", "minute_bars"):
                    columns = [row[1] for row in db.execute(f'PRAGMA table_info("{table}")')]
                    if not {"known_at", "symbol"}.issubset(columns):
                        continue
                    row = db.execute(
                        f"SELECT count(*),count(DISTINCT symbol),min(known_at),max(known_at) "
                        f'FROM "{table}"'
                    ).fetchone()
                    record["tables"][table] = dict(
                        zip(("rows", "symbols", "first_known_at", "last_known_at"), row)
                    )
                    record["tables"][table]["columns"] = columns
                    if table == "quotes" and {"vwap", "day_volume", "trading_value"}.issubset(
                        columns
                    ):
                        record["tables"][table]["usable_vwap_rows"] = db.execute(
                            "SELECT count(*) FROM quotes WHERE vwap>0 AND day_volume>0 "
                            "AND trading_value>0"
                        ).fetchone()[0]
                files.append(record)
        except (OSError, sqlite3.Error) as exc:
            issues.append({"path": str(path), "error": type(exc).__name__})
    return {
        "status": "partial" if files else "unavailable",
        "files": files,
        "issues": issues,
        "query": (
            "SELECT * FROM quotes WHERE symbol=? AND known_at<=? ORDER BY known_at DESC LIMIT 1"
        ),
        "limits": [
            "Forward observations only; no decade board reconstruction or fill guarantee.",
            "Quote price is not a verified VWAP; usable_vwap_rows must be checked.",
        ],
    }


def _fingerprint(project, key):
    if key in SPECS:
        paths = list((project / "data/jquants/history").glob("history.sqlite*"))
        # Include parquet metadata so a repaired/missing original invalidates cached profiles.
        paths += list((project / "data/jquants/history/normalized").glob("*.parquet"))
    elif key == "forward_market":
        paths = list((project / "data/research/shared-market").glob("*.sqlite*"))
    elif key == "earnings_snapshots":
        paths = list((project / "data/swing-forward/earnings").glob("*/*/*"))
    elif key == "historical_lending_rules":
        paths = list(
            (project / "data/research/jsf-restriction-notices-20161117-20231031").glob("*.csv")
        )
    else:
        paths = list((project / "data/free-market/public").glob("public.sqlite*"))
        paths += list((project / "data/free-market/public/raw").glob("*/*"))
    entries = []
    for path in sorted(paths):
        if path.is_file():
            stat = path.stat()
            entries.append((str(path), stat.st_size, stat.st_mtime_ns))
    return hashlib.sha256(json.dumps([3, entries]).encode()).hexdigest()


def _historical_restrictions(project):
    root = project / "data/research/jsf-restriction-notices-20161117-20231031"
    coverage = root / "coverage-by-year.csv"
    events = root / "jsf-notice-events_verified-tse_partial.csv"
    with coverage.open(encoding="utf-8-sig", newline="") as handle:
        years = list(csv.DictReader(handle))
    missing = sum(int(row["候補のうち原本未取得"]) for row in years)
    acquired = sum(int(row["取得済PDF"]) for row in years)
    with events.open(encoding="utf-8-sig", newline="") as handle:
        records = list(csv.DictReader(handle))
    dates = [row["日証金通知日"] for row in records if row.get("日証金通知日")]
    return {
        "status": "partial",
        "coverage_path": str(coverage),
        "coverage_sha256": _digest(coverage),
        "events_path": str(events),
        "events_sha256": _digest(events),
        "coverage_by_year": years,
        "missing_candidate_originals": missing,
        "reported_acquired_pdfs": acquired,
        "event_rows": len(records),
        "first_notice_date": min(dates) if dates else None,
        "last_notice_date": max(dates) if dates else None,
        "query": (
            "CSV events: filter 銘柄コード, 日証金通知日; require linked PDF and timing evidence"
        ),
        "limits": [
            "Partial reconstruction; missing notice is not proof of no restriction.",
            "Coverage report and event CSV verified; linked PDFs are not rehashed here.",
        ],
    }


def inventory(project, cache_root=None):
    project = Path(project)
    sources = {}
    adapters = {key: lambda key=key: _bulk(project, key) for key in SPECS}
    adapters.update(
        earnings_snapshots=lambda: _earnings(project),
        jsf_restriction_snapshots=lambda: _restrictions(project),
        forward_market=lambda: _forward(project),
        historical_lending_rules=lambda: _historical_restrictions(project),
    )
    jq_fingerprint = None
    for key, adapter in adapters.items():
        try:
            if key in SPECS:
                if jq_fingerprint is None:
                    jq_fingerprint = _fingerprint(project, key)
                fingerprint = jq_fingerprint
            else:
                fingerprint = _fingerprint(project, key)
            cache = Path(cache_root) / (key + ".json") if cache_root else None
            previous = json.loads(cache.read_bytes()) if cache and cache.exists() else None
            if previous and previous.get("fingerprint") == fingerprint:
                sources[key] = previous["source"]
                continue
            sources[key] = adapter()
            if cache:
                save(cache, {"fingerprint": fingerprint, "source": sources[key]})
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, duckdb.Error) as exc:
            sources[key] = {**_unavailable("source_unreadable"), "error": type(exc).__name__}
    layers = {
        "2_shares": {"issued_and_treasury": "shares", "free_float": None, "tradable_shares": None},
        "3_regulations_earnings": {
            "margin_rules": "margin_regulations",
            "lending_rules": "jsf_restriction_snapshots",
            "historical_lending_rules": "historical_lending_rules",
            "earnings_history": "earnings_history",
            "earnings_forward": "earnings_snapshots",
        },
        "4_short_credit": {
            "institutional_shorts": "institutional_shorts",
            "weekly_credit": "weekly_credit",
            "industry_short_flow": "industry_short_flow",
            "credit_evaluation_loss_ratio": None,
        },
        "5_price_volume_board": {
            "six_month_high_and_volume": "daily_price_volume",
            "daily_vwap": "daily_price_volume",
            "forward_board": "forward_market",
        },
    }
    return {
        "version": 1,
        "checked_at": now().isoformat(),
        "sources": sources,
        "layers": {
            layer: {
                item: {"source": key, "status": sources[key]["status"] if key else "unavailable"}
                for item, key in items.items()
            }
            for layer, items in layers.items()
        },
        "recipes": {
            "six_month_high": (
                "MAX(H) per Code over preceding 6 calendar months; "
                "exclude future data and require full lookback."
            ),
            "daily_vwap": (
                "Va / Vo where positive and units agree; daily average, not intraday/anchored VWAP."
            ),
            "float": (
                "Issued minus treasury is not free float or JPX tradable shares; "
                "obtain explicit dated official definitions."
            ),
            "irbank_financials": (
                "Can complement issued/treasury disclosures after response-field verification; "
                "never infer free float, tradable shares or credit evaluation-loss ratio."
            ),
        },
        "limitations": [
            (
                "Supported means required values exist inside reported bounds; "
                "not complete population or PIT approval."
            ),
            "No new materialized indicators, trading decisions or backtests are created.",
        ],
    }


def run(project, root, max_requests, phase=PHASE):
    if phase == "layer_share_gaps":
        return _run_share_gaps(Path(project), Path(root), max_requests)
    if phase != PHASE:
        raise ValueError("unknown_supply_inventory_phase")
    if max_requests < 0:
        raise ValueError("invalid_max_requests")
    root = Path(root)
    report = inventory(project, root / "supply/cache")
    target = root / "supply/inventory.json"
    save(target, report)
    counts = {
        status: sum(source["status"] == status for source in report["sources"].values())
        for status in ("supported", "partial", "unavailable")
    }
    return {
        "state": "complete",
        "phase": phase,
        "requests_this_run": 0,
        "data_requests_this_run": 0,
        "sources": counts,
        "inventory_path": str(target),
        "coverage_complete": False,
        "jobs": 1,
        "complete": 1,
        "empty": 0,
        "errors": 0,
        "remaining": 0,
    }


def share_gap_plan(project, root):
    """Find missing observed fiscal-year pairs; never invent unobserved filing years."""
    project, root = Path(project), Path(root)
    legacy = supplement.read_manifest(root)
    universe = json.loads((root / "universe.json").read_bytes())
    codes = sorted(set(universe["codes"] + universe["boundary_only_codes"]))
    excluded = {job["code"] for job in legacy["jobs"]["financials"]}
    history = project / "data/jquants/history"
    with _read_db(history / "history.sqlite") as db:
        rows = db.execute(
            "SELECT parquet_path,parquet_sha256 FROM bulk_files "
            "WHERE endpoint='/fins/summary' AND state='complete' ORDER BY parquet_path"
        ).fetchall()
    proofs, paths = [], []
    for relative, digest in rows:
        path = _inside(history, relative)
        if _digest(path) != digest:
            raise Halt("layer_financial_original_hash_mismatch")
        paths.append(str(path))
        proofs.append({"path": str(path), "sha256": digest})
    observed = {}
    schema_verified = False
    if paths:
        with duckdb.connect() as db:
            db.execute("SET threads=2")
            db.from_parquet(paths, union_by_name=True).create_view("financials")
            fields = {row[0] for row in db.execute("DESCRIBE financials").fetchall()}
            schema_verified = {"Code", "DiscDate", "CurFYEn", "ShOutFY", "TrShFY"} <= fields
            if schema_verified:
                data = db.execute(
                    "SELECT Code, year(try_cast(CurFYEn AS DATE)) fy, "
                    "bool_or(coalesce(try_cast(ShOutFY AS DOUBLE)>0 AND "
                    "try_cast(TrShFY AS DOUBLE)>=0 AND "
                    "try_cast(TrShFY AS DOUBLE)<=try_cast(ShOutFY AS DOUBLE) "
                    "AND isfinite(try_cast(ShOutFY AS DOUBLE)), false)) usable "
                    "FROM financials WHERE try_cast(DiscDate AS DATE) "
                    "BETWEEN DATE '2016-01-01' AND DATE '2026-12-31' GROUP BY Code,fy"
                ).fetchall()
                for code, year, usable in data:
                    code = str(code).strip()
                    if len(code) == 5 and code.endswith("0"):
                        code = code[:-1]
                    if year is None or 2016 <= year <= 2026:
                        observed.setdefault(code, []).append((year, usable))
    jobs = []
    for code in codes:
        if code in excluded:
            continue
        periods = observed.get(code, [])
        missing = sorted(year for year, usable in periods if year is not None and not usable)
        unknown = any(year is None for year, _ in periods)
        if not schema_verified or not periods or missing or unknown:
            jobs.append(
                {
                    "id": code,
                    "code": code,
                    "missing_observed_fiscal_years": missing,
                    "unknown_fiscal_period": unknown,
                    "reason": "observed_fiscal_share_gap"
                    if periods
                    else "no_verified_fiscal_records",
                }
            )
    return {
        "version": 1,
        "phase": "layer_share_gaps",
        "created_at": now().isoformat(),
        "supplement_manifest_sha256": _digest(root / "supplement/manifest.json"),
        "universe_sha256": _digest(root / "universe.json"),
        "financial_originals": proofs,
        "schema_verified": schema_verified,
        "scope": (
            "2016-2026 observed fiscal-year filings in fixed universe; includes delisted codes"
        ),
        "rule": (
            "Exclude legacy jobs. Fetch code if an observed fiscal-year lacks a valid "
            "issued/treasury pair, fiscal date is unknown, or no records are verified. "
            "No invented annual coverage."
        ),
        "legacy_financial_jobs": len(excluded),
        "universe_codes": len(codes),
        "jobs": jobs,
        "limitations": [
            "Annual IRBANK financial response may not expose or fill these fields.",
            "Archival completion is not share-field completeness or historical PIT.",
        ],
    }


def _layer_authorization(root):
    from .irbank_disclosures import _authorization

    auth = _authorization(root)
    stamp = datetime.fromisoformat(auth["authorized_at"])
    if (
        stamp.utcoffset() is None
        or auth.get("source_manifest_sha256") != _digest(root / "supplement/manifest.json")
        or auth.get("priority")
        != [
            "jsf",
            "disclosure_list_and_primary_documents",
            "five_supply_layers",
            "gemini_remaining",
        ]
    ):
        raise Halt("layer_share_scope_not_authorized")
    return auth


def _run_share_gaps(project, root, max_requests):
    report = {
        "phase": "layer_share_gaps",
        "state": "running",
        "reason": None,
        "jobs": 0,
        "complete": 0,
        "empty": 0,
        "errors": 0,
        "remaining": 0,
        "requests_this_run": 0,
        "started_at": now().isoformat(),
    }
    client = None
    with single_writer(root / "dispatch"):
        try:
            _layer_authorization(root)
            target = root / "supply/share-gaps.json"
            if target.exists() or target.with_suffix(".json.sha256").exists():
                manifest = supplement._pinned(target)
            else:
                manifest = share_gap_plan(project, root)
                supplement._freeze(target, manifest)
            if manifest["supplement_manifest_sha256"] != _digest(
                root / "supplement/manifest.json"
            ) or manifest["universe_sha256"] != _digest(root / "universe.json"):
                raise Halt("layer_share_gap_inputs_changed")
            jobs = manifest["jobs"]
            report.update(jobs=len(jobs), remaining=len(jobs))
            archive = supplement.Archive(root, manifest["supplement_manifest_sha256"])

            class DeferredClient:
                def get_resource(self, *args, **kwargs):
                    nonlocal client
                    if client is None:
                        client = Client(root, load_key(project), max_requests)
                    return client.get_resource(*args, **kwargs)

            worker = DeferredClient()
            for job in jobs:
                # Archive validates/reuses frozen cached bytes before requesting any new data.
                state = archive.work(worker, "financials", {"id": job["id"], "code": job["code"]})
                request = supplement.request_for("financials", job, archive)
                receipt, data = archive.read("financials", job["id"], request)
                if data.get("security_code", job["code"]) != job["code"]:
                    raise Halt("layer_financial_security_identity_mismatch")
                state["issuer_identity"] = (
                    "security_code_checked"
                    if "security_code" in data
                    else "request_bound; response_security_code_unavailable"
                )
                save(root / "supply/share-gap-state" / (job["id"] + ".json"), state)
                report["complete"] += 1
                report["empty"] += int(state["empty"])
                report["remaining"] -= 1
            report["state"] = "complete"
        except Halt as exc:
            report.update(state="stopped", reason=str(exc))
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, duckdb.Error) as exc:
            report.update(state="failed", reason="validation_or_storage_" + type(exc).__name__)
            report["errors"] += 1
        finally:
            report.update(
                requests_this_run=client.sent if client else 0,
                finished_at=now().isoformat(),
                coverage_complete=False,
            )
            save(root / "supply/share-gap-progress.json", report)
            if client:
                client.close()
    return report
