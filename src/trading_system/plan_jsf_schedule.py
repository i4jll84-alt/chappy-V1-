"""Scheduled B/C paper-only JSF retries, immutable decisions and four-week observation."""

import argparse
import ctypes
import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, process_time

import httpx
import pandas as pd

from trading_system.brokers.locking import single_writer
from trading_system.plan_forward import catalog, read, run_due, save
from trading_system.research import forward_jsf as policy
from trading_system.research import swing_credit, v21_jsf, v21_runtime
from trading_system.research.daytrade_universe import calendar_days, dated_inputs

PROJECT = Path(__file__).resolve().parents[2]


def active(project, signal):
    return [
        p["id"]
        for p in catalog(project)
        if p["stage"] == "active"
        and p["adapter"] in ("plan_b_v21", "plan_c500", "shared_c_forward")
        and p["start"] <= signal
    ]


def decision_path(project, key, target):
    return project / "data/plan-forward/accounts" / key / "sessions" / target / "decision.json"


def io_bytes():
    if not hasattr(ctypes, "windll"):
        return None
    counters = (ctypes.c_ulonglong * 6)()
    if ctypes.windll.kernel32.GetProcessIoCounters(ctypes.c_void_p(-1), ctypes.byref(counters)):
        return [counters[3], counters[4]]
    return None


def acquire(project, day, dates, asof, slot, cutoff, clock):
    folder = policy.journal(project, day) / slot.replace(":", "")
    path = folder / "attempt.json"
    with single_writer(folder):
        if path.exists() and read(path).get("completed_at"):
            return
        audit = (
            read(path)
            if path.exists()
            else dict(slot=slot, started_at=clock().isoformat(), before={}, fetch={})
        )
        save(path, audit)
        with TemporaryDirectory() as tmp:
            runner = v21_runtime.native_runner(project, Path(tmp), 3_000_000, None)
            for d in dates:
                try:
                    ref = policy.latest_source(project, day, d, asof)
                    cols, _, _ = dated_inputs(project / "data/jquants", [d], asof)
                    prices = pd.DataFrame(
                        [
                            dict(date=d, code5=c, close=float(rows[-1]["C"] or 0))
                            for c, rows in cols.items()
                        ]
                    )
                    raw = v21_jsf.read_archive_day(
                        (project / ref["manifest"]).parent.parent, d, asof
                    )
                    _, count = v21_jsf.joined_frame(runner, raw, d, prices)
                    audit["before"][d] = count
                    if count >= runner.cfg.min_valid_jsf_symbols:
                        continue
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    audit["before"][d] = str(exc)
                if clock() >= cutoff:
                    audit["fetch"][d] = "cutoff"
                    continue
                try:
                    audit["fetch"][d] = swing_credit.capture(project, d, archive=folder / "credit")
                except (
                    OSError,
                    ValueError,
                    KeyError,
                    IndexError,
                    TypeError,
                    StopIteration,
                    httpx.HTTPError,
                ) as exc:
                    audit["fetch"][d] = type(exc).__name__
        audit["completed_at"] = clock().isoformat()
        save(path, audit)


def board_stats(project, day, lo, hi):
    registry = project / "config/forward-plans.json"
    rakuten = registry.is_file() and any(
        (p.get("execution_model") == "rakuten_rss_board_v1" and p.get("rakuten_from", "") <= day)
        or (p.get("adapter") == "shared_c_forward" and p["start"] < day)
        for p in catalog(project)
        if p["stage"] == "active"
    )
    source = "rakuten_rss" if rakuten else "mufg_esmart"
    folder = "rss-panel" if rakuten else "mufg-panel"
    dbpath = project / "data" / folder / "research.sqlite"
    if not dbpath.is_file():
        return {"state": "missing", "source": source}
    with closing(
        sqlite3.connect(dbpath.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    ) as db:
        # UTC range and covering symbol index; never read compressed board bodies.
        begin, end = (
            datetime.fromisoformat(day + "T" + clock + ":00+09:00").astimezone(UTC).isoformat()
            for clock in (lo, hi)
        )
        if rakuten:
            from trading_system.research.c500_rakuten import capture_codes

            symbols = capture_codes(project, day)
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rakuten_board_samples'"
            ).fetchone():
                return dict(state="missing", source=source, requested_symbols=symbols)
            query = (
                "SELECT symbol,known_at,NULL,NULL FROM rakuten_board_samples WHERE symbol=? "
                "AND known_at>=? AND known_at<? ORDER BY known_at"
            )
        else:
            symbols = [row[0] for row in db.execute("SELECT DISTINCT symbol FROM samples")]
            query = (
                "SELECT symbol,known_at,started_at,http_status FROM samples "
                "WHERE symbol=? AND operation='board' AND known_at>=? AND known_at<? "
                "ORDER BY known_at"
            )
        rows = (
            row
            for symbol in symbols
            for row in db.execute(
                query,
                (symbol, begin, end),
            )
        )
        status = dict(
            samples=0,
            http_429=0,
            http_failures=0,
            gaps_over_60s=0,
            max_gap_seconds=None,
            max_response_seconds=None,
        )
        first_seen = None
        last = {}
        for symbol, known, started, http in rows:
            stamp = datetime.fromisoformat(known)
            status["samples"] += 1
            if not rakuten:
                duration = (stamp - datetime.fromisoformat(started)).total_seconds()
                status["http_429"] += http == 429
                status["http_failures"] += http != 200
                status["max_response_seconds"] = max(status["max_response_seconds"] or 0, duration)
            if symbol in last:
                delta = (stamp - last[symbol]).total_seconds()
                status["gaps_over_60s"] += delta > 60
                status["max_gap_seconds"] = max(status["max_gap_seconds"] or 0, delta)
            first_seen = min(first_seen or stamp, stamp)
            last[symbol] = stamp
    if rakuten:
        status.update(
            requested_symbols=symbols,
            missing_symbols=sorted(set(symbols) - last.keys()),
            http_429=None,
            http_failures=None,
        )
    return dict(
        source=source,
        state="observed" if last else "no_samples",
        symbols=len(last),
        first_at=first_seen.isoformat() if first_seen else None,
        last_at=max(last.values()).isoformat() if last else None,
        **status,
    )


