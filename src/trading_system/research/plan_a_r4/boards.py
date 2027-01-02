"""Read-only checks over the existing V1 MUFG capture. No network client or credentials."""

import gzip
import hashlib
import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime, time

from .. import c500_mufg as market
from .. import plan_e_sor as sor
from .. import sor_exits as exits
from ..sor_exits import BoardHold
from .base import KEY, stamp
from .risk import lots, round_tick


def connection(project):
    path = (project / sor.FOLDER / "research.sqlite").resolve()
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)


def proposal(project, day, row, cfg, deadline):
    code = row["code"]
    checked = sor.check(project, code, deadline, "BUY", False, row["order_qty"], None, "OPEN")
    start = stamp(day, 8, 30)
    if not start <= datetime.fromisoformat(checked) < deadline:
        raise BoardHold("preopen_metadata_late")
    with closing(connection(project)) as db:
        (data,) = db.execute(
            "SELECT body FROM sor_checks WHERE symbol=? AND known_at=?", (code[:4], checked)
        ).fetchone()
        data = json.loads(data)
        for label in ("primaryexchange", "symbol", "regulations"):
            ref = data["raw_refs"][label]
            saved = db.execute(
                "SELECT raw FROM sor_responses WHERE symbol=? AND operation=? AND received_at=? "
                "AND sha256=? AND http_status=200",
                (code[:4], label, ref["received_at"], ref["sha256"]),
            ).fetchone()
            received = datetime.fromisoformat(ref["received_at"])
            if not (
                saved
                and start <= received <= datetime.fromisoformat(checked)
                and hashlib.sha256(saved[0]).hexdigest() == ref["sha256"]
                and json.loads(saved[0]) == data[label]
            ):
                raise BoardHold("preopen_metadata_digest")
        sample = db.execute(
            "SELECT id,known_at,raw_board_gzip FROM samples WHERE symbol=? AND known_at>=? "
            "AND known_at<? AND operation='board' AND http_status=200 "
            "ORDER BY known_at DESC,id DESC LIMIT 1",
            (code[:4], (deadline - market.MAX_AGE).isoformat(), deadline.isoformat()),
        ).fetchone()
    if not sample or not sample[2]:
        raise BoardHold("preopen_board_missing")
    raw = gzip.decompress(sample[2])
    board = json.loads(raw)
    if board.get("Symbol") != code[:4] or board.get("Exchange") != 1 or board.get("OpeningPrice"):
        raise BoardHold("preopen_identity")
    quotes = [board.get(k) or {} for k in ("Buy1", "Sell1")]
    if not all(
        q.get("Sign") in ("0107", "0101")
        and market.positive(q.get("Price"))
        and market.positive(q.get("Qty"))
        and market.timestamp(q.get("Time"))
        and start <= market.timestamp(q["Time"]) <= datetime.fromisoformat(sample[1])
        for q in quotes
    ):
        raise BoardHold("preopen_special_or_missing_quote")
    symbol = data["symbol"]
    group = str(symbol["PriceRangeGroup"])
    if group not in ("10000", "10003"):
        raise BoardHold("preopen_tick_group")
    upper = symbol["UpperLimit"]
    if not market.positive(upper) or max(q["Price"] for q in quotes) >= upper:
        raise BoardHold("upper_limit_preopen")
    # Never let rounding cause a discretionary resize after seeing the open.
    limit = round_tick(
        min(upper, round_tick(row["max_price"], group, up=False) / (1 + cfg["slip"])),
        group,
        up=False,
    )
    sor.check(project, code, deadline, "BUY", False, row["order_qty"], limit, "OPEN")
    return dict(
        code=code,
        limit=limit,
        group=group,
        upper=upper,
        lower=symbol["LowerLimit"],
        qty=row["order_qty"],
        metadata_at=checked,
        raw_refs=data["raw_refs"],
        sample_id=sample[0],
        known_at=sample[1],
        board_sha256=hashlib.sha256(raw).hexdigest(),
    )


def authorize(project, decision, cfg):
    day = decision["target"]
    approved, denied = {}, {}
    for row in decision["orders"]:
        try:
            approved[row["code"]] = proposal(project, day, row, cfg, stamp(day, 8, 55))
        except BoardHold as exc:
            denied[row["code"]] = str(exc)
        except (OSError, EOFError, ValueError, KeyError, TypeError, sqlite3.Error):
            denied[row["code"]] = "preopen_data_unverified"
    return approved, denied


def samples(project, day, code):
    return list(sor.snapshots(project, day, code, policy=sor.QUOTE_POLICY, include_close=True))


def observation(rows, day):
    marks = {}
    for h, m in [(9, 5), (9, 15), (10, 0)]:
        start = stamp(day, h, m)
        label = start.strftime("%H:%M")
        marks[label] = None
        for at, board, ref in rows:
            if at < start:
                continue
            tick = market.receipt(board, "CurrentPrice", at, day)
            if tick and start <= tick[0] <= at <= start + market.MAX_AGE:
                marks[label] = dict(price=tick[1], time=tick[0].isoformat(), receipt=ref)
                break
            if at > start + market.MAX_AGE:
                break
    return marks


