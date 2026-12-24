"""Shared, offline MUFG SOR sell rules. No orders, account access or ledger writes."""

import math
from datetime import time

from . import c500_mufg as market

START = "2026-12-25"
RULE = "tse_open_auction_v2"
RELEASES = {
    "sor_morning_auction_expired": "PAPER_EXPIRED",
    "sor_broker_restriction": "PAPER_NOT_SENT",
}


class BoardHold(ValueError):
    """The indicated instruction has no demonstrable fill on the retained board."""


def opening_sell_book(rows, event, price):
    """A resting market sell is priced at the open, not at the moving last trade.

    Lock the market-time bound to the first receipt of the opening print. Only
    paired indicative quotes can delay the check. Never scan beyond their first
    transition, even for a better price, a larger size or a newer timestamp.
    """
    day = event.date().isoformat()
    first_at = first_raw = previous_at = previous_trade = None
    count = 0
    auction = day >= START
    volume = volume_time = None
    for at, board, raw in rows:
        if first_at is None and at < event:
            continue
        opening = market.receipt(board, "OpeningPrice", at, day)
        current = market.receipt(board, "CurrentPrice", at, day)
        if first_at is None and not opening:
            if (
                board.get("OpeningPrice") is None
                and not board.get("OpeningPriceTime")
                and not current
                and not market.receipt(board, "LowPrice", at, day)
            ):
                continue
            raise BoardHold("opening_receipt_missing")
        if (
            not opening
            or opening[0] != event
            or not math.isclose(opening[1], price, rel_tol=1e-9)
            or (previous_at and at < previous_at)
        ):
            raise BoardHold("mufg_ordinary_book_unavailable")
        if at - event > market.MAX_AGE or not market.same_trading_period(event, at):
            raise BoardHold("stale_board")
        if first_at is None:
            first_at, first_raw = at, raw
            if auction:
                volume = board.get("TradingVolume")
                volume_time = market.timestamp(board.get("TradingVolumeTime"))
                if not (
                    market.positive(volume)
                    and float(volume).is_integer()
                    and volume_time
                    and event <= volume_time <= at
                ):
                    raise BoardHold("opening_volume_unverified")
        quotes = [board.get(k) for k in ("Buy1", "Sell1")]
        if not all(isinstance(q, dict) for q in quotes):
            raise BoardHold("mufg_ordinary_book_unavailable")
        times = [market.timestamp(q.get("Time")) for q in quotes]
        indicative = all(q.get("Sign") == "0107" for q in quotes)
        # A complete first ordinary book never needed a separate last-trade
        # field. Only a split feed needs continuity across successive receipts.
        if indicative or count:
            if (
                not current
                or current[0] < event
                or (previous_trade and current[0] < previous_trade)
            ):
                raise BoardHold("mufg_ordinary_book_unavailable")
            previous_at, previous_trade = at, current[0]
        if indicative:
            if not all(
                t and t.date() == event.date() and t <= event and at - t <= market.MAX_AGE
                for t in times
            ):
                raise BoardHold("mufg_ordinary_book_unavailable")
            if (
                not all(
                    market.positive(q.get("Price"))
                    and market.positive(q.get("Qty"))
                    and float(q["Qty"]).is_integer()
                    for q in quotes
                )
                or quotes[0]["Price"] > quotes[1]["Price"]
            ):
                raise BoardHold("mufg_ordinary_book_unavailable")
            count += 1
            continue
        levels = market.displayed(board, at)
        if not levels or not all(event <= t <= first_at for t in times):
            raise BoardHold("mufg_ordinary_book_unavailable")
        proof = dict(
            raw,
            opening_sell_rule="first_transition_v1",
            opening_known_at=first_at.isoformat(),
            quote_times=[t.isoformat() for t in times],
        )
        if auction:
            proof.update(
                opening_sell_rule=RULE,
                first_cumulative_volume=int(volume),
                first_volume_time=volume_time.isoformat(),
            )
        if count:
            proof.update(preopen_snapshot=first_raw, preopen_count=count)
        return at, board, proof, levels
    raise BoardHold("mufg_ordinary_book_unavailable" if count else "event_book_missing")


