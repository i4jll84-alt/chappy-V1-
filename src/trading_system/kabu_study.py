"""Operator-started kabuStation panel. One local token, bounded round-robin board reads only."""

import argparse
import gzip
import json
import socket
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from trading_system.brokers.locking import single_writer
from trading_system.brokers.mufg_esmart.capture import password_prompt
from trading_system.brokers.mufg_esmart.connection_check import BASE
from trading_system.brokers.mufg_esmart.market_data import Client
from trading_system.research.c500_mufg import capture_list
from trading_system.research_panel import JST, PROJECT, number, panel_symbols
from trading_system.rss_stop import can_start
from trading_system.storage.store import atomic_write, canonical


def tables(db):
    # Quality checks must not block the live writer while reading saved samples.
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS samples(
          id INTEGER PRIMARY KEY, symbol TEXT, operation TEXT, started_at TEXT, known_at TEXT,
          http_status INTEGER, quality TEXT, trade_time TEXT, price REAL, cumulative_volume REAL,
          trading_value REAL, vwap REAL, raw_board_gzip BLOB);
        CREATE INDEX IF NOT EXISTS samples_by_code ON samples(symbol,known_at);
        CREATE TABLE IF NOT EXISTS levels(
          sample INTEGER, side TEXT, depth INTEGER, price REAL, quantity REAL, reported_time TEXT,
          PRIMARY KEY(sample,side,depth));
    """)


def numeric(v):
    try:
        return number(v)
    except (ValueError, OverflowError):
        return None


def current_market_time(value, known):
    try:
        at = datetime.fromisoformat(value)
        return (
            at.utcoffset() is not None
            and at <= known
            and at.astimezone(JST).date() == known.astimezone(JST).date()
        )
    except (TypeError, ValueError, OverflowError):
        return False


def store_sample(db, record, raw, *, current_symbols=None):
    status = record["http_status"]
    symbol = record["code"]
    op = record["operation"]
    known = datetime.fromisoformat(record["read_completed_at"])
    board = {}
    quality = record["reason"] or record["outcome"]
    levels = []
    safe_raw = raw if op == "board" and status == 200 else None
    if raw:
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeError):
            value = None
        if not isinstance(value, dict):
            quality = "invalid_board"
        elif status != 200 and value.get("Code") == 4001018:
            quality = "registration_limit"
        elif status == 200 and record["outcome"] == "ok":
            if (
                value.get("Symbol") != symbol
                or type(value.get("Exchange")) is not int
                or value["Exchange"] != 1
            ):
                quality = "unexpected_symbol_or_exchange"
            else:
                board = value
                for side in ("Buy", "Sell"):
                    for depth in range(1, 11):
                        lvl = board.get(side + str(depth))
                        if not isinstance(lvl, dict):
                            continue
                        px = numeric(lvl.get("Price"))
                        qty = numeric(lvl.get("Qty"))
                        if px and qty is not None:
                            levels.append((side, depth, px, qty, lvl.get("Time")))
                best = {side: px for side, depth, px, qty, _ in levels if depth == 1 and qty > 0}
                quality = (
                    "observed_book"
                    if len(best) == 2 and best["Buy"] <= best["Sell"]
                    else "incomplete_or_crossed_book"
                )
    if known < datetime.fromisoformat(record["read_started_at"]):
        quality = "clock_regression"
        board = {}
        levels = []
    with db:
        frame = db.execute(
            "INSERT INTO samples(symbol,operation,started_at,known_at,http_status,quality,"
            "trade_time,price,cumulative_volume,trading_value,vwap,raw_board_gzip) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                symbol,
                op,
                record["read_started_at"],
                known.isoformat(),
                status,
                quality,
                board.get("CurrentPriceTime"),
                numeric(board.get("CurrentPrice")),
                numeric(board.get("TradingVolume")),
                numeric(board.get("TradingValue")),
                numeric(board.get("VWAP")),
                gzip.compress(safe_raw, mtime=0) if safe_raw else None,
            ),
        ).lastrowid
        db.executemany(
            "INSERT INTO levels VALUES(?,?,?,?,?,?)",
            [(frame, *level) for level in levels],
        )
    if board and current_symbols is not None:
        priced_times = [(numeric(board.get("CurrentPrice")), board.get("CurrentPriceTime"))]
        priced_times.extend((px, at) for _, _, px, qty, at in levels if qty > 0)
        if any(
            px is not None and px > 0 and current_market_time(at, known) for px, at in priced_times
        ):
            current_symbols.add(symbol)
    return quality


def api_listening():
    endpoint = urlsplit(BASE)
    try:
        with socket.create_connection((endpoint.hostname, endpoint.port), timeout=0.5):
            return True
    except OSError:
        return False


def run(
    project,
    requested,
    resume,
    *,
    one_pass=False,
    clock=lambda: datetime.now(UTC),
    sleep=time.sleep,
    prompt=password_prompt,
    client_factory=Client,
    listener_ready=api_listening,
):
    root = project / "data/mufg-panel"
    shared = project / "data/mufg-continuous"
    requested_day = datetime.fromtimestamp(requested / 1e9, JST)
    deadline = requested_day.replace(hour=16, minute=0, second=0, microsecond=0)
    prompt_timeout = time.monotonic() + 300

    symbols = []
    omitted = []
    panel_issue = None

    def stopped():
        if (root / "STOP").exists():
            return "manual_stop"
        from trading_system.capture_control import restart_requested

        if restart_requested(root, requested, clock()):
            return "health_restart"
        if not one_pass and clock() >= deadline:
            return "daytime_1600"
        return None

    def status(state, reason=None, **counts):
        atomic_write(
            root / "status.json",
            canonical(
                dict(
                    state=state,
                    reason=reason,
                    updated_at=clock().isoformat(),
                    c500_capacity_omissions=omitted,
                    research_panel_issue=panel_issue,
                    target_symbols=len(symbols),
                    **counts,
                )
            ).encode(),
            sharing_retries=50,
        )

    def wait_for_listener(reads):
        waiting = False
        while not (reason := stopped()):
            if one_pass and time.monotonic() >= prompt_timeout:
                return "station_wait_timeout"
            if listener_ready():
                return stopped()
            if not waiting:
                status("waiting_for_station", board_reads=reads)
                waiting = True
            for _ in range(10):
                if stopped() or (one_pass and time.monotonic() >= prompt_timeout):
                    break
                sleep(0.5)
        return reason

    with single_writer(root):
        now = clock().astimezone(JST)
        if now.date() != requested_day.date() or (
            not one_pass and (now.hour < 6 or now >= deadline - timedelta(minutes=1))
        ):
            status("not_started", "outside_start_hours")
            return "not_started"
        from trading_system.research.daytrade_universe import capture_session_issue, panel_location

        if issue := capture_session_issue(project, now):
            status("not_started", issue)
            return "not_started"
        if not can_start(root, resume):
            status("not_started", "stop_requested")
            return "not_started"
        try:
            with single_writer(shared):
                day = requested_day.date().isoformat()
                try:
                    panel = panel_location(project / "data/rss-panel", requested_day.date())
                    config = json.loads((panel / "panel.json").read_bytes())
                    allowed = panel_symbols(config)
                    if config["version"] == 2:
                        selection = json.loads((panel / "selection.json").read_bytes())
                        allowed = ["7203.T", *[r["code"][:4] + ".T" for r in selection["selected"]]]
                    base = [s[:-2] for s in allowed]
                except (OSError, ValueError, KeyError, TypeError):
                    if not capture_list(project, day, [])[0]:
                        raise
                    base = []
                    panel_issue = "research_panel_unavailable"
                symbols, omitted, frozen = capture_list(project, day, base)
                reason = wait_for_listener(0)
                if reason:
                    status(
                        "needs_review" if reason == "station_wait_timeout" else "stopped",
                        reason,
                    )
                    return
                status("prompt")

                def prompt_stop():
                    return stopped() or (one_pass and time.monotonic() >= prompt_timeout)

                password = prompt(
                    prompt_stop, "研究用・プランCの株価と板（取得専用）", one_pass=one_pass
                )
                if stopped() or not password:
                    status("stopped", stopped() or "prompt_cancelled")
                    return
                status("authenticating")
                client = client_factory(password, board_symbols=symbols, clock=clock)
                password = None
                try:
                    db = sqlite3.connect(root / "research.sqlite")
                    try:
                        tables(db)
                        index = 0
                        reads = 0
                        failures = 0
                        last_quality = None
                        retry = []
                        observed = set()
                        current_symbols = set()
                        last_board_at = None
                        while not (reason := stopped()):
                            if index == 0 and not frozen and not one_pass:
                                revised, omitted, frozen = capture_list(project, day, base)
                                if revised != symbols:
                                    client.set_board_symbols(revised)
                                    symbols = revised
                            code = (
                                retry[0] if one_pass and reads >= len(symbols) else symbols[index]
                            )
                            record, raw = client.read(code)
                            previous_count = len(current_symbols)
                            quality = store_sample(db, record, raw, current_symbols=current_symbols)
                            if quality in {
                                "observed_book",
                                "incomplete_or_crossed_book",
                            }:
                                last_board_at = record["read_completed_at"]
                            if record["operation"] == "board":
                                if quality == "observed_book":
                                    observed.add(code)
                                if one_pass:
                                    if reads >= len(symbols):
                                        retry.pop(0)
                                    elif record["retryable"]:
                                        retry.append(code)
                                index = (index + 1) % len(symbols)
                                reads += 1
                            if quality == "network_request_failed" and not one_pass:
                                # A closed station cannot accept authentication or board requests.
                                # Keep the failed sample, wait for its listener, then resume.
                                reason = wait_for_listener(reads)
                                if reason:
                                    break
                            if (
                                quality == "registration_limit"
                                and base
                                and code not in base
                                and not one_pass
                            ):
                                # A rejected extra symbol must not stop the shared panel.
                                omitted.append(code)
                                symbols.remove(code)
                                index = 0
                                status("recording", quality, board_reads=reads, last_symbol=code)
                                continue
                            failures = 0 if record["outcome"] == "ok" else failures + 1
                            if (
                                quality == "registration_limit"
                                or (
                                    record["operation"] == "token"
                                    and not record["retryable"]
                                    and record["outcome"] != "ok"
                                )
                                or failures >= len(symbols)
                            ):
                                reason = quality
                                break
                            if one_pass and reads >= len(symbols) and not retry:
                                reason = "one_pass_complete"
                                break
                            if (
                                reads % len(symbols) == 0
                                or last_quality != quality
                                or previous_count != len(current_symbols)
                            ):
                                status(
                                    "recording",
                                    quality,
                                    board_reads=reads,
                                    last_symbol=record["code"],
                                    current_day_board_symbols=len(current_symbols),
                                    last_board_at=last_board_at,
                                )
                                last_quality = quality
                            wait = (
                                30
                                if record["http_status"] == 429
                                else min(8, 2 ** min(failures, 3))
                            )
                            for _ in range(wait * 2):
                                if stopped():
                                    break
                                sleep(0.5)
                        status(
                            "stopped"
                            if reason
                            in (
                                "manual_stop",
                                "daytime_1600",
                                "one_pass_complete",
                                "health_restart",
                            )
                            else "needs_review",
                            reason,
                            board_reads=reads,
                            symbols_with_book=len(observed),
                            current_day_board_symbols=len(current_symbols),
                            last_board_at=last_board_at,
                        )
                    finally:
                        db.close()
                finally:
                    client.close()
        except Exception as exc:
            reasons = {
                "daily_panel_missing": "daily_panel_missing",
                "broker_state_already_open": "collector_already_active",
                "api_password_format_invalid": "api_password_format_invalid",
            }
            reason = reasons.get(str(exc), "check_local_capture")
            if isinstance(exc, sqlite3.OperationalError) and getattr(
                exc, "sqlite_errorcode", None
            ) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                reason = "capture_database_busy"
            status("failed", reason)
            raise


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--requested", type=int, required=True)
    p.add_argument("--resume", default="none")
    p.add_argument(
        "--snapshot-now",
        action="store_true",
        help="Manual one-pass read, including after close",
    )
    a = p.parse_args()
    if run(PROJECT, a.requested, a.resume, one_pass=a.snapshot_now) == "not_started":
        return
    from trading_system.research.shared_market import after_stop

    after_stop(PROJECT, datetime.fromtimestamp(a.requested / 1e9, JST).date(), "mufg_esmart")


if __name__ == "__main__":
    main()
