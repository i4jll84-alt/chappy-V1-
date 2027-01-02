"""Local, exchange-session health checks and bounded broker recovery; no Codex dependency."""

import argparse
import gzip
import json
import math
import os
import sqlite3
import subprocess
import time
from contextlib import closing
from datetime import datetime, timedelta
from datetime import time as walltime
from pathlib import Path
from zoneinfo import ZoneInfo

from trading_system.brokers.locking import single_writer
from trading_system.storage.store import atomic_write

JST = ZoneInfo("Asia/Tokyo")
PROJECT = Path(__file__).resolve().parents[2]
TASKS = {
    "gui": "JPX-IntradayHealth-Desktop",
    "panel": "JPX-IntradayHealth-Rakuten",
    "kabu_recovery": "JPX-IntradayHealth-Kabu",
}
FOLDERS = {"gui": "desktop-launcher", "panel": "rss-panel"}
REOPEN = {"workbook_not_found", "excel_not_registered"}


def now():
    return datetime.now(JST)


def read_json(path, default=None):
    return json.loads(path.read_bytes()) if path.exists() else default


def save(path, value):
    atomic_write(path, json.dumps(value, ensure_ascii=False, indent=2).encode(), sharing_retries=20)


def stamp(value):
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError("timezone_required")
    return result.astimezone(JST)


def trading_age(value, moment):
    """Measure quote age in today's trading sessions; lunch is not a data outage."""
    value, moment = stamp(value), moment.astimezone(JST)
    if value.date() != moment.date() or value > moment + timedelta(seconds=5):
        return math.inf
    age = 0.0
    for start, end in [(walltime(9), walltime(11, 30)), (walltime(12, 30), walltime(15, 30))]:
        lo, hi = (datetime.combine(moment.date(), x, JST) for x in (start, end))
        age += max(0, (min(moment, hi) - max(value, lo)).total_seconds())
    return age


SLOTS = (
    (
        "07:30",
        "07:35",
        "07:45",
        "08:00",
        "08:15",
        "08:20",
        "08:25",
        "08:30",
        "08:35",
        "08:40",
        "08:45",
        "08:50",
        "08:55",
    )
    + tuple(
        f"{minute // 60:02}:{minute % 60:02}"
        for start, end in ((545, 685), (755, 925))
        for minute in range(start, end + 1, 5)
    )
    + ("15:28",)
)


def schedule(moment, previous):
    moment = moment.astimezone(JST)
    if moment.weekday() >= 5:
        return {"state": "weekend"}
    day = moment.date().isoformat()
    local = moment.strftime("%H:%M")
    if local < SLOTS[0]:
        return {"state": "before_checks"}
    if local >= "15:30":
        return {"state": "session_ended"}
    if "11:30" <= local < "12:35":
        return {"state": "lunch", "next_check": f"{day}T12:35:00+09:00"}
    if "09:00" <= local < "09:05":
        return {"state": "opening"}
    slot = max(x for x in SLOTS if x <= local)
    previous = previous if previous and previous.get("date") == day else {}
    if previous.get("slot") in SLOTS and previous["slot"] >= slot:
        return {"state": "already_checked"}
    due = [
        x
        for x in ("09:30", "10:30")
        if x <= local and x not in previous.get("mandatory_checked", [])
    ]
    return dict(
        state="due", slot=slot, reason="mandatory" if due else "periodic", cover_mandatory=due
    )


def next_retry(moment):
    local = moment.astimezone(JST)
    for slot in SLOTS:
        if slot > local.strftime("%H:%M"):
            return f"{local.date()}T{slot}:00+09:00"
    return None


def calendar_state(project, moment):
    from trading_system.research.daytrade_universe import calendar_days

    days, _ = calendar_days(project / "data/jquants", moment.date(), moment)
    flag = days.get(moment.date().isoformat())
    if flag not in {"0", "1", "2", "3"}:
        raise ValueError("calendar_date_missing")
    return flag in {"1", "2"}


def database_tail(path, broker):
    """Only bounded primary-key tail reads; never aggregate the live tables."""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        limit = time.monotonic() + 2
        db.set_progress_handler(lambda: int(time.monotonic() > limit), 1000)
        if broker != "panel":
            raise ValueError("unknown_health_collector")
        rows = db.execute(
            "SELECT id,known_at,state,raw_gzip FROM frames ORDER BY id DESC LIMIT 32"
        ).fetchall()
    return rows


