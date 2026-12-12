"""Read-only valuations of the positions recorded in the paper account summary."""

import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

from trading_system.plan_holdings import JST, HoldingsReader, positive
from trading_system.plan_performance import performance
from trading_system.research_panel import excel_clock, excel_date

PERIOD_MINUTES = {"5M": 5, "15M": 15}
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
    """Latest saved RSS trade for valuation, independent of book fill qualification."""
    from trading_system.research import c500_mufg as shared
    from trading_system.research import c500_rakuten as rss

    path = project / "data/rss-panel/research.sqlite"
    if not codes or not path.is_file():
        return {}
    result = {}
    start = now.astimezone(JST).replace(hour=0, minute=0, second=0, microsecond=0)
    bounds = start.astimezone(UTC).isoformat(), now.astimezone(UTC).isoformat()
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)
    ) as db:
        for code in codes:
            if not CODE.fullmatch(code):
                continue
            rows = db.execute(
                "SELECT known_at,fields_json FROM rakuten_board_samples WHERE symbol=? "
                "AND known_at BETWEEN ? AND ? ORDER BY known_at DESC,id DESC",
                (code[:4], *bounds),
            )
            for known_at, raw in rows:
                try:
                    known = shared.timestamp(known_at)
                    if known is None or known > now:
                        continue
                    fields = json.loads(raw)
                    if not isinstance(fields, dict):
                        continue
                    board = rss._normalize(fields, code[:4], start.date().isoformat(), known)
                    trade = shared.receipt(board, "CurrentPrice", known, start.date().isoformat())
                    if trade:
                        at, price = trade
                        result[code] = Quote(positive(price), at, "楽天RSS保存値")
                        break
                except (TypeError, ValueError, OverflowError):
                    continue
    return result


def sor_quotes(project, codes, now):
    from trading_system.research import plan_e_sor as sor

    path = project / sor.FOLDER / "research.sqlite"
    if not codes or not path.is_file():
        return {}
    day = now.astimezone(JST).date().isoformat()
    result = {}
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)
    ) as db:
        for code in codes:
            rows = db.execute(
                "SELECT trade_time,price,known_at FROM samples WHERE symbol=? "
                "AND known_at BETWEEN ? AND ? AND operation='board' AND http_status=200 "
                "AND quality IN ('observed_book','incomplete_or_crossed_book') AND price>0 "
                "ORDER BY known_at DESC,id DESC",
                (code[:4], day, now.isoformat()),
            )
            for trade, value, known in rows:
                at, received = sor.market.timestamp(trade), sor.market.timestamp(known)
                price = positive(value)
                if (
                    at
                    and received
                    and price
                    and sor.market.session(at, day)
                    and at <= received <= now
                ):
                    result[code] = Quote(price, at, "三菱UFJ・東証保存値")
                    break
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
    interval = PERIOD_MINUTES[period]
    result = {}
    conflicts = set()
    for row in rows:
        try:
            day, clock, *raw = row
            at = market_stamp(day, clock)
            if at.second or at.minute % interval or not valid_trade(at, now):
                continue
            o, h, low, c = (positive(v) for v in raw)
            if at > now or not all((o, h, low, c)) or not low <= min(o, c) <= max(o, c) <= h:
                continue
            if at in result and result[at] != (o, h, low, c):
                conflicts.add(at)
            result[at] = (o, h, low, c)
        except (TypeError, ValueError, OverflowError):
            continue
    series = [(at, *result[at]) for at in sorted(result.keys() - conflicts)]
    if series:
        series = [bar for bar in series if bar[0].date() == series[-1][0].date()]
    return series


def entry_status(row, now):
    """Holdings are acquired lots. Show the booked date only for a complete entry."""
    try:
        day = date.fromisoformat(row["entry_date"])
        mark = date.fromisoformat(row["holding_date"])
    except (KeyError, TypeError, ValueError):
        return "未確認"
    if day <= mark <= now.date() and positive(row["entry_price"]) and positive(row["shares"]):
        return f"買い約定 {day:%m/%d}"
    return "未確認"


def session_fills(project, plan, day, now):
    """Read only the committed close corresponding to the account's displayed mark."""
    from trading_system.plan_e_accounts import adapters

    try:
        if date.fromisoformat(day) > now.date():
            return None
        selected = adapters(project)
        if plan in selected:
            return selected[plan].fills(project, day, now)
        path = project / "data/plan-forward/accounts" / plan / "sessions" / day / "close.json"
        close = json.loads(path.read_bytes())
        stamp = datetime.fromisoformat(close["recorded_at"])
        if (
            close["target"] != day
            or close["account"]["last_mark"] != day
            or stamp.utcoffset() is None
            or stamp > now
        ):
            return None
        modeled = "modeled_executions" in close
        shared = plan == "C_SHARED"
        entries = close["trades" if shared else ("modeled_executions" if modeled else "events")]
        if not isinstance(entries, list):
            return None
        fills = []
        for event in entries:
            if shared:
                if event["paper_only"] is not True:
                    return None
                side = {"BUY": "買い約定", "SELL": "売り約定"}[event["action"]]
                executed = event["date"]
            elif modeled:
                side = {"BUY": "買い約定", "SELL": "売り約定"}[event["side"]]
                executed = event["exec_date"]
            else:
                side = {
                    "BUY": "買い約定",
                    "SELL_TIME": "売り約定",
                    "SELL_STOP_OPEN": "売り約定",
                    "SELL_STOP_INTRADAY": "売り約定",
                }.get(event["action"])
                if side is None:
                    continue
                executed = event["date"]
            code, qty, price = event["code"], positive(event["shares"]), positive(event["price"])
            if executed != day or not CODE.fullmatch(code) or not qty or not price:
                return None
            fills.append((code[:4], side, qty, price))
        return fills
    except (KeyError, ValueError, TypeError, OSError, sqlite3.Error):
        return None


class Books:
    def __init__(self, project):
        self.project = project
        self.reader = HoldingsReader(project)

    def load(self, now):
        from trading_system.plan_e_accounts import snapshots

        plans = snapshots(self.project)
        if plans:
            self.labels = {key: row["display_name"] for key, row in plans.items()}
        else:
            registry = json.loads((self.project / "config/forward-plans.json").read_bytes())
            self.labels = {
                p["id"]: p.get("display_name", p["id"])
                for p in registry["plans"]
                if p["stage"] == "active"
            }
            summary = json.loads((self.project / "data/plan-forward/summary.json").read_bytes())
            plans = {key: summary["plans"][key] for key in self.labels if key in summary["plans"]}
        keys = list(self.labels)
        holdings = self.reader.read(plans, now)
        states = {}
        for key in keys:
            plan = plans.get(key, {})
            held = plan.get("positions")
            count = len(held) if isinstance(held, (dict, list)) else held
            states[key] = (count, plan.get("holdings_date") or plan.get("last_mark"))
        return holdings["rows"], states, holdings["issue"]
