"""Check the first retained book for a paper execution, including split opening updates."""

import math

from .. import c500_mufg as market
from .. import c500_rakuten as rss


class BoardHold(ValueError):
    """The indicated instruction has no demonstrable fill on the retained board."""


def _same_open(board, at, event, price):
    return all(
        (trade := market.receipt(board, field, at, event.date().isoformat()))
        and trade[0] == event
        and math.isclose(trade[1], price, rel_tol=1e-9)
        for field in ("OpeningPrice", "CurrentPrice")
    )


def _preopen_quotes(board, event):
    for side in ("Buy1", "Sell1"):
        quote = board.get(side)
        if not isinstance(quote, dict) or quote.get("Sign") != "0107":
            return False
        stamp = market.timestamp(quote.get("Time"))
        if not stamp or stamp.date() != event.date() or not stamp < event:
            return False
    return True


# Apply prospectively. Never reinterpret already recorded decisions during recovery.
OPEN_SELL_START = "2026-12-24"


def _opening_sell_book(rows, event, price):
    """A resting market sell is priced at the open, not at the moving last trade.

    Lock the market-time bound to the first receipt of the opening print. Only
    paired indicative quotes can delay the check. Never scan beyond their first
    transition, even for a better price, a larger size or a newer timestamp.
    """
    day = event.date().isoformat()
    first_at = first_raw = previous_at = previous_trade = None
    count = 0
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
        if count:
            proof.update(preopen_snapshot=first_raw, preopen_count=count)
        return at, board, proof, levels
    raise BoardHold("mufg_ordinary_book_unavailable" if count else "event_book_missing")


def event_book(rows, event, market_price, policy, session, *, opening_sell=False):
    if (
        opening_sell
        and session == "OPEN"
        and policy == "mufg_ordinary_book"
        and event.date().isoformat() >= OPEN_SELL_START
    ):
        return _opening_sell_book(rows, event, market_price)
    first_preopen, preopen_count = None, 0
    fields = (
        ("CurrentPrice",) if session == "CLOSE" else ("OpeningPrice", "LowPrice", "CurrentPrice")
    )
    for at, board, raw in rows:
        if preopen_count and not _same_open(board, at, event, market_price):
            raise BoardHold("mufg_ordinary_book_unavailable")
        if at < event:
            continue
        matches = [
            receipt
            for field in fields
            if (receipt := market.receipt(board, field, at, event.date().isoformat()))
            and receipt[0] == event
        ]
        if not matches:
            continue
        if not any(math.isclose(px, market_price, rel_tol=1e-9) for _, px in matches):
            if session == "CLOSE":
                raise ValueError("closing_price_disagreement")
            continue
        if at - event > market.MAX_AGE or not market.same_trading_period(event, at):
            raise BoardHold("stale_board")
        if session != "CLOSE" and at.time().isoformat() >= "15:25:00":
            raise BoardHold("event_book_unavailable")
        if policy == "mufg_ordinary_book":
            # A trade may arrive before the quote fields switch from pre-open.
            # Only defer that transition. Never skip a special, thin or later book.
            if session == "OPEN" and _preopen_quotes(board, event):
                if not _same_open(board, at, event, market_price):
                    raise BoardHold("mufg_ordinary_book_unavailable")
                if not preopen_count:
                    first_preopen = raw
                preopen_count += 1
                continue
            levels = market.displayed(board, at)
            if not levels:
                raise BoardHold("mufg_ordinary_book_unavailable")
            if preopen_count:
                if any(market.timestamp(board[k]["Time"]) != event for k in ("Buy1", "Sell1")):
                    raise BoardHold("mufg_ordinary_book_unavailable")
                raw = dict(raw, preopen_snapshot=first_preopen, preopen_count=preopen_count)
            return at, board, raw, levels
        if board.get("_rss_special"):
            raise BoardHold("special_quote")
        if not board.get("_rss_non_special"):
            raise BoardHold("quote_condition_unverified")
        levels = rss.displayed(board, at, policy=policy)
        if levels:
            return at, board, raw, levels
        for key in ("Buy1", "Sell1"):
            when = market.timestamp(board[key].get("Time"))
            if when and at - when > market.MAX_AGE:
                raise BoardHold("stale_board")
            if board[key].get("Qty") == 0:
                raise BoardHold("insufficient_depth")
        raise BoardHold("incomplete_board")
    if preopen_count:
        raise BoardHold("mufg_ordinary_book_unavailable")
    raise BoardHold("event_book_missing")
