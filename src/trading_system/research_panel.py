"""Manual, read-only Rakuten minute-bar and bid/ask research recorder."""

import argparse
import gzip
import json
import math
import os
import re
import sqlite3
import subprocess
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from trading_system.brokers.locking import single_writer
from trading_system.rakuten_board_capture import BoardReader, capture_board, save_board_samples
from trading_system.research.bar_quality import (
    initialize_quality,
    record_empty_regression,
    unresolved_counts,
)
from trading_system.research_workbook import chart_batches, validate_workbook
from trading_system.rss_stop import can_start
from trading_system.storage.store import atomic_write, canonical

JST = ZoneInfo("Asia/Tokyo")
PROJECT = Path(__file__).resolve().parents[2]
BOOK_NAME = "研究用分足.xlsx"
SYMBOL = re.compile(r"[0-9][0-9A-Z]{3}\.T")


def panel_symbols(config):
    symbols = config["symbols"]
    if (
        config["version"] not in (1, 2)
        or not 31 <= len(symbols) <= (61 if config["version"] == 2 else 31)
        or len(set(symbols)) != len(symbols)
        or any(not SYMBOL.fullmatch(s) for s in symbols)
        or "7203.T" not in symbols
    ):
        raise ValueError("invalid_panel_configuration")
    return symbols


def configuration(root):
    try:
        config = json.loads((root / "panel.json").read_bytes())
        symbols = panel_symbols(config)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError("invalid_panel_configuration") from exc
    session = config.get("session")
    if session is not None and (
        date.fromisoformat(session).isoformat() != session or root.name != session
    ):
        raise ValueError("invalid_panel_configuration")
    book = root / (f"研究用分足-{session}.xlsx" if session else BOOK_NAME)
    validate_workbook(book, symbols, paired=config["version"] == 2)
    return symbols, book


FAILURE_MESSAGES = {
    "daily_panel_missing": "本日用の候補がありません。前営業日の日足保存を確認してください。",
    "invalid_panel_configuration": "31銘柄の設定ファイルを確認してください。",
    "research_workbook_unreadable": "研究用Excelを読み取れません。保存先を確認してください。",
    "invalid_research_workbook": "研究用Excelのファイル形式を確認してください。",
    "research_workbook_layout_changed": "研究用Excelの銘柄・シート・見出しが設定と一致しません。",
    "research_workbook_formulas_changed": "研究用Excelの取得用数式が設定と一致しません。",
    "research_storage_error": "研究データの保存先を確認してください。",
    "research_start_failed": "研究取得を開始・保存できません。Excelと保存先を確認してください。",
}


def failure_reason(exc):
    if isinstance(exc, ValueError) and str(exc) in FAILURE_MESSAGES:
        return str(exc)
    if isinstance(exc, sqlite3.Error):
        if getattr(exc, "sqlite_errorcode", None) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
            return "capture_database_busy"
        return "research_storage_error"
    return "research_start_failed"


