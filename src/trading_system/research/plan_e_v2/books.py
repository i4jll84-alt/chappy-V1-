"""Check the first retained book for a paper execution, including split opening updates."""

import math

from .. import c500_mufg as market
from .. import c500_rakuten as rss
from ..sor_exits import BoardHold, opening_sell_book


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


def event_book(rows, event, market_price, policy, session, *, opening_sell=False):
    if (
        opening_sell
        and session == "OPEN"
        and policy == "mufg_ordinary_book"
        and event.date().isoformat() >= OPEN_SELL_START
    ):
        return opening_sell_book(rows, event, market_price)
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
