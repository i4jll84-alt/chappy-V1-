"""Shared C forward-paper settlement using retained RSS books, without file writes.

The research account is a margin P&L account: cash pays fees and realized P&L,
not the financed entry principal. Market receipts and modeled executions are
separate. Missing execution evidence aborts the entire day's returned result.
"""

import copy
import math
import re
from datetime import date, time, timedelta

from . import c500_mufg as market
from . import c500_rakuten as rss

MODEL = "shared_c_rakuten_paper_v1"
TIMING_ASSUMPTION = "same_market_timestamp_sell_before_buy"


class SharedCReview(ValueError):
    """An unresolved day; callers must preserve the previous ledger unchanged."""

    def __init__(self, reason, evidence=None):
        super().__init__(f"shared_c_review:{reason}")
        self.evidence = evidence or []


def fee(value):
    return 10.0 + value * 0.0005


def interest(value, entry_date, exit_date):
    days = max(1, (date.fromisoformat(exit_date) - date.fromisoformat(entry_date)).days)
    return math.floor(value * 0.028 * days / 365.0)


def _review(reason, evidence):
    raise SharedCReview(reason, evidence)


def _code(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9][0-9A-Z]{3}0?", value):
        raise ValueError("shared_c_invalid_code")
    return value[:4] + "0"


def _number(value, name, *, zero=False):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"shared_c_invalid_{name}")
    if (value < 0) if zero else (value <= 0):
        raise ValueError(f"shared_c_invalid_{name}")
    return value


def _bars(frame):
    rows = frame.to_dict("records") if hasattr(frame, "to_dict") else frame
    if isinstance(rows, dict):
        rows = [dict(row, Code=code) for code, row in rows.items()]
    result = {}
    for row in rows:
        code = _code(row["Code"])
        if code in result:
            raise ValueError("shared_c_duplicate_bar")
        result[code] = row
    return result


def _ex_rights(bar):
    return bool(bar.get("IsExRightsDay", False)) or bar.get("ExRT") not in (
        None,
        "",
        0,
        0.0,
        "0",
        "0.0",
    )


def _observations(project, day, code, bar, policy, evidence, *, source=None):
    source = source or rss.snapshots
    rows = list(source(project, day, code, policy=policy, include_close=True))
    if not rows:
        _review(f"no_received_board:{code}", evidence)
    opening = None
    previous_at = None
    for at, board, ref in rows:
        if previous_at is not None and at < previous_at:
            _review(f"unordered_board:{code}", evidence)
        previous_at = at
        if board.get("_rss_replay_issue"):
            _review(f"{board['_rss_replay_issue']}:{code}", [*evidence, ref])
        current = market.receipt(board, "OpeningPrice", at, day)
        if current:
            if not market.positive(bar.get("Open")) or not math.isclose(
                current[1], float(bar["Open"]), rel_tol=1e-9
            ):
                _review(f"opening_disagreement:{code}", [*evidence, ref])
            if opening is not None and current != opening:
                _review(f"opening_receipt_changed:{code}", [*evidence, ref])
            opening = current
    if opening is None:
        _review(f"opening_receipt_missing:{code}", evidence)
    return rows, opening


def _book(rows, event, market_price, code, policy, evidence):
    # Only the first retained observation that can know this market event is used.
    for at, board, ref in rows:
        if at < event:
            continue
        day = at.date().isoformat()
        matching_receipt = any(
            (trade := market.receipt(board, field, at, day))
            and trade[0] == event
            and math.isclose(trade[1], market_price)
            for field in ("OpeningPrice", "LowPrice", "CurrentPrice")
        )
        if not matching_receipt:
            continue
        if (
            at - event > market.MAX_AGE
            or not market.same_trading_period(event, at)
            or at.time().isoformat() >= "15:25:00"
        ):
            _review(f"event_book_unavailable:{code}", [*evidence, ref])
        levels = rss.displayed(board, at, policy=policy)
        if not levels:
            _review(f"event_book_unavailable:{code}", [*evidence, ref])
        return at, board, ref, levels
    _review(f"event_book_missing:{code}", evidence)