def capture(book, symbols, rows, *, batch=None):
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        p = subprocess.run(
            [
                str(shell),
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(PROJECT / "scripts/read_research_panel.ps1"),
                "-WorkbookPath",
                str(book),
                "-Symbols",
                ",".join(symbols),
                "-Rows",
                str(rows),
                *(["-Batch", str(batch)] if batch is not None else []),
            ],
            capture_output=True,
            timeout=45,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return {"state": "unavailable", "reason": "reader_timeout", "stage": "process"}
    except OSError:
        return {"state": "unavailable", "reason": "reader_launch_failed", "stage": "process"}
    if p.returncode:
        return {"state": "unavailable", "reason": "reader_exit_failed", "stage": "process"}
    try:
        data = json.loads(p.stdout.decode("utf-8-sig"))
    except ValueError:
        data = None
    if isinstance(data, dict) and data.get("state") in {"read", "unavailable"}:
        return data
    return {"state": "unavailable", "reason": "reader_invalid_output", "stage": "process"}


def excel_date(value):
    if isinstance(value, str):
        return date.fromisoformat(value.strip().replace("/", "-"))
    if type(value) in (int, float) and 36526 <= value <= 73000 and int(value) == value:
        return date(1899, 12, 30) + timedelta(days=int(value))
    raise ValueError("invalid_date")


def excel_clock(value):
    if isinstance(value, str) and re.fullmatch(r"\d{1,2}:\d{2}(:\d{2})?", value.strip()):
        return datetime.strptime(
            value.strip(), "%H:%M:%S" if value.count(":") == 2 else "%H:%M"
        ).time()
    if type(value) in (int, float) and 0 <= value < 1:
        return (datetime(2000, 1, 1) + timedelta(seconds=round(value * 86400))).time()
    raise ValueError("invalid_clock")


def number(v):
    if type(v) not in (int, float) or not math.isfinite(v) or v < 0:
        raise ValueError("invalid_number")
    return v


def quote_state(q, end):
    try:
        day = excel_date(q[0])
        if day != end.astimezone(JST).date():
            return "other_quote_date"
        if not (0 < number(q[3]) <= number(q[4]) and number(q[5]) > 0 and number(q[6]) > 0):
            return "missing_or_crossed_book"
        for clock in q[7:9]:
            delay = (end - datetime.combine(day, excel_clock(clock), JST)).total_seconds()
            if not 0 <= delay <= 60:
                return "stale_or_future_book"
    except (ValueError, TypeError, OverflowError):
        return "invalid_book_fields"
    return "observed_book"


class FeedWatch:
    """Require five minutes without either priced chart updates or market quote times."""

    def __init__(self):
        self.session = None

    def observe(self, at, quote_at, chart_at):
        now = at.astimezone(JST)
        hhmm = now.hour * 100 + now.minute
        opening = 900 if 900 <= hhmm < 1130 else 1230 if 1230 <= hhmm < 1530 else None
        if opening is None or now.weekday() >= 5:
            self.session = None
            return False
        session = (now.date(), opening)
        if session != self.session:
            self.session = session
            self.started = now
            self.last_market = None
        for value in (quote_at, chart_at):
            if value is not None and value.date() == now.date() and value <= now:
                self.last_market = max(self.last_market or value, value)
        return now - max(self.started, self.last_market or self.started) >= timedelta(minutes=5)


def panel_quote_time(items, at):
    latest = None
    for item in items:
        q = item["quote"]
        try:
            day = excel_date(q[0])
        except (TypeError, ValueError, OverflowError):
            continue
        for index in (2, 7, 8):
            try:
                stamp = datetime.combine(day, excel_clock(q[index]), JST)
            except (TypeError, ValueError, OverflowError):
                continue
            if stamp.date() == at.astimezone(JST).date() and stamp <= at:
                latest = max(latest or stamp, stamp)
    return latest


def initialize(db):
    # Let saved-data readers coexist with the intraday acquisition writer.
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS rakuten_board_samples(
            id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, known_at TEXT NOT NULL,
            fields_json TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS rakuten_board_samples_symbol_known
            ON rakuten_board_samples(symbol,known_at);
        CREATE TABLE IF NOT EXISTS frames(
            id INTEGER PRIMARY KEY, started_at TEXT, known_at TEXT, state TEXT, raw_gzip BLOB);
        CREATE TABLE IF NOT EXISTS quotes(
            frame INTEGER, symbol TEXT, quality TEXT, fields_json TEXT, PRIMARY KEY(frame,symbol));
        CREATE TABLE IF NOT EXISTS market_indexes(
            frame INTEGER, code TEXT, fields_json TEXT, quality TEXT, PRIMARY KEY(frame,code));
        CREATE TABLE IF NOT EXISTS bars(
            frame INTEGER, symbol TEXT, bar_time TEXT, elapsed_minute INTEGER,
            o REAL, h REAL, l REAL, c REAL, volume REAL, PRIMARY KEY(symbol,bar_time,frame));
    """)

    initialize_quality(db)


def save(db, symbols, data, start, end, *, annotate_quality=True):
    items = data.get("items", [])
    if data.get("state") == "read" and (
        not isinstance(items, list)
        or any(not isinstance(x, dict) for x in items)
        or [x.get("symbol") for x in items] != symbols
        or any(
            not isinstance(x.get("quote"), list)
            or len(x["quote"]) != 10
            or not isinstance(x.get("bars"), list)
            or len(x["bars"]) > 420
            for x in items
        )
    ):
        state = "panel_mismatch"
    else:
        state = data.get("state", "unavailable")
    if end < start:
        state = "clock_regression"
    counts = {
        "books": 0,
        "bar_versions": 0,
        "valid_bars_seen": 0,
        "latest_priced_chart_at": None,
        "invalid_bars": 0,
        "empty_price_minutes": 0,
        "suspect_empty_minutes": 0,
        "chart_symbols": 0,
        "current_day_chart_symbols": 0,
        "latest_chart_at": None,
        "streaming_charts": 0,
        "connection_required_charts": 0,
    }
    day_symbols = []
    local_day = end.astimezone(JST).date().isoformat()
    with db:
        frame = db.execute(
            "INSERT INTO frames(started_at,known_at,state,raw_gzip) VALUES(?,?,?,?)",
            (
                start.isoformat(),
                end.isoformat(),
                state,
                gzip.compress(canonical(data).encode(), mtime=0),
            ),
        ).lastrowid
        counts.update(save_board_samples(db, data.get("rakuten_board"), start, end))
        if state == "read":
            for index in data.get("indexes", []):
                fields = index["fields"]
                if index["code"] not in ("N225", "TOPX") or len(fields) != 3:
                    continue
                try:
                    day = excel_date(fields[0])
                    ts = datetime.combine(day, excel_clock(fields[1]), JST)
                    valid = (
                        day == end.astimezone(JST).date() and ts <= end and number(fields[2]) > 0
                    )
                except (ValueError, TypeError, OverflowError):
                    valid = False
                db.execute(
                    "INSERT INTO market_indexes VALUES(?,?,?,?)",
                    (frame, index["code"], canonical(fields), "observed" if valid else "attention"),
                )
        for x in items if state == "read" else []:
            counts["streaming_charts"] += int(x.get("chart_status") == "streaming")
            counts["connection_required_charts"] += int(
                x.get("chart_status") == "connection_required"
            )
            q = x["quote"]
            symbol = x["symbol"]
            quality = quote_state(q, end)
            db.execute("INSERT INTO quotes VALUES(?,?,?,?)", (frame, symbol, quality, canonical(q)))
            counts["books"] += int(quality == "observed_book")
            parsed = {}
            conflicts = set()
            for row in x["bars"]:
                if isinstance(row, list) and all(v in (None, "", "--------") for v in row):
                    continue
                try:
                    if not isinstance(row, list) or len(row) != 7:
                        raise ValueError("width")
                    at = datetime.combine(excel_date(row[0]), excel_clock(row[1]), JST)
                    if at.second or at > end:
                        raise ValueError("invalid_bar")
                    volume = number(row[6])
                    if volume == 0 and all(v in ("", None) for v in row[2:6]):
                        opening = high = low = close = None
                    else:
                        opening, high, low, close = map(number, row[2:6])
                        if not 0 < low <= min(opening, close) <= max(opening, close) <= high:
                            raise ValueError("invalid_bar")
                    key = at.isoformat()
                    payload = (
                        int(at + timedelta(minutes=1) <= end),
                        opening,
                        high,
                        low,
                        close,
                        volume,
                    )
                    if key in parsed and parsed[key] != payload:
                        conflicts.add(key)
                    parsed[key] = payload
                except (ValueError, TypeError, OverflowError):
                    counts["invalid_bars"] += 1
            counts["invalid_bars"] += len(conflicts)
            counts["chart_symbols"] += int(len(parsed) > len(conflicts))
            latest = max((k for k in parsed if k not in conflicts), default=None)
            if latest is not None:
                counts["current_day_chart_symbols"] += int(latest[:10] == local_day)
                if latest[:10] == local_day:
                    day_symbols.append(symbol)
                if counts["latest_chart_at"] is None or latest > counts["latest_chart_at"]:
                    counts["latest_chart_at"] = latest
            for key, values in parsed.items():
                if key in conflicts:
                    continue
                counts["empty_price_minutes" if values[1] is None else "valid_bars_seen"] += 1
                if values[1] is not None and values[-1] > 0:
                    counts["latest_priced_chart_at"] = max(
                        counts["latest_priced_chart_at"] or key, key
                    )
                old = db.execute(
                    "SELECT frame,elapsed_minute,o,h,l,c,volume FROM bars "
                    "WHERE symbol=? AND bar_time=? ORDER BY frame DESC LIMIT 1",
                    (symbol, key),
                ).fetchone()
                if old is None or old[1:] != values:
                    db.execute(
                        "INSERT INTO bars VALUES(?,?,?,?,?,?,?,?,?)", (frame, symbol, key, *values)
                    )
                    counts["bar_versions"] += 1
                    version_frame = frame
                else:
                    version_frame = old[0]
                if annotate_quality and values[1] is None:
                    counts["suspect_empty_minutes"] += int(
                        record_empty_regression(db, symbol, key, version_frame, frame)
                    )
    if annotate_quality:
        unresolved, today = unresolved_counts(db, local_day)
        counts.update(unresolved_empty_minutes=unresolved, unresolved_today_empty_minutes=today)
    if "chart_batch" in data:
        counts["day_symbols"] = day_symbols
    return {"state": state, "reason": data.get("reason"), **counts}


def close_paired_book(book):
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    closed = subprocess.run(
        [
            str(shell),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(PROJECT / "scripts/close_paired_book.ps1"),
            "-WorkbookPath",
            str(book),
        ],
        timeout=15,
        creationflags=subprocess.CREATE_NO_WINDOW,
        capture_output=True,
    )
    return closed.returncode == 0


def recover_feed(root, watch, book, end, stopped, opener, pending):
    """At most two attempts per session, also across a cooperative restart."""
    day, opening = watch.session
    folder = root / "feed-recovery"
    receipt = folder / f"{day}-{opening}.json"
    if receipt.exists():
        try:
            previous = json.loads(receipt.read_bytes())
            if end - datetime.fromisoformat(previous["at"]) < timedelta(seconds=150):
                return pending
        except (OSError, ValueError, TypeError, KeyError):
            return pending
        receipt = folder / f"{day}-{opening}-retry.json"

    def disabled():
        return (
            stopped()
            or (root / "STOP.resuming").exists()
            or (root.parent / "intraday-health/STOP").exists()
        )

    if receipt.exists() or end.astimezone(JST).strftime("%H:%M") >= "15:25" or disabled():
        return pending
    record = dict(
        at=end.isoformat(),
        last_market_at=watch.last_market.isoformat() if watch.last_market else None,
        state="requested",
    )
    atomic_write(receipt, canonical(record).encode())
    try:
        if close_paired_book(book) and not disabled():
            opener(str(book))
            record["state"] = "reopened"
        else:
            record["state"] = "reopen_not_completed"
    except (OSError, subprocess.TimeoutExpired):
        record["state"] = "reopen_failed"
    atomic_write(receipt, canonical(record).encode())
    return end, receipt, record


def run(
    root,
    requested,
    resume,
    *,
    one_pass=False,
    clock=lambda: datetime.now(UTC),
    sleep=time.sleep,
    opener=None,
    reader=capture,
    board_reader=None,
):
    start_day = datetime.fromtimestamp(requested / 1e9, JST)
    cutoff = start_day.replace(hour=15, minute=59, second=0, microsecond=0)
    deadline = cutoff + timedelta(minutes=1)

    def stopped():
        if (root / "STOP").exists():
            return "manual_stop"
        from trading_system.capture_control import restart_requested

        if restart_requested(root, requested, clock()):
            return "health_restart"
        if not one_pass and clock() >= deadline:
            return "daytime_1600"
        return None

    def status(**data):
        atomic_write(
            root / "status.json",
            canonical(dict(updated_at=clock().isoformat(), **data)).encode(),
            sharing_retries=50,
        )

    with single_writer(root):
        local_now = clock().astimezone(JST)
        if local_now.date() != start_day.date() or (
            not one_pass and (local_now.hour < 6 or clock() >= cutoff)
        ):
            status(state="not_started", reason="outside_start_hours")
            return "not_started"
        from trading_system.research.daytrade_universe import capture_session_issue, panel_location

        if issue := capture_session_issue(root.parent.parent, local_now):
            status(state="not_started", reason=issue)
            return "not_started"
        if not can_start(root, resume):
            status(state="not_started", reason="stop_requested")
            return "not_started"
        try:
            folder = panel_location(root, start_day.date())
            symbols, book = configuration(folder)
            paired = (
                folder != root and json.loads((folder / "panel.json").read_bytes())["version"] == 2
            )
            batches = chart_batches(symbols) if paired else [symbols]
            if stopped() or (not one_pass and clock() >= cutoff):
                status(state="not_started", reason="stop_or_cutoff")
                return "not_started"
            status(state="starting", frames=0)
            (opener or os.startfile)(str(book))
            db = sqlite3.connect(root / "research.sqlite")
            board_feed = board_reader or BoardReader(root.parent.parent)
            try:
                initialize(db)
                count = 0
                next_full = 0
                fast_retry_used = False
                awaiting_stream = False
                batch_index = 0
                batch_attempts = 0
                received_today = set()
                visited = set()
                streamed = set()
                result = {}
                watch = FeedWatch()
                recovery = None
                prior_status = root / "last-interruption.json"
                try:
                    prior = json.loads(prior_status.read_bytes())
                    unresolved = (
                        prior.get("date") == str(start_day.date()) and prior.get("pending") is True
                    )
                    last_seen = prior.get("last_market_at") if unresolved else None
                except (OSError, ValueError, AttributeError):
                    unresolved, last_seen = False, None
                was_stalled = unresolved
                while not (reason := stopped()):
                    begin = clock()
                    board_data = capture_board(root.parent.parent, begin, board_feed)
                    rows = 420 if one_pass or count >= next_full else 12
                    if paired:
                        rows = 420 if batch_attempts == 0 or len(batches) > 1 else rows
                        data = {
                            **reader(book, symbols, rows, batch=batch_index),
                            "chart_batch": batch_index,
                            "requested_rows": rows,
                        }
                    else:
                        data = {**reader(book, symbols, rows), "requested_rows": rows}
                    data["rakuten_board"] = board_data
                    result = save(db, symbols, data, begin, clock())
                    success = result["state"] == "read"
                    if success and data.get("index_issue"):
                        result["index_issue"] = data["index_issue"].get("reason")
                    streaming = result["streaming_charts"] == len(symbols)
                    if paired:
                        active = set(batches[batch_index])
                        batch_attempts += 1
                        active_ready = set()
                        if success:
                            for item in data["items"]:
                                sym = item["symbol"]
                                if sym not in active:
                                    continue
                                streamed.discard(sym)
                                if item.get("chart_status") != "streaming":
                                    continue
                                streamed.add(sym)
                                if item["bars"] and (
                                    begin.astimezone(JST).hour < 9 or sym in result["day_symbols"]
                                ):
                                    active_ready.add(sym)
                            received_today.update(result["day_symbols"])
                        visited.update(active_ready)
                        if active_ready == active or batch_attempts >= 4:
                            batch_index = (batch_index + 1) % len(batches)
                            batch_attempts = 0
                        result.update(
                            target_symbols=len(symbols),
                            current_day_chart_symbols=len(received_today),
                            chart_symbols=len(visited),
                            streaming_charts=len(streamed),
                        )
                        if data.get("chart_issue"):
                            result["chart_issue"] = data["chart_issue"].get("reason")
                        streaming = len(streamed) == len(symbols)
                    if rows == 420:
                        # Keep one short poll between failed full reads so live quotes can progress.
                        next_full = count + (15 if success else 2)
                    elif awaiting_stream and streaming:
                        next_full = count + 1
                    if success:
                        awaiting_stream = not streaming
                    if paired and not one_pass and success:
                        end = clock()
                        chart = result["latest_priced_chart_at"]
                        stalled = watch.observe(
                            end,
                            panel_quote_time(data["items"], end),
                            datetime.fromisoformat(chart) if chart else None,
                        )
                        if watch.session:
                            if watch.last_market:
                                last_seen = watch.last_market.isoformat()
                            if recovery and watch.last_market and watch.last_market > recovery[0]:
                                _, receipt, record = recovery
                                record["market_update_observed_at"] = end.isoformat()
                                atomic_write(receipt, canonical(record).encode())
                                recovery = None
                            if stalled:
                                unresolved = True
                                recovery = recover_feed(
                                    root,
                                    watch,
                                    book,
                                    end,
                                    stopped,
                                    opener or os.startfile,
                                    recovery,
                                )
                                if recovery and recovery[0] == end:
                                    streamed.clear()
                                    batch_attempts = 0
                            elif (
                                watch.last_market
                                and watch.last_market >= watch.started
                                and end - watch.last_market < timedelta(seconds=90)
                            ):
                                unresolved = False
                    if paired and not one_pass:
                        if unresolved != was_stalled:
                            atomic_write(
                                prior_status,
                                canonical(
                                    dict(
                                        date=str(start_day.date()),
                                        pending=unresolved,
                                        last_market_at=last_seen,
                                        updated_at=clock().isoformat(),
                                    )
                                ).encode(),
                            )
                            was_stalled = unresolved
                        result["feed_stalled"] = unresolved
                        result["last_feed_market_at"] = last_seen
                    count += 1
                    status(**result, frames=count)
                    if one_pass:
                        if streaming and result["current_day_chart_symbols"] == len(symbols):
                            reason = "one_pass_complete"
                            break
                        if count >= 4 * len(batches) + (2 if paired else 0):
                            reason = (
                                "one_pass_recent_only"
                                if streaming and result["chart_symbols"] == len(symbols)
                                else "incomplete_panel"
                            )
                            break
                    if success:
                        fast_retry_used = False
                    wait_seconds = 3 if paired and len(batches) > 1 else 15
                    if (
                        not fast_retry_used
                        and result["reason"]
                        in {
                            "busy",
                            "excel_call_rejected",
                            "excel_retry_later",
                            "excel_unavailable",
                            "excel_property_unavailable",
                            "excel_range_shape",
                            "chart_range_changed",
                        }
                        and result["state"] == "unavailable"
                    ):
                        wait_seconds = 3
                        fast_retry_used = True
                    for _ in range(2 * wait_seconds):
                        if stopped():
                            break
                        sleep(0.5)
                status(
                    **{k: v for k, v in result.items() if k not in {"state", "reason"}},
                    state="needs_review" if reason == "incomplete_panel" else "stopped",
                    reason=reason,
                    last_read_reason=result.get("reason"),
                    frames=count,
                )
            finally:
                board_feed.close()
                db.close()
                if paired and opener is None:
                    # Generated research book only. Release today's chart subscriptions.
                    try:
                        closed = close_paired_book(book)
                    except (OSError, subprocess.TimeoutExpired):
                        closed = False
                    if not closed:
                        status(
                            state="needs_review", reason="close_daily_book_manually", frames=count
                        )
        except Exception as exc:
            status(state="failed", reason=failure_reason(exc))
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requested", type=int, required=True)
    parser.add_argument("--resume", default="none")
    parser.add_argument("--snapshot-now", action="store_true")
    args = parser.parse_args()
    outcome = run(
        PROJECT / "data/rss-panel", args.requested, args.resume, one_pass=args.snapshot_now
    )
    if outcome == "not_started":
        return
    from trading_system.research.shared_market import after_stop

    after_stop(PROJECT, datetime.fromtimestamp(args.requested / 1e9, JST).date(), "rakuten")


if __name__ == "__main__":
    main()