def order(day, code, side, qty, session, reason):
    return dict(
        paper_only=True,
        strategy=KEY,
        code=code,
        session_type=session,
        order_id=f"{day}-{code}-{side}-{session}",
        side=side,
        order_qty=qty,
        filled_qty=0,
        exec_price=None,
        ref_price=None,
        commission_yen=0,
        slip_yen=0,
        event_at=None,
        known_at=None,
        fill_status="PENDING_BOARD",
        reason=reason,
        **sor.instruction(side, session, False),
    )


def fill(item, qty, px, event, at, proof, checked, cfg, *, reference=None):
    if not 0 < qty <= item["order_qty"] or qty % cfg["lot"] or not market.positive(px):
        raise ValueError("plan_a_fill_size")
    # Record the auction/traded price separately. Apply one adverse allowance,
    # net of any adverse move already reflected in a continuous-market fill.
    sign = 1 if item["side"] == "BUY" else -1
    ref = px if reference is None else reference
    observed = max(0.0, sign * (px - ref))
    slip = max(0, ref * cfg["slip"] - observed)
    item.update(
        filled_qty=qty,
        exec_price=px,
        ref_price=ref,
        commission_yen=qty * px * cfg["fee"],
        slip_yen=qty * slip,
        observed_slip_bp=sign * (px / ref - 1) * 10000,
        event_at=event.isoformat(),
        known_at=at.isoformat(),
        broker_checked_at=checked,
        fill_status="FILLED" if qty == item["order_qty"] else "PARTIAL",
        expired_qty=item["order_qty"] - qty,
    )
    return dict(
        proof,
        kind="observed_board_and_estimated_fill",
        code=item["code"],
        strategy=KEY,
        side=item["side"],
        order_id=item["order_id"],
        known_at=item["known_at"],
        event_at=item["event_at"],
        estimated_fill_price=px,
        estimated_fill_qty=qty,
    )


def opening(rows, day, bar):
    for at, board, _ in rows:
        first = market.receipt(board, "OpeningPrice", at, day)
        if first:
            if not math.isclose(first[1], bar["O"], abs_tol=1e-7):
                raise BoardHold("auction_daily_mismatch")
            return first
        if board.get("OpeningPrice") is not None or market.receipt(board, "CurrentPrice", at, day):
            raise BoardHold("opening_receipt_missing")
    raise BoardHold("opening_receipt_missing")


def buy(project, decision, item, permit, bar, rows, cfg, evidence):
    day = decision["target"]
    qty, code = item["order_qty"], item["code"]
    if permit["qty"] != qty or permit["code"] != code:
        raise BoardHold("preopen_instruction_mismatch")
    event, px = opening(rows, day, bar)
    if event.time() > time(11, 30):
        item.update(fill_status="EXPIRED", reason="morning_open_expired")
        return
    if not math.isclose(bar["AdjFactor"], 1, abs_tol=1e-9) or bar.get("ExRT") not in (
        "",
        None,
        "0",
        0,
    ):
        raise BoardHold("buy_overnight_action")
    if px >= permit["upper"] or (str(bar["UL"]) == "1" and bar["H"] == bar["O"]):
        item.update(fill_status="SKIPPED", reason="upper_limit")
        return
    if px > permit["limit"]:
        item.update(fill_status="EXPIRED", reason="above_preopen_limit")
        return
    checked = sor.check(project, code, event, "BUY", False, qty, permit["limit"], "OPEN")
    at, _, proof, _ = exits.opening_sell_book(rows, event, px)
    volume = proof["first_cumulative_volume"]
    if volume > bar["Vo"]:
        raise BoardHold("opening_volume_inconsistent")
    filled = min(qty, lots(volume * cfg["vol_part"], cfg))
    if not filled:
        item.update(fill_status="EXPIRED", reason="opening_volume_below_lot")
        return
    item["limit_price"] = permit["limit"]
    evidence.append(fill(item, filled, px, event, at, proof, checked, cfg))


def opening_sell(project, decision, pos, bar, rows, item, cfg, evidence):
    day = decision["target"]
    qty, code = item["order_qty"], item["code"]
    exits.check_available(pos, qty)

    def checker(at):
        return sor.check(project, code, at, "SELL", False, qty, None, "OPEN")

    try:
        # A documented disqualification before 09:00 is independent of the
        # auction. An unverified broker response leaves the reservation intact.
        exits.verify_morning(stamp(day, 9), rows, checker, decision)
        event, px = opening(rows, day, bar)
        checked = exits.verify_morning(event, rows, checker, decision)
    except exits.PaperRelease as release:
        item["reason"] = str(release)
        release.record(item, evidence)
        return release.at
    at, _, proof, _ = exits.opening_sell_book(rows, event, px)
    if (
        not exits.reserve_opening(proof, code, qty, {})
        or proof["first_cumulative_volume"] > bar["Vo"]
    ):
        raise BoardHold("opening_volume_unverified")
    evidence.append(fill(item, qty, px, event, at, proof, checked, cfg))
    return None


