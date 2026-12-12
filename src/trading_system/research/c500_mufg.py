"""C500 paper executions from timestamped kabuStation board responses stored on this PC."""

import gzip
import hashlib
import json
import math
import re
import sqlite3
from contextlib import closing
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from .v21_stops import stop_levels

JST = ZoneInfo("Asia/Tokyo")
ACCOUNT_ID = "C500M"
MODEL = "mufg_esmart_board_v1"
MAX_AGE = timedelta(seconds=60)


def watch_codes(decision):
    codes = dict.fromkeys(
        [p["code5"] for p in decision["native"]["positions"]]
        + [p["code"] for p in decision.get("picks", [])]
        + [p["code"] for p in decision.get("ranked", [])]
    )
    if any(not re.fullmatch(r"[0-9][0-9A-Z]{3}0", c) for c in codes):
        raise ValueError("c500_invalid_board_symbol")
    return [c[:4] for c in codes]


def timestamp(value):
    try:
        result = datetime.fromisoformat(value)
        return result.astimezone(JST) if result.utcoffset() is not None else None
    except (ValueError, TypeError, OverflowError):
        return None


def positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def session(at, day):
    if at is None or at.date().isoformat() != day:
        return False
    return time(9) <= at.time() <= time(11, 30) or time(12, 30) <= at.time() <= time(15, 30)


def same_trading_period(a, b):
    return (a.time() <= time(11, 30)) == (b.time() <= time(11, 30))


def snapshots(project, day, code, *, path=None, include_close=False):
    path = path or project / "data/mufg-panel/research.sqlite"
    tomorrow = (datetime.fromisoformat(day) + timedelta(days=1)).date().isoformat()
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            rows = db.execute(
                "SELECT id,started_at,known_at,quality,raw_board_gzip FROM samples "
                "WHERE symbol=? AND operation='board' AND http_status=200 AND known_at>=? "
                "AND known_at<? ORDER BY julianday(known_at),id",
                (code[:4], day, tomorrow),
            )
            for seq, start, end, quality, raw in rows:
                at, started = timestamp(end), timestamp(start)
                close = (
                    include_close
                    and at is not None
                    and at.date().isoformat() == day
                    and time(15, 30) < at.time() <= time(15, 32)
                )
                if not (session(at, day) or close) or started is None or started > at:
                    continue
                if not raw or quality not in {"observed_book", "incomplete_or_crossed_book"}:
                    continue
                body = gzip.decompress(raw)
                board = json.loads(body)
                if board.get("Symbol") != code[:4] or board.get("Exchange") != 1:
                    raise ValueError("c500_board_identity")
                yield (
                    at,
                    board,
                    dict(
                        sample_id=seq,
                        known_at=at.isoformat(),
                        sha256=hashlib.sha256(body).hexdigest(),
                    ),
                )
    except (sqlite3.Error, OSError, EOFError, ValueError) as exc:
        raise ValueError(f"c500_mufg_data_unavailable:{code}") from exc


def receipt(board, field, at, day):
    event = timestamp(board.get(field + "Time"))
    px = board.get(field)
    if session(event, day) and event <= at and positive(px):
        return event, px
    return None


def displayed(board, at):
    levels = []
    for field in ("Buy1", "Sell1"):
        level = board.get(field) or {}
        when = timestamp(level.get("Time"))
        if not (
            when
            and session(when, at.date().isoformat())
            and same_trading_period(when, at)
            and timedelta(0) <= at - when <= MAX_AGE
            and level.get("Sign") == "0101"
            and positive(level.get("Price"))
            and positive(level.get("Qty"))
            and float(level["Qty"]).is_integer()
        ):
            return None
        levels.append((float(level["Price"]), int(level["Qty"])))
    return levels if levels[0][0] <= levels[1][0] else None