def observe(project, now, config):
    first, last = (date.fromisoformat(config["observation_" + k]) for k in ("start", "end"))
    end = min(now.date(), last)
    report_file = project / "data/plan-forward/jsf/observation.json"
    if (
        now.date() > last
        and report_file.exists()
        and read(report_file).get("asof", "")[:10] >= str(last)
    ):
        return
    if end < first:
        return
    calendar, _ = calendar_days(
        project / "data/jquants", first, now, future_days=(last - first).days
    )
    weeks = defaultdict(dict)
    days = {}
    for i in range((end - first).days + 1):
        d = first + timedelta(days=i)
        day = d.isoformat()
        if calendar[day] not in ("1", "2"):
            continue
        slots = config["fetch_times"]
        path = policy.journal(project, day) / slots[0].replace(":", "") / "attempt.json"
        # A frozen, verified overnight decision also establishes readiness at the first check.
        before = read(path).get("before", {}) if path.is_file() else {}
        ready_first = (
            all(type(v) is int and v >= 500 for v in before.values()) if len(before) == 2 else None
        )
        any_verified = False
        late_received = False
        rows = {}
        # A plan starts with cash at its baseline close. Its first monitored open is later.
        for key in active(project, (d - timedelta(days=1)).isoformat()):
            p = decision_path(project, key, day)
            if not p.exists():
                rows[key] = dict(status="missing")
                continue
            doc = read(p)
            ev = doc.get("jsf_evidence", {})
            first_at = datetime.fromisoformat(day + "T" + slots[0] + ":00+09:00")
            verified = doc["credit_ready"] and ev.get("verified") is True
            if verified and datetime.fromisoformat(doc["recorded_at"]) <= first_at:
                ready_first = True
            any_verified |= verified
            if verified:
                for ref in doc.get("jsf_sources", []):
                    if datetime.fromisoformat(ref["available_at"]) <= first_at:
                        continue
                    try:
                        policy.latest_source(project, day, ref["date"], first_at)
                    except ValueError as exc:
                        if str(exc).startswith("no_timely_jsf_receipt:"):
                            late_received = True
            rows[key] = dict(
                status=doc["status"],
                received_at=ev.get("received_at"),
                retry_count=ev.get("retry_count"),
                credit_ready=doc["credit_ready"],
                recorded_at=doc["recorded_at"],
                timing=doc.get("preparation"),
                file_saved_at=datetime.fromtimestamp(p.stat().st_mtime, policy.JST).isoformat(),
                saved_seconds_to_open=(
                    datetime.fromisoformat(day + "T09:00:00+09:00").timestamp() - p.stat().st_mtime
                ),
                no_buy=not doc["picks"] or p.with_name("preopen_stop.json").is_file(),
                jsf_block=doc["status"] == "exits_only" and not doc["credit_ready"],
                joined_counts=ev.get("joined_counts", {}),
            )
        week = str(d - timedelta(days=d.weekday()))
        for key, row in rows.items():
            counts = weeks[week].setdefault(
                key, dict(sessions=0, decisions=0, missing=0, no_buy=0, jsf_block=0)
            )
            counts["sessions"] += 1
            if row["status"] == "missing":
                counts["missing"] += 1
                continue
            for k in ("no_buy", "jsf_block"):
                counts[k] += row[k]
            counts["decisions"] += 1
        folder = policy.journal(project, day)
        bp = folder / "board_stats.json"
        if not bp.is_file():
            try:
                save(bp, board_stats(project, day, slots[0], "09:05"))
            except sqlite3.Error:
                pass
        days[day] = dict(
            raw_receipt_recovered=late_received
            if any_verified or ready_first is not None
            else None,
            ready_at_first_check=ready_first,
            recovered=(ready_first is False and any_verified) if ready_first is not None else None,
            accounts=rows,
            board=read(bp) if bp.exists() else {"state": "unavailable"},
        )
    for plans in weeks.values():
        for counts in plans.values():
            for key in ("no_buy", "jsf_block"):
                counts[key + "_rate"] = (
                    counts[key] / counts["decisions"] if counts["decisions"] else None
                )
    save(
        report_file,
        dict(
            start=str(first),
            end=str(last),
            asof=now.isoformat(),
            days=days,
            weekly=weeks,
            late_receipt_days=sum(d["raw_receipt_recovered"] is True for d in days.values()),
            recovered_days=sum(d["recovered"] is True for d in days.values()),
            first_check_unknown_days=sum(d["ready_at_first_check"] is None for d in days.values()),
        ),
    )