def check_available(position, qty):
    """Exits are whole-lot, all-or-none. A held or unknown quantity cannot be reused."""
    held = position.get("paper_reserved_qty", 0)
    shares = position.get("shares")
    if not (
        type(shares) is int
        and type(held) is int
        and type(qty) is int
        and qty > 0
        and 0 <= held <= shares
        and shares - held >= qty
    ):
        raise BoardHold("sell_quantity_unavailable")


def reserve_opening(proof, code, qty, used):
    """Cumulative volume is a sanity ceiling across sleeves, never a fill allocation."""
    if proof.get("opening_sell_rule") != RULE:
        return False
    total = used.get(code, 0) + qty
    if total > proof["first_cumulative_volume"]:
        raise BoardHold("opening_volume_insufficient")
    used[code] = total
    return True


class PaperRelease(BoardHold):
    """A terminal, unfilled simulated instruction backed by a specific observation."""

    def __init__(self, reason, at, checked, receipt=None):
        super().__init__(reason)
        self.at, self.checked, self.receipt = at, checked, receipt

    def record(self, order, evidence):
        if not (
            order["paper_only"] is True
            and order["side"] == "SELL"
            and order["session_type"] == "OPEN"
            and order["front_order_type"] == 13
            and order["requested_exchange"] == 9
            and order["filled_qty"] == 0
        ):
            raise ValueError("invalid_paper_release")
        order.update(
            fill_status=RELEASES[str(self)],
            known_at=self.at.isoformat(),
            broker_checked_at=self.checked,
        )
        evidence.append(
            dict(
                kind="paper_exit_released",
                order_id=order["order_id"],
                reason=str(self),
                known_at=self.at.isoformat(),
                remaining_qty=order["order_qty"],
                broker_checked_at=self.checked,
                opening_receipt=self.receipt,
                paper_only=True,
            )
        )


def verify_morning(event, rows, check, decision):
    """Require an on-time instruction and the original morning preflight.

    check(instant) verifies identity, eligibility and lot size at the requested time.
    A missing check or an ambiguous auction is never proof of expiry.
    """
    cutoff = event.replace(hour=9, minute=0, second=0, microsecond=0)
    recorded = market.timestamp(decision.get("recorded_at"))
    if not (
        decision.get("prospective") is True
        and recorded
        and recorded.date() == event.date()
        and recorded < cutoff
    ):
        raise BoardHold("opening_instruction_unverified")
    try:
        checked = check(cutoff)
    except BoardHold as exc:
        if str(exc) == "sor_broker_restriction" and getattr(exc, "checked_at", None):
            raise PaperRelease(str(exc), cutoff, exc.checked_at) from exc
        raise
    if event.time() >= time(12, 30):
        for received, board, raw in rows:
            first = market.receipt(board, "OpeningPrice", received, event.date().isoformat())
            if first:
                if (
                    first[0] == event
                    and received - event <= market.MAX_AGE
                    and received.time() < time(15, 25)
                    and market.timestamp(raw.get("known_at")) == received
                ):
                    raise PaperRelease("sor_morning_auction_expired", received, checked, raw)
                break
        raise BoardHold("opening_receipt_missing")
    return checked if event == cutoff else check(event)


def next_exit(day, rows, *, low, close, stop, deadline, after=None):
    """Select one remaining instruction, after a known purchase or release only.

    A timed sell is reserved before the closing auction. A low first printed in
    that auction cannot retroactively trigger a competing continuous-market order.
    """
    if stop is not None and low <= stop:
        hits = []
        for received, board, _ in rows:
            for field in ("LowPrice", "CurrentPrice"):
                receipt = market.receipt(board, field, received, day)
                if receipt and receipt[1] <= stop and (not after or receipt[0] > after):
                    hits.append(receipt)
        if not hits:
            raise BoardHold("stop_execution_unresolved")
        event, px = min(hits)
        if not deadline or event.time() < time(15, 25):
            return event, px, "INTRADAY_STOP", "stop_touch"
    if deadline:
        return market.timestamp(f"{day}T15:30:00+09:00"), close, "CLOSE", deadline
    return None


