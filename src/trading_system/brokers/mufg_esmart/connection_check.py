"""Decode and inspect retained historical board payloads; no connection functions."""

import json
import math
from datetime import datetime


class ProbeError(RuntimeError):
    """Messages are fixed local reason codes, never server text or credentials."""


def _object(body):
    try:
        value = json.loads(body)
    except (ValueError, UnicodeError):
        raise ProbeError("invalid_json_response") from None
    if not isinstance(value, dict):
        raise ProbeError("invalid_response_shape")
    return value


def _number(value, *, positive=False):
    try:
        return (
            not isinstance(value, bool)
            and isinstance(value, (int, float))
            and math.isfinite(value)
            and (value > 0 if positive else value >= 0)
        )
    except OverflowError:
        return False


def inspect_board(board, completed):
    issues = []
    if (
        board.get("Symbol") != "7203"
        or type(board.get("Exchange")) is not int
        or board["Exchange"] != 1
    ):
        issues.append("unexpected_symbol_or_exchange")
    if not _number(board.get("CurrentPrice"), positive=True):
        issues.append("current_price_missing_or_invalid")
    quote_time = None
    try:
        value = datetime.fromisoformat(board["CurrentPriceTime"])
        if value.utcoffset() is None or value > completed:
            raise ValueError
        quote_time = value.isoformat()
    except (ValueError, TypeError, KeyError):
        issues.append("current_price_time_missing_or_invalid")
    levels = {}
    # Official API names Bid/Ask are reversed; inspect Sell/Buy levels explicitly.
    for side in ("Sell", "Buy"):
        valid = 0
        for index in range(1, 11):
            level = board.get(f"{side}{index}")
            if (
                isinstance(level, dict)
                and _number(level.get("Price"), positive=True)
                and _number(level.get("Qty"))
            ):
                valid += 1
            else:
                issues.append(f"{side.lower()}_{index}_missing_or_invalid")
        levels[side.lower()] = valid
    return {
        "issues": issues,
        "valid_levels": levels,
        "current_price_time": quote_time,
        "source_updated_at": None,  # No single update time for the whole board.
        "published_at": None,
        "freshness_verified": False,
        "market_fill_verified": False,
    }
