"""Local SOR paper order terms and point-in-time broker evidence for Plan E ledgers."""

import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

from . import c500_mufg as market
from .sor_exits import BoardHold

START = "2026-12-14"
MODEL = "mufg_sor_tse_book_paper"
FOLDER = Path("data/plan-forward/mufg-sor")
QUOTE_POLICY = "mufg_ordinary_book"
# kabuStation SymbolSuccess.PriceRangeGroup for Japanese cash equities.
TICKS = {
    "10000": [
        (3000, 1),
        (5000, 5),
        (30000, 10),
        (50000, 50),
        (300000, 100),
        (500000, 500),
        (3000000, 1000),
        (5000000, 5000),
        (30000000, 10000),
        (50000000, 50000),
        (float("inf"), 100000),
    ],
    "10003": [
        (1000, 0.1),
        (3000, 0.5),
        (10000, 1),
        (30000, 5),
        (100000, 10),
        (300000, 50),
        (1000000, 100),
        (3000000, 500),
        (10000000, 1000),
        (30000000, 5000),
        (float("inf"), 10000),
    ],
    "10004": [
        (10000, 1),
        (30000, 5),
        (100000, 10),
        (300000, 50),
        (1000000, 100),
        (3000000, 500),
        (10000000, 1000),
        (30000000, 5000),
        (float("inf"), 10000),
    ],
}


def active(day):
    return day >= START


def order_config(day, cfg):
    """Use the SOR tariff for sizing and execution only, leaving frozen inputs intact."""
    return dict(cfg, fee_fixed=0.0, fee_rate=0.0) if active(day) else cfg


def expected_commission(day, order, cfg):
    """Check the route of a filled order. An exchange quote alone never qualifies."""
    if order.get("routing_model") != MODEL and order.get("requested_exchange") != 9:
        return cfg["fee_fixed"] + order["exec_price"] * order["filled_qty"] * cfg["fee_rate"]
    checked = market.timestamp(order.get("broker_checked_at"))
    event = market.timestamp(order.get("event_at"))
    if not (
        active(day)
        and order.get("routing_model") == MODEL
        and order.get("requested_exchange") == 9
        and order.get("board_exchange") == 1
        and order.get("paper_only") is True
        and checked
        and event
        and checked.date().isoformat() == event.date().isoformat() == day
        and checked < event
    ):
        raise ValueError("sor_fee_evidence_unverified")
    return 0.0


def preopen_caps(decision, state, cfg):
    """Reserve whole-lot quantities at the frozen limits before any fill is observed."""
    margin = (
        cfg.get("margin", {}).get("margin_type") == "STANDARD_6M"
        or cfg.get("account") == "spot_and_standard_margin_long"
    )
    basis = state.get("effective_equity", state["nav"])
    cash = max(0, state["cash"] - state.get("locked_withdrawal_cash", 0))
    d_used = sum(
        p["shares"] * (p["entry_price"] if margin else p["mark"])
        for p in state["positions"]
        if p["strategy"] == "D"
    )
    v_positions = [p for p in state["positions"] if p["strategy"] == "V"]
    v_used = sum(p["shares"] * p["mark"] for p in v_positions)
    d_room = max(0, decision.get("d_capital", basis * cfg["d_weight"]) - d_used)
    v_budget = decision.get("v_capital", basis * cfg["v_weight"])
    v_room = max(0, v_budget - v_used)
    headwind = decision.get("gate", {}).get("regime_headwind")
    leverage = (0.4 if headwind else cfg["allocation"]["max_gross_leverage"]) if margin else 1
    gross = max(0, basis * leverage - d_used - v_used)
    caps = {}
    for o in decision.get("d_orders", []):
        cost = o["limit_price"] * o["shares"]
        reserve = cost if margin else o["reserve"]
        allowed = reserve <= d_room and cost <= gross and (margin or reserve <= cash)
        caps["D", o["code"]] = o["shares"] if allowed else 0
        if allowed:
            d_room -= reserve
            gross -= cost
            if not margin:
                cash -= reserve
    slots = cfg["v"]["slots"]
    buys = decision.get("v_orders", [])
    for rank, o in enumerate(buys):
        left = len(buys) - rank
        budget = min(v_budget / slots, v_room / left, cash / left, gross)
        price = o["limit_price"]
        qty = max(0, math.floor(budget / price))
        qty = qty // cfg["lot"] * cfg["lot"] if rank < slots - len(v_positions) else 0
        caps["V", o["code"]] = qty
        if qty:
            cost = price * qty
            cash -= cost
            v_room -= cost
            gross -= cost
    return caps


def snapshots(project, day, code, *, policy, include_close):
    path = project / FOLDER / "research.sqlite"
    if not path.is_file():
        return
    for known, board, ref in market.snapshots(
        project, day, code, path=path, include_close=include_close
    ):
        yield known, board, dict(ref, source=MODEL, board_exchange=1)