def validate_sequence(day, rows):
    """Independently reject repeated sells, ambiguous releases and stale follow-ups."""
    last = {}
    for row in rows:
        status = row["fill_status"]
        if status in RELEASES.values():
            at = market.timestamp(row.get("known_at"))
            checked = market.timestamp(row.get("broker_checked_at"))
            if not (
                day >= START
                and checked
                and checked.date().isoformat() == day
                and time(8, 30) <= checked.time() < time(9)
                and row["side"] == "SELL"
                and row["session_type"] == "OPEN"
                and row.get("front_order_type") == 13
                and row.get("requested_exchange") == 9
                and row.get("paper_only") is True
                and row["filled_qty"] == 0
                and status == RELEASES.get(row.get("reason"))
                and at
                and at.date().isoformat() == day
                and row["exec_price"] is None
                and row.get("commission_yen") == 0
                and row.get("order_qty", 0) > 0
                and (
                    at.time() == time(9)
                    if status == "PAPER_NOT_SENT"
                    else at.time() >= time(12, 30)
                )
            ):
                raise ValueError("invalid_paper_release")
        if day < START or row["side"] != "SELL":
            continue
        key = row["strategy"], row["code"]
        previous = last.get(key)
        if previous:
            at = market.timestamp(row.get("event_at"))
            if not (
                previous["fill_status"] in RELEASES.values()
                and row["session_type"] in ("CLOSE", "INTRADAY_STOP")
                and row.get("paper_only") is True
                and row.get("requested_exchange") == 9
                and row["order_qty"] == previous["order_qty"]
                and row.get("cash_margin") == previous.get("cash_margin")
                and row.get("front_order_type") == (16 if row["session_type"] == "CLOSE" else 30)
                and (
                    at
                    and at.date().isoformat() == day
                    and at > market.timestamp(previous["known_at"])
                    or at is None
                    and row["fill_status"] == "PENDING_BOARD"
                )
            ):
                raise ValueError("unreconciled_sell_retry")
        last[key] = row


def validate_proofs(day, decision, orders, evidence):
    """Check the saved release and auction witnesses before settlement and on report replay."""
    if day < START:
        return
    used = {}
    for order in orders:
        if order.get("fill_status") in RELEASES.values():
            receipts = [
                r
                for r in evidence
                if r.get("kind") == "paper_exit_released" and r.get("order_id") == order["order_id"]
            ]
            if (
                len(receipts) != 1
                or any(
                    receipts[0].get(k) != order.get(k)
                    for k in ("reason", "known_at", "broker_checked_at", "paper_only")
                )
                or receipts[0].get("remaining_qty") != order["order_qty"]
                or (
                    order["fill_status"] == "PAPER_EXPIRED"
                    and (receipts[0].get("opening_receipt") or {}).get("known_at")
                    != order["known_at"]
                )
            ):
                raise ValueError("paper_release_evidence_mismatch")
        if not (order.get("front_order_type") == 13 and order["filled_qty"]):
            continue
        fills = [
            r
            for r in evidence
            if r.get("kind") == "observed_board_and_estimated_fill"
            and all(
                r.get(k) == order.get(k)
                for k in ("code", "strategy", "side", "event_at", "known_at")
            )
        ]
        if len(fills) != 1:
            raise ValueError("auction_evidence_missing")
        proof = fills[0]
        event = market.timestamp(order.get("event_at"))
        recorded = market.timestamp(decision.get("recorded_at"))
        first = market.timestamp(proof.get("opening_known_at"))
        known = market.timestamp(order.get("known_at"))
        stamp = market.timestamp(proof.get("first_volume_time"))
        if not (
            recorded
            and decision.get("prospective") is True
            and recorded.date().isoformat() == day
            and recorded.time() < time(9)
            and order["side"] == "SELL"
            and order["session_type"] == "OPEN"
            and order.get("paper_only") is True
            and order.get("requested_exchange") == 9
            and event
            and event.date().isoformat() == day
            and time(9) <= event.time() <= time(11, 30)
            and stamp
            and first
            and known
            and event <= stamp <= first <= known
            and known - event <= market.MAX_AGE
            and proof.get("estimated_fill_price") == order["exec_price"] == order["ref_price"]
            and proof.get("estimated_fill_qty") == order["filled_qty"] == order["order_qty"]
            and type(proof.get("first_cumulative_volume")) is int
            and reserve_opening(proof, order["code"], order["filled_qty"], used)
        ):
            raise ValueError("auction_evidence_mismatch")
