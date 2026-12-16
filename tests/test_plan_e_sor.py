"""Cutover, broker qualification and settlement through the real three account executors."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from test_plan_e_execution import bar, order

from trading_system.kabu_study import store_sample, tables
from trading_system.research import plan_e_sor as sor
from trading_system.research import plan_e_sor_capture as capture
from trading_system.research.plan_e_v2 import execution as cash_execution
from trading_system.research.plan_e_v2 import store as cash
from trading_system.research.plan_e_v3 import execution as credit_execution
from trading_system.research.plan_e_v3 import store as credit
from trading_system.research.plan_e_v3_cap980 import execution as cap_execution
from trading_system.research.plan_e_v3_cap980 import store as cap

DAY = "2026-12-14"
ROOT = Path(__file__).resolve().parents[1]


def at(t):
    return datetime.fromisoformat(f"{DAY}T{t}+09:00")


def metadata():
    return {
        "primaryexchange": {"Symbol": "7203", "PrimaryExchange": 1},
        "symbol": {
            "Symbol": "7203",
            "Exchange": 1,
            "TradingUnit": 100,
            "MarginBuy": True,
            "UpperLimit": 1300,
            "LowerLimit": 700,
            "PriceRangeGroup": "10000",
        },
        "regulations": {"Symbol": "7203", "RegulationsInfo": []},
    }


def seed_sor_eligibility(project, days):
    folder = project / sor.FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(folder / "research.sqlite")) as db:
        sor.schema(db)
        with db:
            for day in days:
                db.execute(
                    "INSERT INTO sor_checks VALUES(?,?,?)",
                    ("7203", day + "T08:45:00+09:00", json.dumps(metadata())),
                )


def board(clock, price, bid, ask):
    stamp = at(clock).isoformat()
    return dict(
        Symbol="7203",
        Exchange=1,
        OpeningPrice=1000,
        OpeningPriceTime=at("09:00:00").isoformat(),
        CurrentPrice=price,
        CurrentPriceTime=stamp,
        Buy1=dict(Price=bid, Qty=1000, Time=stamp, Sign="0101"),
        Sell1=dict(Price=ask, Qty=1000, Time=stamp, Sign="0101"),
    )


def archive(project, meta, *, known="08:50:00"):
    folder = project / sor.FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(folder / "research.sqlite")) as db:
        tables(db)
        sor.schema(db)
        for when in (known, "10:10:00", "15:15:00"):
            with db:
                db.execute(
                    "INSERT INTO sor_checks VALUES(?,?,?)",
                    ("7203", at(when).isoformat(), json.dumps(meta)),
                )
        for clock, price, bid, ask in (
            ("09:00:00", 1000, 999, 1002),
            ("10:20:00", 950, 948, 951),
            ("15:30:00", 1020, 1019, 1021),
        ):
            stamp = at(clock).isoformat()
            store_sample(
                db,
                dict(
                    code="7203",
                    operation="board",
                    http_status=200,
                    read_started_at=stamp,
                    read_completed_at=stamp,
                    reason=None,
                    outcome="ok",
                ),
                json.dumps(board(clock, price, bid, ask)).encode(),
            )


ACCOUNTS = [(cash, cash_execution), (credit, credit_execution), (cap, cap_execution)]


def replay(tmp_path, store, executor, *, low=980, state_patch=None, d=True, sells=()):
    cfg = store.config(ROOT)
    book, _ = store.roots(tmp_path)
    book.mkdir(parents=True, exist_ok=True)
    with closing(store.connect(book, cfg)) as db:
        prior = store.get_state(db)
    prior.update(last_mark="2026-12-11")
    if state_patch:
        prior.update(state_patch)
    dec = dict(
        target=DAY,
        signal=prior["last_mark"],
        gate={},
        d_orders=[order()] if d else [],
        v_orders=[],
        v_sell=list(sells),
        v_audit=[],
        trading_calendar=["2026-12-11", DAY, "2026-12-15", "2026-12-16", "2026-12-17"],
    )
    result = executor.settle(tmp_path, dec, prior, [bar(Low=low)], cfg)
    return prior, result, cfg


@pytest.mark.parametrize("store,executor", ACCOUNTS)
def test_sor_auction_and_stop_through_settlement(tmp_path, store, executor):
    archive(tmp_path, metadata())
    prior, (state, rows, _, flows, proof), cfg = replay(tmp_path, store, executor, low=950)
    assert [(r["requested_exchange"], r["front_order_type"], r["exec_price"]) for r in rows] == [
        (9, 21, 1000),
        (9, 30, 948),
    ]
    assert rows[0]["board_quote_price"] == 1002
    assert rows[1]["stop_trigger_price"] == 960
    assert all(r["paper_only"] and r["broker_checked_at"] for r in rows)
    assert [r["cash_margin"] for r in rows] == ([1, 1] if store is cash else [2, 3])
    assert [row["commission_yen"] for row in rows] == [0, 0]
    assert state["positions"] == []
    if store is not cash:
        assert rows[1]["interest_yen"] == 7
    assert proof[0]["model"] == sor.MODEL
    store.reconcile(DAY, prior, state, rows, flows, cfg)


@pytest.mark.parametrize(
    "mode", ["missing", "late", "different_symbol", "other_market", "restricted", "no_margin"]
)
def test_unverified_order_cannot_fill(tmp_path, mode):
    meta = metadata()
    if mode == "different_symbol":
        meta["regulations"]["Symbol"] = "6758"
    if mode == "other_market":
        meta["primaryexchange"]["PrimaryExchange"] = 3
    if mode == "restricted":
        meta["regulations"]["RegulationsInfo"] = [
            dict(
                Product=2,
                Exchange=9,
                Side="2",
                Level=2,
                LimitStartDay="2026/12/14 00:00",
                LimitEndDay="2026/12/15 00:00",
            )
        ]
    if mode == "no_margin":
        meta["symbol"]["MarginBuy"] = False
    if mode != "missing":
        archive(tmp_path, meta, known="09:00:01" if mode == "late" else "08:50:00")
    _, (state, rows, *_), _ = replay(tmp_path, credit, credit_execution)
    assert state["positions"] == [] and rows[0]["fill_status"] == "PENDING_BOARD"


def test_closing_auction_and_preopen_sale(tmp_path):
    archive(tmp_path, metadata())
    for session, kwargs, px, front in [
        ("OPEN", dict(sell_next_open=True), 1000, 13),
        ("CLOSE", dict(hold_days=7), 1020, 16),
    ]:
        p = dict(
            code="72030",
            strategy="D",
            shares=100,
            mark=1000,
            entry_price=1000,
            entry_fee=60,
            entry_date="2026-12-01",
            hold_days=3,
            atr14=20,
            stop_price=940,
        )
        p.update(kwargs)
        _, (_, rows, *_), _ = replay(
            tmp_path, cash, cash_execution, d=False, state_patch=dict(positions=[p], cash=4900000)
        )
        assert rows[0]["commission_yen"] == 0
        assert [(r["session_type"], r["front_order_type"], r["exec_price"]) for r in rows] == [
            (session, front, px)
        ]


def test_capture_uses_only_read_operations(tmp_path, monkeypatch):
    current = at("08:45:00")
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        key = request.url.path.split("/")[2]
        if key == "token":
            return httpx.Response(200, json={"ResultCode": 0, "Token": "simulationToken"})
        if key == "board":
            return httpx.Response(200, json=board("09:00:00", 1000, 999, 1002))
        return httpx.Response(200, json=metadata()[key])

    def pause(seconds):
        nonlocal current
        current += timedelta(seconds=seconds)

    monkeypatch.setattr(capture, "targets", lambda *_: (["7203"], True))
    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        closing(sqlite3.connect(":memory:")) as db,
    ):
        status, count = capture.collect(
            tmp_path,
            DAY,
            db,
            "example123",
            client=client,
            clock=lambda: current,
            stop=lambda: len(calls) >= 5,
            pause=pause,
        )
        assert count == 1 and status == "capture_ended"
        assert db.execute("select count(*) from sor_checks").fetchone() == (1,)
        assert db.execute("select count(*) from sor_responses").fetchone() == (3,)
    assert calls == [
        ("POST", "/kabusapi/token"),
        ("GET", "/kabusapi/primaryexchange/7203"),
        ("GET", "/kabusapi/symbol/7203@1"),
        ("GET", "/kabusapi/regulations/7203@1"),
        ("GET", "/kabusapi/board/7203@1"),
    ]
    assert not sor.active("2026-12-11") and sor.active(DAY)


def test_applicable_period_uses_time_of_day():
    rule = dict(
        Product=2,
        Side="2",
        Exchange=9,
        Level=2,
        LimitStartDay="2026/12/14 12:00",
        LimitEndDay="2026/12/14 14:00",
    )
    sor.applicable([rule], at("09:00:00"), "BUY", True)
    with pytest.raises(sor.BoardHold, match="broker_restriction"):
        sor.applicable([rule], at("13:00:00"), "BUY", True)
    sor.applicable([rule], at("15:30:00"), "BUY", True)


def test_sor_fee_requires_routing_and_broker_receipt():
    cfg = cash.config(ROOT)
    ordinary = dict(exec_price=1000, filled_qty=100)
    assert sor.expected_commission("2026-12-11", ordinary, cfg) == 60
    assert sor.expected_commission(DAY, ordinary, cfg) == 60
    row = dict(
        **ordinary,
        **sor.instruction("BUY", "OPEN", False),
        paper_only=True,
        broker_checked_at=at("08:55:00").isoformat(),
        event_at=at("09:00:00").isoformat(),
    )
    assert sor.expected_commission(DAY, row, cfg) == 0
    for mutation in [
        dict(broker_checked_at=None),
        dict(broker_checked_at=at("09:00:01").isoformat()),
        dict(requested_exchange=1),
        dict(routing_model=None),
        dict(paper_only=False),
    ]:
        with pytest.raises(ValueError, match="sor_fee_evidence"):
            sor.expected_commission(DAY, dict(row, **mutation), cfg)


def test_only_sor_sizing_can_use_exact_cash_for_a_lot():
    cfg = cash.config(ROOT)
    assert sor.order_config("2026-12-11", cfg) is cfg
    pricing = sor.order_config(DAY, cfg)
    assert pricing["fee_rate"] == pricing["fee_fixed"] == 0
    assert cfg["fee_rate"] > 0 and cfg["fee_fixed"] > 0
    state = dict(nav=5000000, cash=100000, positions=[])
    dec = dict(d_orders=[], v_orders=[dict(code="72030", limit_price=1000)])
    assert sor.preopen_caps(dec, state, cfg)["V", "72030"] == 100
    state["cash"] -= 1
    assert sor.preopen_caps(dec, state, cfg)["V", "72030"] == 0


def test_preopen_reservations_do_not_depend_on_fills():
    cfg = cash.config(ROOT)
    state = dict(nav=5000000, cash=150000, positions=[])
    decision = dict(
        d_orders=[order(), order("67580")], v_orders=[dict(code="67510", limit_price=1000)]
    )
    caps = sor.preopen_caps(decision, state, cfg)
    assert caps == {("D", "72030"): 100, ("D", "67580"): 0, ("V", "67510"): 0}


def test_three_accounts_share_deduplicated_targets(tmp_path):
    for store, codes in [(cash, ["72030", "67580"]), (credit, ["72030"]), (cap, ["99990"])]:
        root, _ = store.roots(tmp_path)
        target = root / "sessions" / DAY / "decision.json"
        target.parent.mkdir(parents=True)
        target.write_text(
            json.dumps(dict(config_hash=store.CONFIG_HASH, target=DAY, watch_codes=codes))
        )
    assert capture.targets(tmp_path, DAY) == (["6758", "7203", "9999"], True)
