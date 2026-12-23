"""Prospective paper market-on-open exits, using synthetic recorded observations."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

import pytest
from test_plan_e_sor import ACCOUNTS, replay, seed_sor_eligibility

from trading_system.kabu_study import store_sample, tables
from trading_system.research import plan_e_sor as sor
from trading_system.research.plan_e_cash_first import execution as mixed_execution
from trading_system.research.plan_e_cash_first import store as mixed
from trading_system.research.plan_e_v2.books import BoardHold, event_book

OPEN = datetime.fromisoformat("2026-12-24T09:00:00+09:00")
DAY = OPEN.date().isoformat()


def tick(n, sign="0101", *, stamp=0, price=1000, qty=1000, event=OPEN):
    at = event + timedelta(seconds=n)
    time = (event + timedelta(seconds=stamp)).isoformat()
    board = dict(
        OpeningPrice=1000,
        OpeningPriceTime=event.isoformat(),
        CurrentPrice=price,
        CurrentPriceTime=max(event.isoformat(), time),
        Buy1=dict(Price=998, Qty=qty, Sign=sign, Time=time),
        Sell1=dict(Price=1002, Qty=1200, Sign=sign, Time=time),
    )
    return at, board, dict(sample_id=n, known_at=at.isoformat())


def split(event=OPEN):
    return [
        tick(3, "0107", price=1003, event=event),
        tick(4, stamp=1, price=999, event=event),
        tick(5, stamp=2, qty=5000, event=event),
    ]


def select(rows, event=OPEN):
    return event_book(rows, event, 1000, sor.QUOTE_POLICY, "OPEN", opening_sell=True)


def test_market_sell_locks_first_ordinary_book_and_retains_both_receipts():
    rows = split()
    at, _, raw, levels = select(rows)
    assert at == rows[1][0] and raw["sample_id"] == 4
    assert raw["preopen_snapshot"] == rows[0][2] and raw["preopen_count"] == 1
    assert raw["opening_sell_rule"] == "first_transition_v1"
    assert levels == [(998, 1000), (1002, 1200)]
    assert "preopen_snapshot" not in rows[1][2]


def test_immediate_ordinary_book_and_unchanged_price_transition():
    ordinary = tick(1, price=1002)
    assert select([ordinary])[2]["sample_id"] == 1
    direct = tick(1)
    direct[1].pop("CurrentPrice")
    direct[1].pop("CurrentPriceTime")
    assert select([direct])[2]["sample_id"] == 1
    with pytest.raises(BoardHold):
        select([tick(0.5, "0107"), direct])
    assert select([tick(0.5, "0107", stamp=-1), ordinary])[2]["preopen_count"] == 1


def test_original_contract_for_past_days_and_non_market_sells():
    prior = OPEN - timedelta(days=1)
    with pytest.raises(BoardHold):
        select(split(prior), prior)
    with pytest.raises(BoardHold):
        event_book(split(), OPEN, 1000, sor.QUOTE_POLICY, "OPEN")
    with pytest.raises(BoardHold):
        event_book(split(), OPEN, 1000, sor.QUOTE_POLICY, "INTRADAY_STOP", opening_sell=True)


@pytest.mark.parametrize(
    "fault",
    [
        "missing_open",
        "changed_open",
        "changed_stamp",
        "missing_current",
        "future_trade",
        "mixed",
        "empty_preopen",
        "reverse_trade",
        "late_preopen",
        "wrong_day",
        "stale",
        "late_quote",
        "early_quote",
        "no_switch",
        "special",
        "unknown",
        "crossed",
        "zero",
        "absent",
        "out_of_order",
    ],
)
def test_no_rescue_from_a_later_book(fault):
    rows = split()
    first, second = (r[1] for r in rows[:2])
    if fault == "missing_open":
        first.pop("OpeningPrice")
    if fault == "changed_open":
        second["OpeningPrice"] = 999
    if fault == "changed_stamp":
        second["OpeningPriceTime"] = (OPEN + timedelta(seconds=1)).isoformat()
    if fault == "missing_current":
        first.pop("CurrentPrice")
    if fault == "future_trade":
        second["CurrentPriceTime"] = (OPEN + timedelta(seconds=5)).isoformat()
    if fault == "mixed":
        first["Buy1"]["Sign"] = "0101"
    if fault == "empty_preopen":
        del first["Buy1"]["Qty"]
    if fault == "reverse_trade":
        first["CurrentPriceTime"] = (OPEN + timedelta(seconds=2)).isoformat()
    if fault == "late_preopen":
        first["Sell1"]["Time"] = (OPEN + timedelta(seconds=1)).isoformat()
    if fault == "wrong_day":
        first["Buy1"]["Time"] = (OPEN - timedelta(days=1)).isoformat()
    if fault == "stale":
        rows[1] = tick(61)
    if fault == "late_quote":
        rows[1] = tick(4, stamp=4)
    if fault == "early_quote":
        rows[1] = tick(4, stamp=-1)
    if fault == "no_switch":
        rows = rows[:1]
    if fault == "special":
        second["Sell1"]["Sign"] = "0102"
    if fault == "unknown":
        second["Buy1"]["Sign"] = "0000"
    if fault == "crossed":
        second["Buy1"]["Price"] = 1005
    if fault == "zero":
        second["Buy1"]["Qty"] = 0
    if fault == "absent":
        del second["Buy1"]
    if fault == "out_of_order":
        rows[1] = tick(2)
    with pytest.raises(BoardHold):
        select(rows)


def run_exit(tmp_path, monkeypatch, rows, *, account=ACCOUNTS[0], gap=False, eligible=True):
    store, executor = account
    monkeypatch.setattr("test_plan_e_sor.DAY", DAY)
    seed_sor_eligibility(tmp_path, [DAY] if eligible else [])
    with closing(sqlite3.connect(tmp_path / sor.FOLDER / "research.sqlite")) as db:
        tables(db)
        for at, board, _ in rows:
            store_sample(
                db,
                dict(
                    code="7203",
                    operation="board",
                    http_status=200,
                    reason=None,
                    outcome="ok",
                    read_started_at=at.isoformat(),
                    read_completed_at=at.isoformat(),
                ),
                json.dumps(dict(board, Symbol="7203", Exchange=1)).encode(),
            )
    margin = account in ACCOUNTS[1:]
    position = dict(
        strategy="D",
        code="72030",
        entry_price=1000,
        entry_fee=0,
        shares=600,
        mark=1000,
        atr14=20,
        entry_date="2026-12-11",
        hold_days=1,
        sell_next_open=not gap,
        stop_price=1010 if gap else 940,
        paper_entry_exchange=9,
        trade_type="MARGIN_LONG" if margin else "SPOT",
    )
    return replay(
        tmp_path,
        store,
        executor,
        d=False,
        state_patch=dict(positions=[position], cash=5000000 if margin else 4400000),
    )


@pytest.mark.parametrize("account", [*ACCOUNTS, (mixed, mixed_execution)])
def test_paper_sale_reconciles_at_open_not_later_bid(tmp_path, monkeypatch, account):
    prior, (state, orders, _, flows, proof), cfg = run_exit(
        tmp_path, monkeypatch, split(), account=account
    )
    assert len(orders) == 1 and not state["positions"]
    order = orders[0]
    assert order["front_order_type"] == 13 and order["paper_only"]
    assert order["exec_price"] == 1000 and order["board_quote_price"] == 998
    assert order["filled_qty"] == 600 and order["commission_yen"] == 0
    assert order["known_at"] == split()[1][0].isoformat()
    [fill] = [p for p in proof if p.get("opening_sell_rule")]
    assert fill["preopen_snapshot"]["sample_id"] == 1 and fill["sample_id"] == 2
    assert fill["opening_known_at"] == split()[0][0].isoformat()
    assert fill["known_at"] == order["known_at"] and fill["event_at"] == OPEN.isoformat()
    assert fill["sha256"] != fill["preopen_snapshot"]["sha256"]
    assert prior["positions"][0]["shares"] == 600
    account[0].reconcile(DAY, prior, state, orders, flows, cfg)


def test_changed_last_trade_still_uses_first_thin_bid(tmp_path, monkeypatch):
    rows = [
        tick(1, "0107", stamp=-1),
        tick(2, "0107", stamp=-1, price=999),
        tick(3, price=999, qty=200),
        tick(4, qty=900),
    ]
    prior, (state, orders, _, _, proof), _ = run_exit(tmp_path, monkeypatch, rows)
    assert state["cash"] == prior["cash"] and state["positions"][0]["sell_next_open"]
    assert orders[0]["reason"] == "exit_depth_insufficient"
    assert orders[0]["board_quote_qty"] == 200 and orders[0]["filled_qty"] == 0
    assert any(p.get("sample_id") == 3 and p.get("preopen_count") == 2 for p in proof)


@pytest.mark.parametrize("options", [dict(gap=True), dict(eligible=False)])
def test_no_bypass_of_gap_stop_or_eligibility(tmp_path, monkeypatch, options):
    _, (state, orders, *_), _ = run_exit(tmp_path, monkeypatch, split(), **options)
    assert orders[0]["fill_status"] == "PENDING_BOARD" and orders[0]["filled_qty"] == 0
    assert state["positions"][0]["shares"] == 600


def test_thin_first_bid_explains_only_recorded_quantity():
    from trading_system.research.plan_e_v2.monitor import _display_messages

    alerts = [dict(code=k, message=k) for k in ("COST_INCOMPLETE", "EXECUTION_QUALITY")]
    order = dict(
        fill_status="PENDING_BOARD",
        side="SELL",
        session_type="OPEN",
        filled_qty=0,
        code="72030",
        strategy="D",
        order_qty=600,
        reason="exit_depth_insufficient",
        board_quote_qty=200,
    )
    position = dict(code="72030", strategy="D", shares=600, sell_next_open=True)
    close = dict(orders=[order], state=dict(positions=[position]))
    assert "200株、400株不足" in _display_messages(alerts, close)[0]
    for value in (None, -1, 600, True):
        order["board_quote_qty"] = value
        assert _display_messages(alerts, close) == [a["message"] for a in alerts]