def data_health(project, broker, moment, *, target_symbols=31):
    path = project / "data" / FOLDERS[broker] / "research.sqlite"
    if not path.exists():
        return {"latest_id": None, "issues": ["no_saved_observations"]}
    rows = database_tail(path, broker)
    result = {"latest_id": rows[0][0] if rows else None, "issues": []}
    if not rows:
        return {**result, "issues": ["no_saved_observations"]}
    result["latest_saved_at"] = rows[0][1]
    saved_age = (moment - stamp(rows[0][1])).total_seconds()
    if not -5 <= saved_age <= 180:
        result["issues"].append("saved_observations_stale")
    if moment.time() < walltime(9):
        # A live subscription is evidence of transport, not of an opening print.
        recent = set()
        disconnected = set()
        for _, ts, state, raw in rows:
            if state != "read" or not raw or not -5 <= (moment - stamp(ts)).total_seconds() <= 120:
                continue
            for x in json.loads(gzip.decompress(raw)).get("items", []):
                code = x.get("symbol")
                if not code or code in recent or code in disconnected:
                    continue
                if x.get("chart_status") == "connection_required":
                    disconnected.add(code)
                elif x.get("chart_status") == "streaming":
                    recent.add(code)
        result.update(
            recent_symbols=len(recent),
            connection_required=len(disconnected),
            target_symbols=target_symbols,
        )
        if disconnected:
            result["issues"].append("rss_disconnected")
        elif not recent:
            result["issues"].append("rss_subscription_unconfirmed")
        return result
    stamps, symbols = [], set()
    for row in rows:
        if (moment - stamp(row[1])).total_seconds() > 300 or not row[3]:
            continue
        payload = json.loads(gzip.decompress(row[3]))
        if row[2] != "read":
            continue
        from trading_system.research_panel import excel_clock, excel_date

        for item in payload.get("items", []):
            for bar in item.get("bars", []):
                try:
                    if not all(type(v) in (int, float) and v > 0 for v in bar[2:6]):
                        continue
                    value = datetime.combine(excel_date(bar[0]), excel_clock(bar[1]), JST)
                    if value <= moment and value.date() == moment.date():
                        stamps.append(value.isoformat())
                        symbols.add(item["symbol"])
                except (ValueError, TypeError, IndexError, OverflowError):
                    continue
    result["recent_symbols"] = len(symbols)
    result["latest_market_at"] = max(stamps, key=stamp) if stamps else None
    if not stamps or min(trading_age(x, moment) for x in stamps) > 300:
        result["issues"].append("market_data_stale")
    return result


def board_health(project, status, moment):
    """Receipt health is separate from executable quotes and from research-chart health."""
    state = status.get("rakuten_board_state")
    targets = status.get("rakuten_board_targets", 0)
    samples = status.get("rakuten_board_samples", 0)
    result = {"targets": targets, "samples": samples, "state": state, "issues": []}
    if state in {"unavailable", "invalid_snapshot"}:
        result["issues"].append("rakuten_board_unavailable")
    if not targets:
        return result
    if state != "read" or samples != targets:
        result["issues"].append("rakuten_board_samples_incomplete")
    path = project / "data/rss-panel/research.sqlite"
    if not path.is_file():
        result["issues"].append("rakuten_board_no_saved_samples")
        return result
    try:
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
        ) as db:
            row = db.execute(
                "SELECT id,known_at FROM rakuten_board_samples ORDER BY id DESC LIMIT 1"
            ).fetchone()
        if row is None:
            result["issues"].append("rakuten_board_no_saved_samples")
        else:
            result.update(latest_id=row[0], latest_received_at=row[1])
            if not -5 <= (moment - stamp(row[1])).total_seconds() <= 180:
                result["issues"].append("rakuten_board_receipts_stale")
    except (sqlite3.Error, ValueError, TypeError):
        result["issues"].append("rakuten_board_inspection_unavailable")
    return result


