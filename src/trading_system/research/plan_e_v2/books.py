"""Check the first retained RSS book that identifies the requested market event."""

import math

from .. import c500_mufg as market
from .. import c500_rakuten as rss


class BoardHold(ValueError):
    """The indicated instruction has no demonstrable fill on the retained board."""


def event_book(rows, event, market_price, policy, session):
    fields = (
        ("CurrentPrice",) if session == "CLOSE" else ("OpeningPrice", "LowPrice", "CurrentPrice")
    )
    for at, board, raw in rows:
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
            levels = market.displayed(board, at)
            if not levels:
                raise BoardHold("mufg_ordinary_book_unavailable")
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
    raise BoardHold("event_book_missing")