def coverage(project, decision, *, snapshot_source=None, displayed_source=None):
    source = snapshot_source or snapshots
    book = displayed_source or displayed
    result = {}
    day = decision["target"]
    for symbol in watch_codes(decision):
        result[symbol] = None
        try:
            for at, board, ref in source(project, day, symbol + "0"):
                trade = receipt(board, "CurrentPrice", at, day)
                if trade and at - trade[0] <= MAX_AGE and book(board, at):
                    result[symbol] = ref
                    break
        except ValueError:
            result[symbol] = {"issue": "capture_unavailable"}
    return result


def order(
    project,
    day,
    row,
    daily,
    atr,
    multiple,
    *,
    hard_stop_loss_pct=None,
    snapshot_source=None,
    displayed_source=None,
    error_prefix="c500_mufg",
):
    """Use the first observed book at the open/stop event. A missing usable book is a review."""
    source = snapshot_source or snapshots
    book = displayed_source or displayed
    code, label, qty = row["コード5桁"], row["区分"], int(row["株数"])
    buy = label.startswith("買い#")
    exit_at_open = label == "売り(成行・寄付)"
    threshold = None if exit_at_open else float(row["指値または逆指値"])
    filled = []
    bought_at = None
    notes = []
    last_open_ref = None
    for at, board, ref in source(project, day, code):
        opening = receipt(board, "OpeningPrice", at, day)
        if not opening:
            continue
        last_open_ref = ref
        if not positive(daily.get("O")) or not math.isclose(opening[1], daily["O"]):
            raise ValueError(f"{error_prefix}_open_disagreement:{code}")
        if (buy or exit_at_open) and bought_at is None:
            event, px = opening
            if buy and px > threshold:
                return [], [dict(**ref, outcome="opening_above_limit", opening=px)]
            action = "BUY" if buy else "SELL"
        else:
            # A running low predating a modeled purchase cannot trigger that purchase's stop.
            hits = [
                val
                for field in ("LowPrice", "CurrentPrice")
                if (val := receipt(board, field, at, day))
                and val[1] <= threshold
                and (bought_at is None or val[0] > bought_at)
            ]
            if not buy and opening[1] <= threshold:
                hits.append(opening)
            if not hits:
                continue
            event, px = min(hits)
            action = "SELL"
        if (
            at - event > MAX_AGE
            or not same_trading_period(event, at)
            or at.time() >= time(15, 25)
            or not (levels := book(board, at))
        ):
            raise ValueError(f"{error_prefix}_event_book_unavailable:{code}:{action}")
        bid, ask = levels
        proof = dict(**ref, event_at=event.isoformat(), trade_price=px, bid=bid, ask=ask)
        if action == "BUY":
            if ask[0] > threshold:
                return [], [dict(**proof, outcome="ask_above_limit")]
            shares = min(qty, ask[1] // 100 * 100)
            if not shares:
                return [], [dict(**proof, outcome="no_displayed_lot")]
            paid = max(ask[0], min(threshold, round(px * 1.001, 4)))
            filled.append((action, paid, shares, at.strftime("%H:%M:%S.%f"), row["注文ID"]))
            notes.append(dict(**proof, outcome="buy", shares=shares))
            qty, bought_at = shares, at
            threshold = stop_levels(paid, paid - multiple * atr, hard_stop_loss_pct)["stop_price"]
        else:
            if bid[1] < qty:
                raise ValueError(f"{error_prefix}_exit_depth_insufficient:{code}")
            paid = min(bid[0], round(px * 0.999, 4))
            filled.append((action, paid, qty, at.strftime("%H:%M:%S.%f"), ""))
            return filled, [*notes, dict(**proof, outcome="sell", shares=qty)]
    if (buy and bought_at is None) or exit_at_open:
        raise ValueError(f"{error_prefix}_open_missing:{code}")
    # A complete independent daily low can rule out a stop, never supply a fill price.
    if last_open_ref is None or not positive(daily.get("L")) or daily["L"] <= threshold:
        raise ValueError(f"{error_prefix}_stop_unresolved:{code}")
    notes.append(dict(**last_open_ref, outcome="stop_not_reached", daily_low=daily["L"]))
    return filled, notes
