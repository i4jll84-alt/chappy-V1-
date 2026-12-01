"""Read-only valuations of the positions recorded in the paper account summary."""

import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal

from trading_system.plan_holdings import JST, HoldingsReader, positive
from trading_system.plan_performance import performance
from trading_system.research_panel import excel_clock, excel_date

CODE = re.compile(r"[0-9][0-9A-Z]{3}0")


@dataclass(frozen=True)
class Quote:
    price: Decimal
    at: datetime
    source: str


def market_stamp(day, clock):
    return datetime.combine(excel_date(day), excel_clock(clock), JST)


def valid_trade(at, now):
    return at <= now and (
        time(9) <= at.time() <= time(11, 30) or time(12, 30) <= at.time() <= time(15, 30)
    )


def rss_quotes(payload, now):
    result = {}
    for code, values in payload.items():
        try:
            day, clock, raw_price = values
            at = market_stamp(day, clock)
            price = positive(raw_price)
            if CODE.fullmatch(code) and price and valid_trade(at, now):
                result[code] = Quote(price, at, "楽天RSS")
        except (TypeError, ValueError, OverflowError):
            continue
    return result


def board_quotes(project, codes, now):
    path = project / "data/mufg-panel/research.sqlite"
    if not codes or not path.is_file():
        return {}
    result = {}
    start = now.astimezone(JST).replace(hour=0, minute=0, second=0, microsecond=0)
    bounds = start.astimezone(UTC).isoformat(), now.astimezone(UTC).isoformat()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db:
        for code in codes:
            row = db.execute(
                "SELECT price,trade_time,known_at FROM samples WHERE symbol=? "
                "AND known_at BETWEEN ? AND ? AND operation='board' AND http_status=200 "
                "AND quality IN ('observed_book','incomplete_or_crossed_book') "
                "AND price>0 AND trade_time IS NOT NULL ORDER BY known_at DESC,id DESC LIMIT 1",
                (code[:4], *bounds),
            ).fetchone()
            if row:
                try:
                    at = datetime.fromisoformat(row[1])
                    known = datetime.fromisoformat(row[2])
                    if at.utcoffset() is None or known.utcoffset() is None:
                        continue
                    at = at.astimezone(JST)
                    price = positive(row[0])
                    if price and at >= start and known <= now and valid_trade(at, known):
                        result[code] = Quote(price, at, "三菱UFJ板")
                except (TypeError, ValueError, OverflowError):
                    continue
    return result


def latest_quote(row, *feeds):
    choices = [feed[row["code"]] for feed in feeds if row["code"] in feed]
    day, close = row.get("price_date"), positive(row.get("current_price"))
    if day and close:
        choices.append(
            Quote(close, datetime.combine(excel_date(day), time(15, 30), JST), "保存終値")
        )
    return max(choices, key=lambda q: q.at, default=None)


def price_status(quote, now):
    if not quote:
        return "未取得"
    if quote.source == "保存終値":
        return "保存終値"
    if quote.at.date() < now.date():
        return "過去の約定"
    if time(11, 30) <= now.time() < time(12, 30):
        return "昼休み"
    if now.time() >= time(15, 30):
        return "取引終了"
    return "直近約定" if now - quote.at <= timedelta(seconds=90) else "90秒超・最終約定"


def valuation(row, quote):
    if not quote or not row["holding_date"] or quote.at.date().isoformat() < row["holding_date"]:
        return None, None, None
    cost, entry, qty = row["acquisition_cost"], row["entry_price"], row["shares"]
    difference = quote.price - entry if entry and "分割・併合" not in row["note"] else None
    net, pct = performance(quote.price * qty if qty else None, cost)
    return difference, net, pct


def account_totals(states, rows, prices, now):
    """Publish an intraday total only when every booked holding has a same-day mark."""
    totals = {}
    for key, (count, day) in states.items():
        held = [r for r in rows if r["plan"] == key]
        valued = []
        for r in held:
            q = prices.get(r["code"])
            if q and q.at.date() == now.date():
                _, net, _ = valuation(r, q)
                if net is not None:
                    valued.append((net, r["acquisition_cost"]))
        amount = pct = None
        if day and count == len(held) == len(valued):
            amount = sum((v for v, _ in valued), Decimal(0))
            basis = sum(cost for _, cost in valued)
            pct = amount / basis * 100 if basis else None
        totals[key] = (amount, pct, len(valued))
    return totals


def candles(rows, period, now):
    """Only accept unambiguous OHLC rows. Leave absent minutes empty on the chart."""
    result = {}
    conflicts = set()
    for row in rows:
        try:
            day, clock, *raw = row
            if period == "1M":
                at = market_stamp(day, clock)
                if at.second or not valid_trade(at, now):
                    continue
            else:
                at = datetime.combine(excel_date(day), time(), JST)
            o, h, low, c = (positive(v) for v in raw)
            if at > now or not all((o, h, low, c)) or not low <= min(o, c) <= max(o, c) <= h:
                continue
            if at in result and result[at] != (o, h, low, c):
                conflicts.add(at)
            result[at] = (o, h, low, c)
        except (TypeError, ValueError, OverflowError):
            continue
    series = [(at, *result[at]) for at in sorted(result.keys() - conflicts)]
    if period == "1M" and series:
        series = [bar for bar in series if bar[0].date() == series[-1][0].date()]
    return series


class Books:
    def __init__(self, project):
        self.project = project
        self.reader = HoldingsReader(project)

    def load(self, now):
        registry = json.loads((self.project / "config/forward-plans.json").read_bytes())
        keys = [plan["id"] for plan in registry["plans"] if plan["stage"] == "active"]
        summary = json.loads((self.project / "data/plan-forward/summary.json").read_bytes())
        plans = {key: summary["plans"][key] for key in keys if key in summary["plans"]}
        holdings = self.reader.read(plans, now)
        states = {}
        for key in keys:
            plan = plans.get(key, {})
            held = plan.get("positions")
            count = len(held) if isinstance(held, (dict, list)) else held
            states[key] = (count, plan.get("holdings_date") or plan.get("last_mark"))
        return holdings["rows"], states, holdings["issue"]
