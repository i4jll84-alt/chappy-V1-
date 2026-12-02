from copy import deepcopy
from datetime import datetime

import pytest

from trading_system.research import shared_c_execution as execution

DAY = "2026-12-03"
SIGNAL = "2026-12-02"


def when(clock):
    return datetime.fromisoformat(f"{DAY}T{clock}+09:00")


def order(code="72030", shares=100, limit=1010):
    return dict(
        code=code,
        shares=shares,
        limit_price=limit,
        reserve_amount=shares * limit + execution.fee(shares * limit),
        signal_atr14=20.0,
        sector33="A",
    )


def position(code="72030", strategy="D5-2", **kwargs):
    result = dict(
        strategy=strategy,
        code=code,
        sector33="A",
        entry_date=SIGNAL,
        shares=100,
        entry_price=1000.0,
        entry_fee=60.0,
        stop_price=960.0,
        highest_close=1000.0,
        last_known_close=1000.0,
        hold_days=2,
        sell_next_open=False,
        sell_reason="",
    )
    result.update(kwargs)
    return result


def bar(code="72030", **kwargs):
    result = dict(
        Code=code,
        Open=1000.0,
        High=1100.0,
        Low=980.0,
        Close=1020.0,
        SMA5=1050.0,
        ATR14=20.0,
        Factor=1.0,
        IsLimitDownLock=False,
    )
    result.update(kwargs)
    return result


def quote(
    clock="09:00:00", opening=1000.0, bid=999.0, ask=1000.0, qty=10000, event_clock=None, low=None
):
    at = when(clock)
    board = dict(
        _rss_non_special=True,
        OpeningPrice=opening,
        OpeningPriceTime=when(event_clock or clock).isoformat(),
        Buy1=dict(Price=bid, Qty=qty, Time=at.isoformat()),
        Sell1=dict(Price=ask, Qty=qty, Time=at.isoformat()),
    )
    if low is not None:
        board.update(LowPrice=low, LowPriceTime=at.isoformat())
    return at, board, dict(sample_id=1, known_at=at.isoformat())


@pytest.fixture
def replay(monkeypatch):
    received = {}
    monkeypatch.setattr(execution.rss, "quote_policy", lambda _: "observed_non_special")
    monkeypatch.setattr(execution.rss, "snapshots", lambda _, day, code, **kw: received[code])
    return received


def settle(replay, positions=None, d=None, b=None, bars=None, nav=5_000_000):
    state = dict(cash=5_000_000.0, nav=nav, positions=positions or [], last_mark=SIGNAL)
    decision = dict(
        signal=SIGNAL, target=DAY, d_orders=d or [], b_orders=b or [], topix_ok=True, ex_codes=[]
    )
    return execution.settle(None, decision, state, bars or [bar()])


def test_entry_fee_and_separate_receipt_paper_price(replay):
    replay["72030"] = [quote(ask=1001)]
    result, trades, proof = settle(replay, b=[order()])
    assert trades[0]["price"] == pytest.approx(1001)
    assert result["cash"] == pytest.approx(5_000_000 - execution.fee(100100))
    assert result["positions"][0]["stop_price"] == 961
    filled = next(p for p in proof if p.get("modeled_fill_shares"))
    assert filled["market_trade_price"] == 1000
    assert filled["modeled_fill_price"] == 1001
    assert filled["slippage"] == 1
    assert proof[0]["timing_assumption"] == execution.TIMING_ASSUMPTION


def test_no_double_use_of_same_displayed_ask(replay):
    replay["72030"] = [quote(qty=100)]
    result, trades, proof = settle(replay, d=[order()], b=[order()])
    assert len(result["positions"]) == len(trades) == 1
    assert any(p.get("outcome") == "no_displayed_lot" for p in proof)


def test_unfilled_reservation_is_not_reused(replay):
    replay["72030"] = [quote(opening=1011, ask=1011)]
    replay["67580"] = [quote()]
    result, trades, _ = settle(
        replay, d=[order(), order("67580")], nav=100000, bars=[bar(Open=1011), bar("67580")]
    )
    assert not trades and not result["positions"]