def kabu_health(root, moment, active):
    """Inspect local evidence only. Never start a second authentication session."""
    item = dict(active=False, manual_stop=False, issues=[], data={})
    issues = item["issues"]
    try:
        item["manual_stop"] = any((root / name).exists() for name in ("STOP", "STOP.resuming"))
        if item["manual_stop"]:
            issues.append("manual_stop")
            return item
        item["active"] = active(root)
        if not item["active"]:
            issues.append("process_not_running")
        info = read_json(root / "status.json", {})
        if not info:
            issues.append("no_status")
            return item
        if stamp(info["updated_at"]).date() != moment.date():
            issues.append("status_not_today")
            return item
        item.update(
            state=info.get("state"),
            reason=info.get("reason"),
            reported_today_symbols=info.get("current_day_board_symbols"),
            target_symbols=info.get("target_symbols"),
        )
        if info.get("history_error"):
            issues.append("history_unavailable")
        if info.get("state") != "recording":
            issues.append("collector_not_recording")
        if info.get("capacity_omissions") or info.get("registration_rejections"):
            issues.append("registration_incomplete")
        path = root / "research.sqlite"
        if not path.is_file():
            issues.append("no_saved_observations")
            return item
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
        ) as db:
            # Older local schemas have no symbol field.
            column = (
                "symbol"
                if any(r[1] == "symbol" for r in db.execute("PRAGMA table_info(samples)"))
                else "NULL"
            )
            rows = db.execute(
                f"SELECT id,known_at,quality,trade_time,{column} FROM samples "
                "ORDER BY id DESC LIMIT 256"
            ).fetchall()
        good = [
            row
            for row in rows
            if row[2] in ("observed_book", "incomplete_or_crossed_book")
            and -5 <= (moment - stamp(row[1])).total_seconds() <= 180
        ]
        if not good:
            issues.append("saved_observations_stale")
            return item
        item["data"].update(
            latest_id=good[0][0],
            latest_saved_at=good[0][1],
            recent_symbols=len({r[4] for r in good if r[4]}),
        )
        if (
            walltime(8, 30) <= moment.time() < walltime(9)
            and column == "symbol"
            and item["data"]["recent_symbols"] < (item.get("target_symbols") or 0)
        ):
            issues.append("incomplete_reception")
        if moment.time() >= walltime(9, 5):
            current = [
                stamp(row[3]) for row in good if row[3] and trading_age(row[3], moment) <= 300
            ]
            if not current:
                issues.append("market_data_stale")
            else:
                item["data"]["latest_market_at"] = max(current).isoformat()
    except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error) as exc:
        issues.append("inspection_unavailable")
        item["error_type"] = type(exc).__name__
    return item


def monitor_kabu(project):
    return (project / "src/trading_system/research/kabu_panel.py").is_file()


def snapshot(project, moment=None, *, active=None):
    from trading_system import desktop_launcher as launcher

    moment = (moment or now()).astimezone(JST)
    active = active or (lambda folder: launcher.lock_active(folder / "writer.lock"))
    started = time.monotonic()
    result = {"checked_at": moment.isoformat(), "components": {}, "issues": []}
    if monitor_kabu(project):
        kabu = kabu_health(project / "data/mufg-panel", moment, active)
        kabu["recoverable_installation"] = True
        if (
            moment.time() < walltime(7, 35)
            and not kabu.get("active")
            and not kabu["manual_stop"]
            and "inspection_unavailable" not in kabu["issues"]
        ):
            kabu["issues"] = ["station_preparing"]
        if (
            moment.time() < walltime(8, 20)
            and kabu.get("active")
            and kabu.get("state") == "waiting_for_plan"
        ):
            kabu["issues"] = [
                s
                for s in kabu["issues"]
                if s
                not in (
                    "collector_not_recording",
                    "saved_observations_stale",
                    "no_saved_observations",
                )
            ]
        result["components"]["kabu_panel"] = kabu
        if kabu["issues"] != ["station_preparing"]:
            result["issues"].extend("kabu_panel:" + problem for problem in kabu["issues"])
    for broker, folder in FOLDERS.items():
        if moment.time() < walltime(9) and broker == "gui":
            continue
        root = project / "data" / folder
        item = {"active": False, "issues": [], "manual_stop": False}
        try:
            item["active"] = active(root)
            item["manual_stop"] = any((root / name).exists() for name in ("STOP", "STOP.resuming"))
            if item["manual_stop"]:
                item["issues"].append("manual_stop")
            if not item["active"]:
                item["issues"].append("process_not_running")
            if broker != "gui":
                status = read_json(root / "status.json", {})
                item["state"], item["reason"] = status.get("state"), status.get("reason")
                item["reported_today_symbols"] = status.get("current_day_chart_symbols")
                item["target_symbols"] = status.get("target_symbols", 31)
                if status.get("state") in {"failed", "needs_review", "not_started", "stopped"}:
                    item["issues"].append("collector_not_recording")
                observed_at = moment + timedelta(seconds=time.monotonic() - started)
                if status.get("feed_stalled") and moment.time() >= walltime(9):
                    item["issues"].append("feed_stalled")
                if status.get("research_panel_issue"):
                    item["issues"].append("research_panel_unavailable")
                item["data"] = data_health(
                    project, broker, observed_at, target_symbols=item["target_symbols"]
                )
                item["issues"].extend(item["data"]["issues"])
                if walltime(8, 30) <= moment.time() < walltime(9) and (
                    item["data"].get("recent_symbols") or 0
                ) < (item["target_symbols"] or 0):
                    item["issues"].append("incomplete_reception")
                item["board"] = board_health(project, status, observed_at)
                item["issues"].extend(item["board"]["issues"])
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
            item["issues"].append("inspection_unavailable")
            item["error_type"] = type(exc).__name__
        result["components"][broker] = item
        result["issues"].extend(f"{broker}:{issue}" for issue in item["issues"])
    if moment.time() < walltime(9) and (project / "config/forward-plans.json").is_file():
        from trading_system.morning_readiness import readiness

        try:
            result["readiness"] = readiness(project, moment, result["components"])
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            sqlite3.Error,
            OverflowError,
        ):
            result["readiness"] = dict(
                state="attention", due=["unverified"], labels={"overall": "要確認・記録不明"}
            )
        # Plan A is local-only. Keep its status in readiness for the desktop,
        # without feeding it into the shared alert and recovery service.
        due = [key for key in result["readiness"]["due"] if key != "a"]
        # Keep an explicit healthy entry so an earlier warning can be closed.
        result["components"]["paper"] = {"issues": due}
        result["issues"].extend("paper:" + key for key in due)
    result["healthy"] = not result["issues"]
    return result