def _scheduled(project, clock=lambda: datetime.now(policy.JST)):
    moment = clock()
    day = moment.date().isoformat()
    config = policy.settings(project)
    if moment.time() >= time(9, 5):
        observe(project, moment, config)
        return "observed"
    if moment.time() >= time(9):
        return "outside"
    calendar, _ = calendar_days(project / "data/jquants", moment.date(), moment)
    if calendar[day] not in ("1", "2"):
        return "holiday"
    dates = sorted(d for d, v in calendar.items() if d < day and v in ("1", "2"))[-2:]
    if len(dates) != 2:
        raise ValueError("incomplete_jsf_calendar")
    keys = [
        key for key in active(project, dates[-1]) if not decision_path(project, key, day).is_file()
    ]
    from trading_system import plan_e_accounts as plan_e

    selected_e = plan_e.adapters(project)
    e_pending = plan_e.pending(project, day)
    if not keys and not e_pending:
        return "frozen"
    cutoff = policy.cutoff_at(project, day)
    slots = [s for s in config["fetch_times"] if s <= moment.strftime("%H:%M")]
    if not slots:
        return "outside"
    slot = slots[-1] if moment < cutoff else config["receipt_cutoff"]
    started, cpu, io = monotonic(), process_time(), io_bytes()
    if moment < cutoff:
        scheduled_at = datetime.fromisoformat(day + "T" + slot + ":00+09:00")
        acquire(project, day, dates, scheduled_at, slot, cutoff, clock)
        if {"E_v3", "E_v3_cap980"}.intersection(selected_e):
            from trading_system.research.plan_e_v3.inputs import capture_if_due

            capture_if_due(project, day, clock)
    if (e_pending or "C_SHARED" in keys) and clock() < cutoff:
        from trading_system.research.shared_c_inputs import capture_public

        notice = policy.journal(project, day) / "shared-c-jpx.json"
        if not notice.exists() or read(notice).get("status") != "verified":
            try:
                manifest = capture_public(project)
                info = {"status": "verified", "manifest": str(manifest.relative_to(project))}
            except (httpx.HTTPError, OSError, ValueError) as exc:
                info = {"status": "unavailable", "error": type(exc).__name__}
            save(notice, dict(info, checked_at=clock().isoformat()))
    report = run_due(project, account_ids=keys) if keys else {"status": "ok", "plans": {}}
    finish = clock()
    end_io = io_bytes()
    stats = dict(
        started_at=moment.isoformat(),
        completed_at=finish.isoformat(),
        elapsed_seconds=monotonic() - started,
        cpu_seconds=process_time() - cpu,
        io_bytes=[b - a for a, b in zip(io, end_io, strict=True)] if io and end_io else None,
        accounts={
            k: {s: r.get(s) for s in ("status", "decision_status", "issue")}
            for k, r in report["plans"].items()
        },
    )
    save(
        policy.journal(project, day)
        / slot.replace(":", "")
        / ("run-" + moment.strftime("%H%M%S%f") + ".json"),
        stats,
    )
    if report["status"] == "busy" or (
        moment >= cutoff and any(not decision_path(project, k, day).exists() for k in keys)
    ):
        raise RuntimeError("paper_decision_pending")
    return report["status"]


def scheduled(project, clock=lambda: datetime.now(policy.JST)):
    from trading_system import plan_e_accounts as plan_e_forward

    try:
        return _scheduled(project, clock)
    finally:
        if clock().time() >= time(8, 15):
            plan_e_forward.scheduled(project, now=clock())
        elif time(8) <= clock().time() < time(8, 6):
            try:
                from trading_system.research import plan_f_refresh

                plan_f_refresh.scheduled(project, clock)
            except Exception as exc:
                # Preserve the JSF result even if the independent F check cannot be logged.
                print(json.dumps({"plan_f_check_error": type(exc).__name__}))
        from trading_system.research import plan_a_r4

        current = clock().time()
        if time(7, 40) <= current < time(8, 6):
            plan_a_r4.trigger(project, clock=clock, collect=True)
        elif current >= time(8, 15):
            plan_a_r4.trigger(project, clock=clock)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=PROJECT)
    args = parser.parse_args()
    print(json.dumps(scheduled(args.project.resolve())))