@pytest.mark.parametrize(
    "sell_clock,buy_clock,expected",
    [
        ("09:00:00", "09:00:00", True),
        ("09:01:00", "09:00:00", False),
    ],
)
def test_only_same_or_earlier_auction_sale_releases_funds(replay, sell_clock, buy_clock, expected):
    replay["72030"] = [quote(clock=sell_clock)]
    replay["67580"] = [quote(clock=buy_clock)]
    result, trades, _ = settle(
        replay,
        positions=[position(sell_next_open=True)],
        d=[order("67580")],
        nav=100000,
        bars=[bar(), bar("67580")],
    )
    assert any(t["action"] == "BUY" for t in trades) is expected
    assert result["cash"] < 5_000_000


def test_interest_uses_calendar_days_and_minimum_one_day(replay):
    replay["72030"] = [quote(bid=1000)]
    _, trades, _ = settle(
        replay, positions=[position(sell_next_open=True, entry_date="2026-11-27")]
    )
    assert trades[0]["interest"] == 46
    assert execution.interest(100000, DAY, DAY) == 7
    assert trades[0]["pnl"] == -60 - 60 - 46


def test_limit_down_defers_sale_and_trailing_updates(replay):
    replay["72030"] = [quote(opening=900, bid=899, ask=900)]
    old = position(strategy="B1-A", sell_next_open=True, highest_close=1200)
    result, trades, _ = settle(
        replay, positions=[old], bars=[bar(Open=900, Low=900, Close=900, IsLimitDownLock=True)]
    )
    assert not trades
    held = result["positions"][0]
    assert held["stop_price"] == old["stop_price"]
    assert held["highest_close"] == old["highest_close"]
    assert held["sell_next_open"] is True
    assert held["last_known_close"] == 900


def test_trail_uses_previous_highest_close_and_only_next_day(replay):
    replay["72030"] = [quote()]
    result, trades, _ = settle(
        replay,
        positions=[position(strategy="B1-A", highest_close=1100)],
        bars=[bar(Low=980, Close=1200, ATR14=50)],
    )
    assert not trades
    assert result["positions"][0]["stop_price"] == 1000
    assert result["positions"][0]["highest_close"] == 1200


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"Low": 940}, "stop_execution_unresolved"),
        ({"Factor": 0.5}, "held_corporate_action_unresolved"),
        ({"Factor": None}, "held_corporate_action_unresolved"),
    ],
)
def test_unresolved_evidence_aborts_without_mutation(replay, change, reason):
    replay["72030"] = [quote()]
    state = dict(cash=5_000_000.0, nav=5_000_000.0, positions=[position()], last_mark=SIGNAL)
    decision = dict(signal=SIGNAL, target=DAY, d_orders=[], b_orders=[], topix_ok=True)
    before = deepcopy(state)
    with pytest.raises(execution.SharedCReview, match=reason):
        execution.settle(None, decision, state, [bar(**change)])
    assert state == before


def test_fourth_day_close_requires_execution_evidence(replay):
    replay["72030"] = [quote()]
    with pytest.raises(execution.SharedCReview, match="closing_execution_unresolved"):
        settle(replay, positions=[position(hold_days=4)])


def test_gap_uses_actual_receipt_and_book_with_b_slippage(replay):
    replay["72030"] = [quote(opening=950, bid=948, ask=950)]
    result, trades, proof = settle(
        replay, positions=[position(strategy="B1-A")], bars=[bar(Open=950, Low=940, Close=950)]
    )
    assert not result["positions"]
    assert trades[0]["price"] == 948
    assert proof[1]["market_trade_price"] == 950


def test_intraday_stop_requires_received_event_and_depth(replay):
    replay["72030"] = [
        quote(),
        quote(clock="10:00:00", event_clock="09:00:00", bid=950, ask=951, low=950),
    ]
    result, trades, _ = settle(replay, positions=[position()], bars=[bar(Low=950)])
    assert not result["positions"]
    assert trades[0]["event_at"] == when("10:00:00").isoformat()
    assert trades[0]["price"] == 950


def test_no_board_does_not_create_synthetic_daily_fill(replay):
    replay["72030"] = []
    with pytest.raises(execution.SharedCReview, match="no_received_board"):
        settle(replay, d=[order()])


