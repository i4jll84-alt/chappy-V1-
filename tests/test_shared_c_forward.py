from datetime import datetime
from decimal import Decimal

import pandas as pd
import pytest

from trading_system.paper_market import session_fills
from trading_system.plan_forward import read, save
from trading_system.plan_holdings import positions
from trading_system.research import shared_c_forward as forward
from trading_system.research import shared_c_inputs, shared_c_orders

SIGNAL, TARGET = "2026-12-02", "2026-12-03"


def moment(hour):
    return datetime.fromisoformat(f"{TARGET}T{hour}:00+09:00")


def market_data():
    rows = [
        dict(
            Code=f"{n}0000",
            IsEligible=True,
            Close=600,
            Open=550,
            ATR14=10,
            RSI5=10,
            Turnover=550_000_000,
            Avg_Turnover20=600_000_000,
            Prev_Close=505,
            Prev_BB_Lower2=515,
            Volume=100,
            Prev_Avg_Vol5=75,
            Ret20=1 / n,
            SMA5=530,
            SMA20=510,
            SMA200=370,
            Prev_Avg_Turnover5=520_000_000,
            Sector33="10",
        )
        for n in range(1, 9)
    ]
    frame = pd.DataFrame(rows)
    today = pd.DataFrame(dict(Code=frame.Code, MarginLoan=0, StockLoan=10, Restriction=""))
    previous = today.copy()
    return frame, today, previous


def test_b_requires_each_balance_day_and_keeps_first_five():
    frame, today, previous = market_data()
    previous.loc[0, "StockLoan"] = 0  # Today is -10, so the difference condition alone passes.
    today.loc[1, "StockLoan"] = 0
    previous.loc[1, ["MarginLoan", "StockLoan"]] = [10, 0]
    today.loc[7, "Restriction"] = "制限"
    state = dict(nav=5_000_000, positions=[dict(strategy="B1-A", code="30000")])
    d, b = shared_c_orders.screen(frame, today, previous, state)
    assert [o["code"] for o in d] == list(frame.Code.iloc[:7])
    assert [(o["rank"], o["code"]) for o in b] == [
        (2, "40000"),
        (3, "50000"),
        (4, "60000"),
        (5, "70000"),
    ]
    assert d[0]["shares"] == 1300 and b[0]["shares"] == 200
    state["nav"] = 30_000_000
    dd, bb = shared_c_orders.screen(frame, today, previous, state)
    assert dd == d
    assert bb[0]["shares"] == 400


def setup_book(tmp_path):
    book = tmp_path / "data/plan-forward/accounts/C_SHARED"
    return book, forward.current(tmp_path, book, SIGNAL, moment("07:00"))


def test_freeze_is_immutable_and_watchlist_is_the_same(tmp_path, monkeypatch):
    book, previous = setup_book(tmp_path)
    refs = [
        dict(dataset="jsf", date=d, available_at=f"{d}T18:00:00+09:00")
        for d in (SIGNAL, "2026-12-01")
    ]

    def prepare(*args):
        assert args[-1] <= moment("08:15")
        return *market_data(), False, {"10000"}, refs

    monkeypatch.setattr(shared_c_inputs, "prepare", prepare)
    monkeypatch.setattr(forward, "_next", lambda *args: TARGET)
    cfg = dict(start=SIGNAL, capital=5_000_000)
    assert forward.advance(tmp_path, book, now=moment("07:00"), **cfg)["status"] == "waiting_inputs"
    snapshot = forward.advance(tmp_path, book, now=moment("08:01"), **cfg)
    doc = read(book / "sessions" / TARGET / "decision.json")
    assert doc["credit_ready"] and doc["jsf_sources"] == refs
    assert snapshot["picks"] == doc["picks"] and snapshot["candidate_count"] == 7
    assert all(o["strategy"] == "D5-2" for o in doc["picks"])
    assert forward.watch_codes(tmp_path, TARGET) == [f"{x}0000" for x in range(2, 9)]

    def unexpected(*args):
        pytest.fail("frozen decision recomputed")

    monkeypatch.setattr(shared_c_inputs, "prepare", unexpected)
    assert forward.advance(tmp_path, book, now=moment("10:00"), **cfg)["picks"] == snapshot["picks"]
    altered = dict(previous, account=dict(previous["account"], cash=2))
    with pytest.raises(ValueError, match="chain"):
        forward._decision(tmp_path, book, altered, TARGET, moment("10:00"), lambda: moment("10:00"))


def test_input_check_must_finish_before_deadline(tmp_path, monkeypatch):
    book, previous = setup_book(tmp_path)
    monkeypatch.setattr(shared_c_inputs, "prepare", lambda *args: (*market_data(), True, set(), []))
    doc, _ = forward._decision(
        tmp_path, book, previous, TARGET, moment("08:14"), lambda: moment("08:16")
    )
    assert doc["status"] == "missed_preopen" and not doc["picks"] and not doc["watch_codes"]


def test_missing_inputs_retry_then_late_call_records_no_buys(tmp_path, monkeypatch):
    book, previous = setup_book(tmp_path)

    def missing(*args):
        raise shared_c_inputs.InputUnavailable("JPX missing", [])

    monkeypatch.setattr(shared_c_inputs, "prepare", missing)
    doc, reason = forward._decision(
        tmp_path, book, previous, TARGET, moment("08:00"), lambda: moment("08:00")
    )
    assert doc is None and reason == "JPX missing"
    folder = book / "sessions" / TARGET
    assert read(folder / "input-status.json")["reason"] == reason
    assert not (folder / "decision.json").exists()
    doc, _ = forward._decision(
        tmp_path, book, previous, TARGET, moment("08:16"), lambda: moment("08:16")
    )
    assert doc["status"] == "missed_preopen" and not doc["picks"]


def test_holdings_and_market_monitor_show_shared_lots(tmp_path):
    held = dict(code="10000", shares=100, entry_price=1000, entry_fee=60, entry_date=SIGNAL)
    plan = dict(
        adapter="shared_c_forward",
        last_mark=SIGNAL,
        positions=[dict(held, strategy=s) for s in ("D5-2", "B1-A")],
    )
    rows = positions(tmp_path, "C_SHARED", plan)
    assert [r["note"] for r in rows] == ["B1-A", "D5-2"]
    assert all(r["acquisition_cost"] == Decimal("100060") for r in rows)
    book, _ = setup_book(tmp_path)
    fill = dict(code="10000", date=TARGET, shares=100, price=1000, paper_only=True)
    close = dict(
        account=dict(last_mark=TARGET),
        target=TARGET,
        recorded_at=moment("17:00").isoformat(),
        trades=[dict(fill, action=s) for s in ("BUY", "SELL")],
    )
    save(book / "sessions" / TARGET / "close.json", close)
    assert [x[1] for x in session_fills(tmp_path, "C_SHARED", TARGET, moment("18:00"))] == [
        "買い約定",
        "売り約定",
    ]