def instruction(side, session, margin, reason=""):
    stop = session == "INTRADAY_STOP" or reason == "stop_gap_open"
    if side == "BUY":
        front = 21
    elif stop:
        front = 30
    else:
        front = 13 if session == "OPEN" else 16
    return dict(
        routing_model=MODEL,
        requested_exchange=9,
        board_exchange=1,
        front_order_type=front,
        cash_margin=(2 if side == "BUY" else 3) if margin else 1,
        margin_trade_type=1 if margin else None,
    )


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS sor_checks(
        symbol TEXT NOT NULL, known_at TEXT NOT NULL, body TEXT NOT NULL,
        PRIMARY KEY(symbol,known_at))""")
    db.execute("""CREATE TABLE IF NOT EXISTS sor_responses(
        symbol TEXT NOT NULL, operation TEXT NOT NULL, received_at TEXT NOT NULL,
        http_status INTEGER NOT NULL, sha256 TEXT NOT NULL, raw BLOB NOT NULL,
        PRIMARY KEY(symbol,operation,received_at))""")


def applicable(rules, event, side, margin):
    products = {0, 2, 4} if margin and side == "BUY" else {0, 5, 7} if margin else {0, 1}
    for rule in rules:
        if not isinstance(rule, dict):
            raise BoardHold("sor_regulation_unverified")
        product, direction, level = rule.get("Product"), rule.get("Side"), rule.get("Level")
        if (
            type(product) is not int
            or product not in range(10)
            or direction not in ("0", "1", "2")
            or type(rule.get("Exchange")) is not int
        ):
            raise BoardHold("sor_regulation_unverified")
        if product not in products or direction not in ("0", "2" if side == "BUY" else "1"):
            continue
        if rule["Exchange"] in (3, 5, 6) or level == 0:
            continue
        try:
            start = datetime.strptime(rule["LimitStartDay"], "%Y/%m/%d %H:%M").replace(
                tzinfo=market.JST
            )
            end = (
                datetime.strptime(rule["LimitEndDay"], "%Y/%m/%d %H:%M").replace(tzinfo=market.JST)
                if rule.get("LimitEndDay")
                else datetime.max.replace(tzinfo=market.JST)
            )
        except (KeyError, TypeError, ValueError):
            raise BoardHold("sor_regulation_period_unverified") from None
        if start <= event <= end:
            raise BoardHold(
                "sor_broker_restriction" if level == 2 else "sor_broker_warning_unverified"
            )


def check(project, code, event, side, margin, qty, limit, session):
    # Resting auction instructions must have qualified before their auction.
    # The closing auction starts at 15:25. A late morning open cannot revive a morning-only order.
    cutoff = event
    if session == "OPEN":
        if event.time() > time(11, 30):
            raise BoardHold("sor_morning_auction_expired")
        cutoff = min(event, event.replace(hour=9, minute=0, second=0, microsecond=0))
    elif session == "CLOSE":
        cutoff = event.replace(hour=15, minute=25, second=0, microsecond=0)
    path = project / FOLDER / "research.sqlite"
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute(
                "SELECT known_at,body FROM sor_checks WHERE symbol=? AND known_at>=? "
                "AND known_at<? ORDER BY known_at DESC LIMIT 1",
                (code[:4], cutoff.date().isoformat(), cutoff.isoformat()),
            ).fetchone()
    except sqlite3.Error:
        raise BoardHold("sor_broker_check_unavailable") from None
    if not row or cutoff - datetime.fromisoformat(row[0]) > timedelta(minutes=30):
        raise BoardHold("sor_broker_check_unavailable")
    data = json.loads(row[1])
    primary, symbol, restrictions = (
        data.get(k) for k in ("primaryexchange", "symbol", "regulations")
    )
    if not all(
        isinstance(b, dict) and b.get("Symbol") == code[:4] for b in (primary, symbol, restrictions)
    ):
        raise BoardHold("sor_broker_identity_unverified")
    # The official schema names PrimaryExchange; its published example names Exchange.
    primary_market = primary.get("PrimaryExchange", primary.get("Exchange"))
    if (
        type(primary_market) is not int
        or primary_market != 1
        or primary.get("Exchange", primary_market) != primary_market
        or type(symbol.get("Exchange")) is not int
        or symbol["Exchange"] != 1
    ):
        raise BoardHold("sor_primary_market_not_tokyo")
    if symbol.get("TradingUnit") != 100 or qty % 100:
        raise BoardHold("sor_trading_unit_unverified")
    if margin and side == "BUY" and symbol.get("MarginBuy") is not True:
        raise BoardHold("sor_standard_margin_buy_unavailable")
    rules = restrictions.get("RegulationsInfo")
    if not isinstance(rules, list):
        raise BoardHold("sor_regulations_unverified")
    try:
        applicable(rules, cutoff, side, margin)
    except BoardHold as exc:
        exc.checked_at = row[0]
        raise
    if event != cutoff:
        applicable(rules, event, side, margin)
    if limit is not None:
        lower, upper = symbol.get("LowerLimit"), symbol.get("UpperLimit")
        if not (market.positive(lower) and market.positive(upper) and lower <= limit <= upper):
            raise BoardHold("sor_price_band_unverified")
        ticks = TICKS.get(str(symbol.get("PriceRangeGroup")))
        if not ticks:
            raise BoardHold("sor_tick_group_unverified")
        tick = next(step for boundary, step in ticks if limit <= boundary)
        if Decimal(str(limit)) % Decimal(str(tick)):
            raise BoardHold("sor_invalid_limit_tick")
    return row[0]