@pytest.mark.parametrize("d_open", [1000.0, 1011.0])
def test_later_d_auction_keeps_preopen_priority_over_earlier_b(replay, d_open):
    replay["72030"] = [quote(clock="09:01:00", opening=d_open, bid=d_open, ask=d_open)]
    replay["67580"] = [quote()]
    _, trades, proof = settle(
        replay, d=[order()], b=[order("67580")], nav=100000, bars=[bar(Open=d_open), bar("67580")]
    )
    assert not any(t["strategy"] == "B1-A" for t in trades)
    assert any(
        p.get("strategy") == "D5-2"
        and p.get("outcome") == "reserved"
        and p["reservation_phase"] == "preopen"
        for p in proof
    )


def test_large_unaffordable_d_is_skipped_for_smaller_d(replay):
    replay["72030"] = [quote()]
    replay["67580"] = [quote()]
    _, trades, _ = settle(
        replay, d=[order(shares=200), order("67580")], nav=100000, bars=[bar(), bar("67580")]
    )
    assert [t["code"] for t in trades] == ["67580"]


def closing_quote(price=1020, event="15:30:00", known="15:30:15"):
    row = quote(clock=known, event_clock="09:00:00", qty=1)
    row[1].update(CurrentPrice=price, CurrentPriceTime=when(event).isoformat())
    return row


def test_fourth_day_closing_print_allows_explicit_full_moc_paper_assumption(replay):
    replay["72030"] = [quote(), closing_quote()]
    result, trades, proof = settle(replay, positions=[position(hold_days=4)])
    assert not result["positions"]
    assert trades[0]["price"] == 1020
    assert trades[0]["reason"] == "4日目引け"
    close_proof = next(p for p in proof if p.get("quantity_assumption"))
    assert close_proof["auction_executed_quantity"] is None
    assert close_proof["actual_account_fill"] is None
    assert close_proof["modeled_fill_shares"] == 100
    assert close_proof["displayed_bid"]["Qty"] == 1
    assert close_proof["displayed_depth_used_for_auction_capacity"] is False
    assert close_proof["order_planned_on"] == SIGNAL
    assert close_proof["event_at"] == when("15:30:00").isoformat()
    assert close_proof["known_at"] == when("15:30:15").isoformat()


@pytest.mark.parametrize(
    "price,event,known,reason",
    [
        (1030, "15:30:00", "15:30:15", "closing_price_disagreement"),
        (1020, "15:29:59", "15:30:15", "closing_execution_unresolved"),
        (1020, "15:30:00", "15:35:01", "closing_execution_unresolved"),
    ],
)
def test_closing_print_must_match_official_close_and_exact_auction_time(
    replay, price, event, known, reason
):
    replay["72030"] = [quote(), closing_quote(price, event, known)]
    with pytest.raises(execution.SharedCReview, match=reason):
        settle(replay, positions=[position(hold_days=4)])


def test_late_rss_closing_receipt_requires_explicit_opt_in(tmp_path):
    import json
    import sqlite3
    from datetime import UTC

    from trading_system.research import c500_rakuten as rss

    path = tmp_path / "data/rss-panel/research.sqlite"
    path.parent.mkdir(parents=True)
    fields = {
        "銘柄コード": "7203",
        "市場コード": "T",
        "現在日付": DAY,
        "始値": 1000,
        "始値詳細時刻": "09:00:00",
        "現在値": 1020,
        "現在値詳細時刻": "15:30:00",
        "_capture": dict(
            formula_verified=True,
            excel_ready=True,
            calculation_done=True,
            requested_symbol="7203.T",
            error_fields=[],
        ),
    }
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE rakuten_board_samples "
            "(id INTEGER PRIMARY KEY, symbol TEXT, known_at TEXT, fields_json TEXT)"
        )
        for clock in ("15:30:15", "15:35:01"):
            db.execute(
                "INSERT INTO rakuten_board_samples(symbol,known_at,fields_json) VALUES(?,?,?)",
                ("7203", when(clock).astimezone(UTC).isoformat(), json.dumps(fields)),
            )
    assert list(rss.snapshots(tmp_path, DAY, "72030", policy="observed_non_special")) == []
    received = list(
        rss.snapshots(tmp_path, DAY, "72030", policy="observed_non_special", include_close=True)
    )
    assert len(received) == 1
    assert received[0][0] == when("15:30:15")
    assert received[0][1]["CurrentPriceTime"] == when("15:30:00").isoformat()