def settle(project, decision, state, close_frame):
    """Return (new_state, trades, evidence), or raise without modifying inputs.

    Orders use the research snake_case fields. Position dictionaries use
    SharedPosition fields except entry_dt. Dates are ISO strings. All fills
    are paper assumptions, and each quote's displayed quantity is shared by D/B.
    No intraday/closing sale proceeds fund opening buys. Unfilled reservations
    remain consumed for the rest of this settlement.
    """
    evidence, trades = [], []
    try:
        return _settle(project, decision, state, close_frame, evidence, trades)
    except SharedCReview:
        raise
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        extra = getattr(exc, "evidence", [])
        if isinstance(extra, dict):
            extra = [extra]
        raise SharedCReview(str(exc), [*evidence, *extra]) from exc


def _settle(project, decision, state, close_frame, evidence, trades):
    day, signal = decision["target"], decision["signal"]
    if date.fromisoformat(day) <= date.fromisoformat(signal):
        raise ValueError("shared_c_nonfuture_target")
    if state.get("last_mark") != signal:
        raise ValueError("shared_c_state_signal_mismatch")
    result = copy.deepcopy(state)
    _number(result["cash"], "cash", zero=True)
    previous_nav = _number(result["nav"], "nav")
    positions = result["positions"]
    bars = _bars(close_frame)
    excluded = {_code(c) for c in decision.get("ex_codes", [])}
    policy = rss.quote_policy(project)
    evidence.append(dict(model=MODEL, timing_assumption=TIMING_ASSUMPTION, paper_only=True))
    seen = set()
    for p in positions:
        p["code"] = _code(p["code"])
        key = p["strategy"], p["code"]
        if key in seen or p["strategy"] not in {"D5-2", "B1-A"}:
            raise ValueError("shared_c_duplicate_or_invalid_position")
        seen.add(key)
        _number(p["entry_price"], "entry_price")
        _number(p["last_known_close"], "last_known_close")
        _number(p["stop_price"], "stop_price")
        if type(p["shares"]) is not int or p["shares"] <= 0:
            raise ValueError("shared_c_invalid_shares")
        if date.fromisoformat(p["entry_date"]) > date.fromisoformat(signal):
            raise ValueError("shared_c_future_position")
        bar = bars.get(p["code"])
        if bar is None:
            _review(f"held_bar_missing:{p['code']}", evidence)
        factor = bar.get("Factor", bar.get("AdjustmentFactor"))
        if p["code"] in excluded or _ex_rights(bar) or not market.positive(factor) or factor != 1:
            _review(f"held_corporate_action_unresolved:{p['code']}", evidence)

    orders = []
    for strategy, name in (("D5-2", "d_orders"), ("B1-A", "b_orders")):
        for index, raw in enumerate(decision[name]):
            o = dict(raw, strategy=strategy, code=_code(raw["code"]), rank=index)
            for name in ("limit_price", "reserve_amount", "signal_atr14"):
                _number(o[name], name)
            if type(o["shares"]) is not int or o["shares"] <= 0 or o["shares"] % 100:
                raise ValueError("shared_c_invalid_order_shares")
            if o["reserve_amount"] + 1e-6 < o["limit_price"] * o["shares"] + fee(
                o["limit_price"] * o["shares"]
            ):
                raise ValueError("shared_c_underreserved_order")
            key = strategy, o["code"]
            if key in {(x["strategy"], x["code"]) for x in orders}:
                raise ValueError("shared_c_duplicate_order")
            orders.append(o)

    candidates = []
    for o in orders:
        code, strategy = o["code"], o["strategy"]
        bar = bars.get(code)
        if (strategy, code) in seen or code in excluded:
            continue
        if strategy == "B1-A" and not decision["topix_ok"]:
            continue
        if bar is None:
            _review(f"order_bar_missing:{code}", evidence)
        factor = bar.get("Factor", bar.get("AdjustmentFactor", 1))
        if _ex_rights(bar) or not market.positive(factor) or factor != 1:
            # Daily confirmations received after the frozen decision cannot
            # retrospectively cancel a reservation and fund another order.
            _review(f"order_corporate_action_not_known_at_cutoff:{code}", evidence)
        candidates.append(o)
    observations = {}
    for code in dict.fromkeys([p["code"] for p in positions] + [o["code"] for o in candidates]):
        observations[code] = _observations(project, day, code, bars[code], policy, evidence)

    used_depth = {}

    def execution(code, event, market_price, shares, strategy, action, limit=None):
        requested_shares = shares
        rows, _ = observations[code]
        at, board, ref, levels = _book(rows, event, market_price, code, policy, evidence)
        side = "Sell1" if action == "BUY" else "Buy1"
        px, qty = levels[1 if action == "BUY" else 0]
        quote = board[side]
        depth_key = code, side, quote["Time"], px, qty
        remaining = qty - used_depth.get(depth_key, 0)
        if action == "BUY":
            if px > limit:
                evidence.append(dict(ref, code=code, strategy=strategy, outcome="ask_above_limit"))
                return None
            shares = min(shares, max(0, remaining) // 100 * 100)
            if not shares:
                evidence.append(dict(ref, code=code, strategy=strategy, outcome="no_displayed_lot"))
                return None
            price = max(px, min(limit, market_price * (1.001 if strategy == "B1-A" else 1)))
        else:
            if remaining < shares:
                _review(f"exit_depth_insufficient:{code}", [*evidence, ref])
            price = min(px, market_price * (0.999 if strategy == "B1-A" else 1))
        used_depth[depth_key] = used_depth.get(depth_key, 0) + shares
        proof = dict(
            ref,
            model=MODEL,
            strategy=strategy,
            code=code,
            action=action,
            event_at=event.isoformat(),
            known_at=at.isoformat(),
            market_trade_price=market_price,
            bid=levels[0],
            ask=levels[1],
            requested_shares=requested_shares,
            modeled_fill_price=price,
            modeled_fill_shares=shares,
            slippage=price - market_price,
            paper_only=True,
        )
        evidence.append(proof)
        return price, shares, proof

    def close(p, event, px, reason, closing_proof=None):
        fill = (
            (px, p["shares"], closing_proof)
            if closing_proof is not None
            else execution(p["code"], event, px, p["shares"], p["strategy"], "SELL")
        )
        price, shares, proof = fill
        value = shares * price
        financed = p["shares"] * p["entry_price"]
        charge = interest(financed, p["entry_date"], day)
        exit_fee = fee(value)
        gross = value - financed
        result["cash"] += gross - exit_fee - charge
        trades.append(
            dict(
                strategy=p["strategy"],
                code=p["code"],
                action="SELL",
                date=day,
                entry_date=p["entry_date"],
                price=price,
                shares=shares,
                reason=reason,
                fee=exit_fee,
                interest=charge,
                pnl=gross - p["entry_fee"] - exit_fee - charge,
                event_at=proof["event_at"],
                known_at=proof["known_at"],
                paper_only=True,
            )
        )
        positions.remove(p)
        return proof

    # Opening auctions can occur at different times for different symbols.
    # Releasing a later auction's exposure before an earlier buy would look ahead.
    events = []
    for p in positions:
        bar = bars[p["code"]]
        event, px = observations[p["code"]][1]
        if not bar.get("IsLimitDownLock", False) and (
            p.get("sell_next_open", False) or px <= p["stop_price"]
        ):
            events.append((event, 0, 0, p, px))
    for rank, o in enumerate(candidates):
        event, px = observations[o["code"]][1]
        events.append((event, 1, rank, o, px))
    reserved = 0.0
    sector_counts = {}
    for p in positions:
        if p["strategy"] == "B1-A":
            sector_counts[p["sector33"]] = sector_counts.get(p["sector33"], 0) + 1
    allocated, passed = set(), set()
    released = []

    def reserve_remaining(current_event=None):
        nonlocal reserved
        # Reserve all D candidates before B, even when their opening auctions
        # occur later. An expensive candidate does not prevent smaller later ones.
        for index, candidate in enumerate(candidates):
            if index in allocated or index in passed:
                continue
            if current_event and observations[candidate["code"]][1][0] < current_event:
                continue
            sector = candidate.get("sector33", "NONE")
            buy_event = observations[candidate["code"]][1][0]
            unobserved = [
                sale
                for sale in released
                if buy_event != sale["event"] and buy_event < sale["known"]
            ]
            blocked_sectors = sum(
                sale["strategy"] == "B1-A" and sale["sector"] == sector for sale in unobserved
            )
            if (
                candidate["strategy"] == "B1-A"
                and sector_counts.get(sector, 0) + blocked_sectors >= 3
            ):
                continue
            holdings = sum(p["last_known_close"] * p["shares"] for p in positions)
            blocked_exposure = sum(sale["exposure"] for sale in unobserved)
            available = max(0.0, previous_nav * 1.4 - holdings - reserved - blocked_exposure)
            if available < candidate["reserve_amount"]:
                continue
            reserved += candidate["reserve_amount"]
            allocated.add(index)
            if candidate["strategy"] == "B1-A":
                sector_counts[sector] = sector_counts.get(sector, 0) + 1
            evidence.append(
                dict(
                    code=candidate["code"],
                    strategy=candidate["strategy"],
                    outcome="reserved",
                    reserved_amount=candidate["reserve_amount"],
                    reservation_phase="preopen" if current_event is None else "after_sale",
                    released_at=None if current_event is None else current_event.isoformat(),
                    funding_sales=[
                        dict(
                            event_at=sale["event"].isoformat(),
                            known_at=sale["known"].isoformat(),
                            same_timestamp_exception=buy_event == sale["event"],
                        )
                        for sale in released
                        if sale not in unobserved
                    ],
                )
            )

    reserve_remaining()
    for event, kind, rank, item, px in sorted(events, key=lambda e: e[:3]):
        if kind == 0:
            if item["strategy"] == "B1-A":
                sector_counts[item["sector33"]] -= 1
            exposure = item["last_known_close"] * item["shares"]
            proof = close(item, event, px, item.get("sell_reason") or "ストップ以下寄り")
            released.append(
                dict(
                    event=event,
                    known=market.timestamp(proof["known_at"]),
                    exposure=exposure,
                    strategy=item["strategy"],
                    sector=item["sector33"],
                )
            )
            reserve_remaining(event)
            continue
        passed.add(rank)
        o = item
        strategy, code = o["strategy"], o["code"]
        sector = o.get("sector33", "NONE")
        if rank not in allocated:
            evidence.append(dict(code=code, strategy=strategy, outcome="buying_power_insufficient"))
            continue
        bar = bars[code]
        if bar.get("IsLimitUpLock", False) or px > o["limit_price"]:
            evidence.append(
                dict(
                    code=code,
                    strategy=strategy,
                    outcome="opening_unfilled",
                    reserved_amount=o["reserve_amount"],
                )
            )
            continue
        fill = execution(code, event, px, o["shares"], strategy, "BUY", o["limit_price"])
        if fill is None:
            continue
        price, shares, proof = fill
        entry_fee = fee(price * shares)
        result["cash"] -= entry_fee
        stop = round(price - 2 * o["signal_atr14"], 1)
        if strategy == "B1-A":
            stop = max(stop, round(price * 0.9, 1))
        p = dict(
            strategy=strategy,
            code=code,
            sector33=sector,
            entry_date=day,
            shares=shares,
            entry_price=price,
            entry_fee=entry_fee,
            stop_price=stop,
            highest_close=price,
            last_known_close=price,
            hold_days=1,
            sell_next_open=False,
            sell_reason="",
        )
        positions.append(p)
        # The entire reservation is withheld, including unfilled/price-improved parts.
        # Holdings above already include the filled principal, so avoid double charging it.
        reserved -= price * shares
        trades.append(
            dict(
                strategy=strategy,
                code=code,
                action="BUY",
                date=day,
                price=price,
                shares=shares,
                fee=entry_fee,
                interest=0,
                event_at=proof["event_at"],
                known_at=proof["known_at"],
                paper_only=True,
            )
        )

    for p in list(positions):
        code, strategy = p["code"], p["strategy"]
        bar = bars[code]
        close_price = bar.get("Close")
        if not market.positive(close_price) or not market.positive(bar.get("Low")):
            _review(f"daily_mark_missing:{code}", evidence)
        if bar.get("IsLimitDownLock", False):
            p["last_known_close"] = float(close_price)
            p["hold_days"] += 1
            evidence.append(dict(code=code, strategy=strategy, outcome="limit_down_deferred"))
            continue
        stop = p["stop_price"]
        if bar["Low"] <= stop:
            hits = []
            for at, board, _ in observations[code][0]:
                for field in ("LowPrice", "CurrentPrice"):
                    receipt = market.receipt(board, field, at, day)
                    if receipt and receipt[1] <= stop:
                        # On an entry day, a receipt predating the modeled purchase is unusable.
                        entry_known = next(
                            (
                                market.timestamp(t["known_at"])
                                for t in trades
                                if t["action"] == "BUY"
                                and t["code"] == code
                                and t["strategy"] == strategy
                            ),
                            None,
                        )
                        if entry_known is None or receipt[0] > entry_known:
                            hits.append(receipt)
            if not hits:
                _review(f"stop_execution_unresolved:{code}", evidence)
            event, px = min(hits)
            close(p, event, px, "日中ストップ到達")
            continue
        if strategy == "D5-2":
            if p["hold_days"] >= 4:
                # The MOC quantity is predetermined by the previous day's held
                # position, rather than chosen after seeing today's close.
                closing = None
                for at, board, ref in observations[code][0]:
                    receipt = market.receipt(board, "CurrentPrice", at, day)
                    if not receipt or receipt[0].time() != time(15, 30):
                        continue
                    if not timedelta(0) <= at - receipt[0] <= timedelta(minutes=5):
                        continue
                    if not math.isclose(receipt[1], float(close_price), rel_tol=1e-9):
                        _review(f"closing_price_disagreement:{code}", [*evidence, ref])
                    closing = dict(
                        ref,
                        model=MODEL,
                        strategy=strategy,
                        code=code,
                        action="SELL",
                        event_at=receipt[0].isoformat(),
                        known_at=at.isoformat(),
                        market_trade_price=receipt[1],
                        modeled_fill_price=float(close_price),
                        modeled_fill_shares=p["shares"],
                        slippage=0.0,
                        quantity_assumption="precommitted_moc_full_quantity_at_print",
                        order_planned_on=signal,
                        submitted_quantity=p["shares"],
                        auction_executed_quantity=None,
                        actual_account_fill=None,
                        displayed_bid=board.get("Buy1"),
                        displayed_ask=board.get("Sell1"),
                        displayed_depth_used_for_auction_capacity=False,
                        paper_only=True,
                    )
                    break
                if closing is None:
                    _review(f"closing_execution_unresolved:{code}", evidence)
                evidence.append(closing)
                close(
                    p,
                    market.timestamp(closing["event_at"]),
                    float(close_price),
                    "4日目引け",
                    closing_proof=closing,
                )
                continue
            if market.positive(bar.get("SMA5")) and close_price >= bar["SMA5"]:
                p["sell_next_open"] = True
                p["sell_reason"] = "5日線回復の翌寄り"
        else:
            atr = bar.get("ATR14")
            if not market.positive(atr):
                _review(f"atr_missing:{code}", evidence)
            if p["hold_days"] >= 2:
                p["stop_price"] = max(stop, round(p["highest_close"] - 2 * atr, 1))
                if p["highest_close"] >= p["entry_price"] + 3 * atr:
                    p["stop_price"] = max(p["stop_price"], round(p["entry_price"] + 10, 1))
                p["stop_price"] = max(p["stop_price"], round(p["entry_price"] * 0.9, 1))
            p["highest_close"] = max(p["highest_close"], float(close_price))
            if p["hold_days"] >= 25:
                p["sell_next_open"], p["sell_reason"] = True, "26日目寄付決済"
            elif p["hold_days"] >= 7 and (
                not market.positive(bar.get("SMA5")) or close_price <= bar["SMA5"]
            ):
                p["sell_next_open"], p["sell_reason"] = True, "7日目以降5日線割れ"
        p["last_known_close"] = float(close_price)
        p["hold_days"] += 1
    result["nav"] = result["cash"] + sum(
        (p["last_known_close"] - p["entry_price"]) * p["shares"] for p in positions
    )
    result["last_mark"] = day
    return result, trades, evidence