def first_touch(rows, day, bar, pos, after, deadline, *, allow_target=True):
    """First confirmed crossing. Never promote a later, more favourable quote."""
    stop, target = pos["stop"], pos["target"]
    need_stop, need_target = bar["L"] <= stop, allow_target and bar["H"] > target
    cutoff = stamp(day, 15, 25)
    if need_stop or need_target:
        for at, board, ref in rows:
            hits = []
            for field in ("OpeningPrice", "LowPrice", "HighPrice", "CurrentPrice"):
                tick = market.receipt(board, field, at, day)
                if not tick or (after and tick[0] <= after):
                    continue
                event, px = tick
                if not bar["L"] <= px <= bar["H"]:
                    raise BoardHold("daily_trade_range_mismatch")
                if (need_stop and px <= stop) or (need_target and px > target):
                    hits.append((event, 0 if px <= stop else 1, px, field))
            if not hits:
                continue
            event, target_hit, px, field = min(hits)
            if deadline and event >= cutoff:
                break
            if at - event > market.MAX_AGE or not market.same_trading_period(at, event):
                raise BoardHold("stale_trigger")
            if target_hit:
                if field == "OpeningPrice" or (
                    not after and event.time() == time(9) and px == bar["O"]
                ):
                    at, _, proof, _ = exits.opening_sell_book(rows, event, px)
                    return "TARGET", "gap_target", event, at, px, px, proof
                return "TARGET", "target", event, at, target, target, ref
            if event.time() >= time(15, 25):
                return "DEFER", "stop_at_auction", event, at, None, None, ref
            if at.time() >= time(15, 25):
                raise BoardHold("stop_after_continuous_market")
            levels = market.displayed(board, at)
            if not levels or levels[0][1] < pos["shares"]:
                raise BoardHold("stop_depth_unverified")
            return "INTRADAY_STOP", "stop", event, at, min(px, levels[0][0]), min(stop, px), ref
        else:
            raise BoardHold("crossing_time_unresolved")
    if deadline:
        event = stamp(day, 15, 30)
        for at, board, ref in rows:
            if event <= at <= event + market.MAX_AGE:
                final = market.receipt(board, "CurrentPrice", at, day)
                if final and final[0] == event:
                    if not math.isclose(final[1], bar["C"]):
                        raise BoardHold("close_price_disagreement")
                    return "CLOSE", deadline, event, at, bar["C"], bar["C"], ref
        raise BoardHold("closing_auction_unverified")
    return None


def sell(project, decision, pos, plan, bar, rows, cfg, orders, evidence, after=None):
    day, code, qty = decision["target"], pos["code"], pos["shares"]
    exits.check_available(pos, qty)
    deadline = plan["deadline"]
    if (
        str(bar["LL"]) == "1"
        and bar["H"] == bar["L"]
        and (bar["L"] <= pos["stop"] or plan["opening"] or deadline)
    ):
        pos["deferred"] = plan["opening"] or (
            "locked_stop" if bar["L"] <= pos["stop"] else "locked_deadline"
        )
        item = order(
            day, code, "SELL", qty, "OPEN" if plan["opening"] else "INTRADAY_STOP", pos["deferred"]
        )
        item.update(fill_status="DEFERRED_STOP_LOW")
        orders.append(item)
        return None
    if plan["opening"]:
        item = order(day, code, "SELL", qty, "OPEN", plan["opening"])
        orders.append(item)
        after = opening_sell(project, decision, pos, bar, rows, item, cfg, evidence)
        if item["filled_qty"]:
            return item
        if item["fill_status"] not in exits.RELEASES.values():
            raise BoardHold("opening_pending")
    # After an explicit release a retry can only be a proven stop or time exit.
    touch = first_touch(rows, day, bar, pos, after, deadline, allow_target=not plan["opening"])
    if not touch:
        return None
    session, reason, event, at, px, ref, proof = touch
    if session == "DEFER":
        pos["deferred"] = reason
        item = order(day, code, "SELL", qty, "INTRADAY_STOP", reason)
        item.update(
            fill_status="DEFERRED_STOP_LOW", event_at=event.isoformat(), known_at=at.isoformat()
        )
        orders.append(item)
        return None
    if after and event <= after:
        raise BoardHold("exit_before_purchase_or_release")
    item = order(day, code, "SELL", qty, session, reason)
    orders.append(item)
    if session == "TARGET":
        # Resting limit, not a time-on-close instruction.
        item.update(front_order_type=20, limit_price=pos["target"])
    checked = sor.check(project, code, event, "SELL", False, qty, item.get("limit_price"), session)
    evidence.append(fill(item, qty, px, event, at, proof, checked, cfg, reference=ref))
    return item