@pytest.mark.parametrize(
    "daily_change", [dict(IsExRightsDay=True), dict(ExRT="1"), dict(Factor=0.5)]
)
def test_late_corporate_action_cannot_cancel_and_reallocate_frozen_reservation(
    replay, daily_change
):
    replay["72030"] = [quote()]
    replay["67580"] = [quote()]
    state = dict(cash=5000000.0, nav=100000.0, positions=[], last_mark=SIGNAL)
    before = deepcopy(state)
    decision = dict(
        signal=SIGNAL,
        target=DAY,
        topix_ok=True,
        ex_codes=[],
        d_orders=[order(), order("67580")],
        b_orders=[],
    )
    with pytest.raises(execution.SharedCReview, match="order_corporate_action_not_known_at_cutoff"):
        execution.settle(None, decision, state, [bar(**daily_change), bar("67580")])
    assert state == before


@pytest.mark.parametrize(
    "excluded,daily_change",
    [
        (["72030"], dict(Factor=1.0)),
        ([], dict(Factor=1.0, ExRT=1)),
        ([], dict(Factor=1.0, IsExRightsDay=True)),
    ],
)
def test_held_rights_require_review_even_with_unit_adjustment_factor(
    replay, excluded, daily_change
):
    replay["72030"] = [quote()]
    state = dict(cash=5000000.0, nav=5000000.0, positions=[position()], last_mark=SIGNAL)
    before = deepcopy(state)
    decision = dict(
        signal=SIGNAL, target=DAY, topix_ok=True, ex_codes=excluded, d_orders=[], b_orders=[]
    )
    with pytest.raises(execution.SharedCReview, match="held_corporate_action_unresolved"):
        execution.settle(None, decision, state, [bar(**daily_change)])
    assert state == before


@pytest.mark.parametrize(
    "buy_event,expected,exception",
    [
        ("09:00:00", True, True),
        ("09:00:30", False, False),
        ("09:00:45", True, False),
        ("09:00:50", True, False),
    ],
)
def test_earlier_sale_requires_known_receipt_by_later_buy_event_except_simultaneous(
    replay, buy_event, expected, exception
):
    replay["72030"] = [quote(clock="09:00:45", event_clock="09:00:00")]
    replay["67580"] = [quote(clock=buy_event)]
    _, trades, evidence = settle(
        replay,
        positions=[position(sell_next_open=True)],
        d=[order("67580")],
        nav=100000,
        bars=[bar(), bar("67580")],
    )
    assert any(t["action"] == "BUY" for t in trades) is expected
    if expected:
        reservation = next(p for p in evidence if p.get("outcome") == "reserved")
        funding = reservation["funding_sales"][0]
        assert funding["known_at"] == when("09:00:45").isoformat()
        assert funding["same_timestamp_exception"] is exception


@pytest.mark.parametrize(
    "previous_high,expected_stop",
    [
        (1002.9, 1000.9),
        (1003.0, 1010.0),
        (1003.1, 1010.0),
    ],
)
def test_b_small_atr_three_atr_boundary_activates_entry_plus_ten(
    replay, previous_high, expected_stop
):
    replay["72030"] = [quote()]
    result, trades, _ = settle(
        replay,
        positions=[
            position(strategy="B1-A", entry_price=1000.0, highest_close=previous_high, hold_days=2)
        ],
        bars=[bar(Low=980.0, Close=1200.0, ATR14=1.0)],
    )
    assert not trades
    held = result["positions"][0]
    assert held["stop_price"] == pytest.approx(expected_stop)
    assert held["highest_close"] == 1200.0


def test_b_initial_stop_applies_ninety_percent_floor_when_two_atr_is_lower(replay):
    replay["72030"] = [quote()]
    buy = dict(order(), signal_atr14=100.0)
    result, trades, _ = settle(replay, b=[buy])
    held = result["positions"][0]
    assert trades[0]["action"] == "BUY"
    assert held["stop_price"] == pytest.approx(round(held["entry_price"] * 0.9, 1))
    assert held["stop_price"] > round(held["entry_price"] - 200.0, 1)


def test_b_trailing_preserves_ninety_percent_floor_when_atr_expands(replay):
    replay["72030"] = [quote()]
    result, trades, _ = settle(
        replay,
        positions=[position(strategy="B1-A", stop_price=900.0, highest_close=1000.0, hold_days=2)],
        bars=[bar(Low=980.0, Close=1200.0, ATR14=100.0)],
    )
    assert not trades
    held = result["positions"][0]
    assert held["stop_price"] == 900.0
    assert held["highest_close"] == 1200.0
