"""Historical kabuStation board storage helpers; live collection was retired."""

import gzip
import json
from datetime import datetime

from trading_system.research_panel import JST, number


def tables(db):
    # Archive replays use the same SQLite schema as the original capture.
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