def start_task(broker):
    """Independent scheduler workers survive the short health-check task ending."""
    if broker not in TASKS:
        raise ValueError("unknown_health_worker")
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    subprocess.run(
        [
            str(shell),
            "-NoProfile",
            "-NonInteractive",
            "-WindowStyle",
            "Hidden",
            "-Command",
            f"Start-ScheduledTask -TaskPath '\\' -TaskName '{TASKS[broker]}' -ErrorAction Stop",
        ],
        check=True,
        capture_output=True,
        timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def recovery_actions(before, starter, budget=None, moment=None):
    # Caps apply to actual dispatch attempts across monitor restarts.
    if budget is None:
        budget = {}
    phase = "am" if not moment or moment.hour < 12 else "pm"
    if moment and moment.hour < 9:
        phase = "pre"
    actions = []
    for broker, item in before["components"].items():
        kabu = broker == "kabu_panel" and item.get("recoverable_installation")
        if (
            (broker not in TASKS and not kabu)
            or item.get("manual_stop")
            or "inspection_unavailable" in item["issues"]
        ):
            continue
        recoverable = (
            not item["active"]
            or (broker == "panel" and item.get("reason") in REOPEN)
            or (
                broker != "gui"
                and any(
                    x in item["issues"]
                    for x in (
                        "saved_observations_stale",
                        "market_data_stale",
                        "rss_disconnected",
                        "rss_subscription_unconfirmed",
                    )
                )
            )
        )
        if kabu:
            # A live capture owns the token. Do not replace its authentication.
            if (
                item.get("state") in ("prompt", "authenticating", "waiting_for_plan")
                and item["active"]
            ):
                continue
            if item.get("reason") in (
                "credential_not_entered",
                "prompt_closed",
                "invalid_password_format",
            ) or str(item.get("reason")).startswith("token_"):
                continue
            recoverable = recoverable or item.get("state") == "waiting_for_station"
        if not recoverable:
            continue
        if (
            broker == "panel"
            and item.get("active")
            and moment
            and "08:45" <= moment.strftime("%H:%M") < "09:00"
        ):
            continue
        key = f"{phase}:{broker}"
        limit = 4 if phase == "pre" else 3
        if budget.get(key, 0) >= limit:
            continue
        budget[key] = budget.get(key, 0) + 1
        try:
            starter("kabu_recovery" if kabu else broker)
            actions.append({"component": broker, "state": "worker_requested"})
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            actions.append(
                {
                    "component": broker,
                    "state": "recovery_failed",
                    "error_type": type(exc).__name__,
                }
            )
    return actions


def run(
    project,
    *,
    clock=now,
    sleeper=time.sleep,
    probe=snapshot,
    starter=start_task,
    session_check=calendar_state,
    alerts=None,
):
    project = Path(project).resolve()
    root = project / "data/intraday-health"
    moment = clock().astimezone(JST)
    if (root / "STOP").exists():
        return {"state": "disabled"}
    with single_writer(root):
        try:
            previous = read_json(root / "state.json", {})
            if not isinstance(previous, dict) or not isinstance(
                previous.get("mandatory_checked", []), list
            ):
                raise ValueError("invalid_health_state")
        except (ValueError, TypeError):
            previous = {}
        decision = schedule(moment, previous)
        if decision["state"] != "due":
            return decision
        report = {"started_at": moment.isoformat(), "schedule": decision, "actions": []}
        day = moment.date().isoformat()
        prior = previous if previous.get("date") == day else {}
        budget = (
            dict(prior.get("dispatches", {})) if isinstance(prior.get("dispatches"), dict) else {}
        )
        try:
            if not session_check(project, moment):
                return {"state": "market_closed", "date": day}
            from trading_system.rss_stop import expire_session_stops

            expire_session_stops(project, moment.date())
            before = probe(project, moment)
            report["before"] = before
            if clock().time() < walltime(15, 25) and not (root / "STOP").exists():
                report["actions"] = recovery_actions(before, starter, budget, moment)
            sleeper((35 if moment.hour < 9 else 75) if report["actions"] else 20)
            after = probe(project, clock())
            # A recent status alone cannot prove that the collector is advancing.
            for broker in ("panel", "kabu_panel"):
                if broker not in before["components"] or broker not in after["components"]:
                    continue
                old = before["components"][broker].get("data", {}).get("latest_id")
                new = after["components"][broker].get("data", {}).get("latest_id")
                if old is not None and new is not None and new <= old:
                    after["issues"].append(f"{broker}:no_progress_during_verification")
                    if "readiness" in after:
                        after["readiness"]["state"] = "attention"
                        after["readiness"]["stalled"] = broker
            after["healthy"] = not after["issues"]
            if "readiness" in after:
                if after["issues"]:
                    after["readiness"]["state"] = "attention"
                    after["readiness"]["labels"]["overall"] = "要確認"
                save(root / "preopen" / (day + ".json"), after["readiness"])
            report["after"] = after
            healthy = after["healthy"]
            report["state"] = "healthy" if healthy else "needs_attention"
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
            healthy = False
            report.update(state="needs_attention", error_type=type(exc).__name__)
        done = sorted(set(prior.get("mandatory_checked", []) + decision["cover_mandatory"]))
        state = {
            "date": day,
            "mandatory_checked": done,
            "dispatches": budget,
            "needs_retry": not healthy,
            "next_retry": next_retry(clock()) if not healthy else None,
            "next_mandatory": next_retry(clock()),
            "slot": decision["slot"],
            "last_result": report["state"],
            "checked_at": clock().isoformat(),
        }
        report["finished_at"], report["next"] = clock().isoformat(), state
        filename = moment.strftime("%H%M%S-%f") + ".json"
        save(root / "runs" / day / filename, report)
        save(root / "status.json", report)
        save(root / "state.json", state)
        if alerts is not None and not (root / "STOP").exists():
            try:
                report["notification"] = alerts(root, report, prior)
            except Exception:
                report["notification"] = {"state": "notification_failed"}
            save(root / "runs" / day / filename, report)
            save(root / "status.json", report)
        return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=PROJECT)
    parser.add_argument(
        "--inspect", action="store_true", help="Read health only; no recovery or schedule changes"
    )
    args = parser.parse_args(argv)
    if not args.inspect and walltime(8, 55) <= now().time() < walltime(9):
        from trading_system.research import plan_a_r4

        plan_a_r4.trigger(args.project)
    try:
        from trading_system.health_alerts import process

        result = snapshot(args.project) if args.inspect else run(args.project, alerts=process)
    except ValueError as exc:
        if str(exc) != "broker_state_already_open":
            raise
        result = {"state": "already_running"}
    print(json.dumps(result, ensure_ascii=False))
    return 2 if result.get("state") == "needs_attention" else 0


if __name__ == "__main__":
    raise SystemExit(main())
