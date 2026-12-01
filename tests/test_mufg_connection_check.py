"""Offline verification of retained original board payloads and their timestamps."""

import json
from datetime import datetime, timedelta

import pytest

from trading_system.brokers.mufg_esmart import connection_check as archive

AT = datetime.fromisoformat("2026-11-30T09:00:02+09:00")


def board():
    data = dict(Symbol="7203", Exchange=1, CurrentPrice=100, CurrentPriceTime=AT.isoformat())
    for side in ("Buy", "Sell"):
        for depth in range(1, 11):
            data[side + str(depth)] = dict(Price=100, Qty=100)
    return data


def test_saved_board_decoder_preserves_original_and_unknown_update_times():
    raw = json.dumps(board(), ensure_ascii=False, indent=2).encode()
    before = raw[:]
    decoded = archive._object(raw)
    result = archive.inspect_board(decoded, AT)
    assert raw == before and decoded == board()
    assert result["issues"] == [] and result["valid_levels"] == {"buy": 10, "sell": 10}
    assert result["source_updated_at"] is None and result["published_at"] is None
    assert result["freshness_verified"] is result["market_fill_verified"] is False


@pytest.mark.parametrize("raw", [b"not json", b"[]", b'"value"'])
def test_saved_board_decoder_rejects_nonobject_payloads(raw):
    with pytest.raises(archive.ProbeError):
        archive._object(raw)


@pytest.mark.parametrize("value", [None, 0, -1, True, float("nan")])
def test_missing_or_invalid_price_is_never_upgraded(value):
    data = board()
    data["CurrentPrice"] = value
    assert "current_price_missing_or_invalid" in archive.inspect_board(data, AT)["issues"]
    assert data["CurrentPrice"] is value


@pytest.mark.parametrize(
    "value", [None, "invalid", "2026-11-30T09:00:02", (AT + timedelta(seconds=1)).isoformat()]
)
def test_unavailable_naive_or_future_market_times_stay_unverified(value):
    data = board()
    data["CurrentPriceTime"] = value
    result = archive.inspect_board(data, AT)
    assert "current_price_time_missing_or_invalid" in result["issues"]
    assert result["current_price_time"] is None


def test_wrong_identity_and_missing_levels_are_explicit():
    data = board()
    data["Symbol"] = "1234"
    data["Buy1"]["Qty"] = None
    result = archive.inspect_board(data, AT)
    assert "unexpected_symbol_or_exchange" in result["issues"]
    assert "buy_1_missing_or_invalid" in result["issues"]
    assert result["valid_levels"] == {"buy": 9, "sell": 10}
