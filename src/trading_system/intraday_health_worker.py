"""Independent, explicitly authorized health-recovery workers; credentials stay in memory."""

import argparse
import json
import sqlite3
import time
import traceback
from pathlib import Path

from trading_system import desktop_launcher as launcher
from trading_system import intraday_health as health


def dispatch_capture(broker, project):
    """Re-use the two installed, interactive read-only jobs. Reject a different action."""
    import os
    import subprocess

    task, module = {
        "panel": ("JPX-PairedIntraday-Capture", "trading_system.research.paired_start"),
        "kabu_recovery": ("JPX-PlanE-MUFG-Paper", "trading_system.research.plan_e_sor_capture"),
    }[broker]
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    cmd = (
        "$ErrorActionPreference='Stop';"
        f"$t=Get-ScheduledTask -TaskName '{task}' -TaskPath '\\';"
        "$a=$t.Actions; if ($a.Count -ne 1 -or $a[0].WorkingDirectory -ne $env:V1_HEALTH_ROOT "
        "-or $a[0].Execute -notin @((Join-Path $env:V1_HEALTH_ROOT '.venv\\Scripts\\python.exe'),"
        "(Join-Path $env:V1_HEALTH_ROOT '.venv\\Scripts\\pythonw.exe')) "
        f"-or $a[0].Arguments -ne '-B -X utf8 -m {module}') {{ throw 'unexpected task action' }};"
        "if ($t.State -eq 'Ready') { Start-ScheduledTask -InputObject $t }"
    )
    subprocess.run(
        [str(shell), "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", cmd],
        env={**os.environ, "V1_HEALTH_ROOT": str(project.resolve())},
        capture_output=True,
        timeout=20,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def run(project, broker, *, clock=health.now):
    kabu = broker == "kabu_recovery"
    if broker not in health.TASKS or (kabu and not health.monitor_kabu(project)):
        raise ValueError("unknown_health_worker")
    root = project / "data" / ("mufg-panel" if kabu else health.FOLDERS[broker])
    moment = clock()

    def disabled():
        return (project / "data/intraday-health/STOP").exists()

    def stopped():
        return any((root / name).exists() for name in ("STOP", "STOP.resuming"))

    if disabled():
        return "disabled"
    start = health.walltime(9, 5) if broker == "gui" else health.walltime(7, 30)
    if (
        moment.weekday() >= 5
        or not start <= moment.time() < health.walltime(15, 25)
        or health.walltime(11, 30) <= moment.time() < health.walltime(12, 35)
    ):
        return "outside_checks"
    if not health.calendar_state(project, moment):
        return "market_closed"
    if stopped():
        return "manual_stop"
    active = launcher.lock_active(root / "writer.lock")
    if broker == "gui":
        if not active:
            launcher.main()
        return "desktop_present"
    settings = health.read_json(project / "data/desktop-launcher/settings.json")
    settings = launcher.validate_settings(settings) if settings else launcher.default_settings()
    if kabu:
        from trading_system.research.plan_e_sor_capture import listening

        status = health.read_json(root / "status.json", {})
        if active and status.get("state") in {"prompt", "authenticating", "waiting_for_plan"}:
            return "operator_or_plan_pending"
        if not listening():
            launcher.ensure_broker_app(project, "mufg_esmart", Path(settings["mufg_app"]))
        if clock().time() < health.walltime(7, 35):
            return "station_prepared"
        if active or launcher.lock_active(
            project / "data/plan-forward/accounts/E/mufg/writer.lock"
        ):
            return "session_present"
        if str(status.get("updated_at", ""))[:10] == str(moment.date()) and (
            status.get("reason")
            in {"prompt_closed", "credential_not_entered", "invalid_password_format"}
            or str(status.get("reason")).startswith("token_")
        ):
            return "operator_required"
        if disabled() or stopped():
            return "manual_stop"
        dispatch_capture(broker, project)
        return "capture_requested"
    launcher.ensure_broker_app(project, "rakuten", Path(settings["rakuten_app"]))
    if disabled() or stopped():
        return "manual_stop"
    if active:
        pre = moment.hour < 9
        opening = "pre" if pre else 900 if moment.hour < 12 else 1230
        folder = root / "feed-recovery"
        prefix = f"{moment.date()}-{opening}"
        for suffix in ("-retry", ""):
            record = health.read_json(folder / (prefix + suffix + ".json"), {})
            if record and not record.get("market_update_observed_at"):
                if (moment - health.stamp(record["at"])).total_seconds() < 180:
                    return "waiting_for_market_update"
                break
        restart = folder / (prefix + "-restart.json")
        if restart.exists():
            return "restart_limit_reached"
        status = health.read_json(root / "status.json", {})
        current = health.snapshot(project, moment)["components"]["panel"]
        disconnected = "rss_disconnected" in current["issues"]
        if pre and clock().time() >= health.walltime(8, 45):
            return "opening_restart_deferred"
        if status.get("reason") in health.REOPEN or (pre and disconnected and not record):
            import os

            from trading_system.research.daytrade_universe import panel_location
            from trading_system.research_panel import close_paired_book, configuration

            folder_today = panel_location(root, moment.date())
            if folder_today == root:
                return "daily_panel_missing"
            _, book = configuration(folder_today)
            if disabled() or stopped():
                return "manual_stop"
            if pre:
                health.save(
                    folder / (prefix + ".json"),
                    {"at": moment.isoformat(), "state": "reopen_requested"},
                )
                if (
                    disconnected
                    and status.get("reason") not in health.REOPEN
                    and not close_paired_book(book)
                ):
                    return "reopen_not_completed"
            if disabled() or stopped():
                return "manual_stop"
            os.startfile(str(book))
            return "workbook_open_requested"
        if not any(
            x in current["issues"]
            for x in (
                "saved_observations_stale",
                "market_data_stale",
                "rss_disconnected",
                "rss_subscription_unconfirmed",
            )
        ):
            return "collector_already_active"
        if (
            not pre
            and "saved_observations_stale" not in current["issues"]
            and "feed_stalled" in status
            and status.get("state") == "read"
            and not (folder / (prefix + "-retry.json")).exists()
            and (status.get("feed_stalled") or not status.get("streaming_charts"))
        ):
            return "waiting_for_book_recovery"
        from trading_system.capture_control import request_restart

        if disabled() or stopped():
            return "manual_stop"
        health.save(restart, {"at": moment.isoformat(), "state": "restart_requested"})
        request_restart(root, moment)
        for _ in range(60):
            if not launcher.lock_active(root / "writer.lock"):
                break
            time.sleep(1)
        else:
            return "cooperative_restart_pending"
    if disabled() or stopped():
        return "manual_stop"
    if clock().time() >= health.walltime(15, 25):
        return "outside_checks"
    dispatch_capture(broker, project)
    return "capture_requested"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--broker", choices=list(health.TASKS), required=True)
    args = parser.parse_args(argv)
    project = health.PROJECT
    report = {"broker": args.broker, "started_at": health.now().isoformat()}
    try:
        report["state"] = run(project, args.broker)
    except Exception as exc:
        # Keep diagnostics without exception messages, tokens, passwords or locals.
        report.update(
            state="failed",
            error_type=type(exc).__name__,
            sqlite_errorname=getattr(exc, "sqlite_errorname", None)
            if isinstance(exc, sqlite3.Error)
            else None,
            frames=[
                {"file": Path(f.filename).name, "line": f.lineno, "function": f.name}
                for f in traceback.extract_tb(exc.__traceback__)
            ],
        )
    report["finished_at"] = health.now().isoformat()
    folder = project / "data/intraday-health/workers" / args.broker
    health.save(folder / (health.now().strftime("%Y%m%dT%H%M%S-%f") + ".json"), report)
    health.save(folder / "latest.json", report)
    print(json.dumps(report, ensure_ascii=False))
    return 2 if report["state"] == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
