"""Synthetic orders, balances and timestamped books only. No external services."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from test_plan_e_sor import ACCOUNTS, metadata, replay

from trading_system.kabu_study import store_sample, tables
from trading_system.research import plan_e_sor as sor
from trading_system.research import sor_exits
from trading_system.research.plan_e_cash_first import execution as mixed_execution
from trading_system.research.plan_e_cash_first import store as mixed
from trading_system.research.plan_e_v2 import monitor
from trading_system.research.plan_e_v2 import store as cash

DAY = "2026-12-25"
ACCTS = [*ACCOUNTS, (mixed, mixed_execution)]


def stamp(t):
    return datetime.fromisoformat(f"{DAY}T{t}+09:00")


def simulate(
    tmp_path,
    monkeypatch,
    *,
    account=ACCTS[0],
    credit=False,
    condition="normal",
    days=7,
    low=980,
    volume=200000,
    close_qty=3000,
    stop_qty=3000,
    corporate=False,
    trigger="10:20:00",
    hold=0,
    kind="D",
    gap=False,
    intent="08:15:00",
):
    store, executor = account
    original = executor.settle

    def with_intent(project, decision, *args, **kwargs):
        decision.update(prospective=True, recorded_at=stamp(intent).isoformat())
        return original(project, decision, *args, **kwargs)

    monkeypatch.setattr(executor, "settle", with_intent)
    monkeypatch.setattr("test_plan_e_sor.DAY", DAY)
    folder = tmp_path / sor.FOLDER
    folder.mkdir(parents=True)
    with closing(sqlite3.connect(folder / "research.sqlite")) as db, db:
        tables(db)
        sor.schema(db)
        for clock in ("08:55:00", "10:10:00", "12:20:00", "15:15:00"):
            meta = metadata()
            if condition == "restricted" and clock == "08:55:00":
                meta["regulations"]["RegulationsInfo"] = [
                    dict(
                        Product=0,
                        Side="1",
                        Level=2,
                        Exchange=1,
                        LimitStartDay="2026/12/25 08:30",
                        LimitEndDay="2026/12/25 09:05",
                    )
                ]
            if condition == "unknown" and clock == "08:55:00":
                continue
            db.execute(
                "INSERT INTO sor_checks VALUES(?,?,?)",
                ("7203", stamp(clock).isoformat(), json.dumps(meta)),
            )
        afternoon = condition == "expired"
        start = "12:30:00" if afternoon else "09:00:00"

        def save(clock, px, qty, sign="0101", delay=0.2):
            instant = stamp(clock)
            received = (instant + timedelta(seconds=delay)).isoformat()
            b = dict(
                Symbol="7203",
                Exchange=1,
                OpeningPrice=1000,
                OpeningPriceTime=stamp(start).isoformat(),
                CurrentPrice=px,
                CurrentPriceTime=instant.isoformat(),
                TradingVolume=volume,
                TradingVolumeTime=instant.isoformat(),
                Buy1=dict(Price=px - 1, Qty=qty, Sign=sign, Time=instant.isoformat()),
                Sell1=dict(Price=px + 1, Qty=2000, Sign=sign, Time=instant.isoformat()),
            )
            store_sample(
                db,
                dict(
                    code="7203",
                    operation="board",
                    http_status=200,
                    outcome="ok",
                    reason=None,
                    read_started_at=received,
                    read_completed_at=received,
                ),
                json.dumps(b).encode(),
            )

        save(start, 1000, 9000, "0107")
        save(start, 999, 100, "0102" if condition == "special" else "0101", 0.5)
        save(start, 999, 4000, "0101", 0.8)
        if not afternoon or trigger >= start:
            save(trigger, low, stop_qty)
        save("15:30:00", 1020, close_qty, delay=0)
    margin = credit or account in ACCOUNTS[1:] and kind == "D"
    position = dict(
        strategy=kind,
        code="72030",
        entry_price=1000,
        entry_fee=0,
        entry_date="2026-12-11",
        mark=1000,
        shares=700,
        hold_days=days,
        sell_next_open=not gap,
        sell_reason=None if gap else "target_next_open",
        atr14=20,
        stop_price=1010 if gap else 960,
        paper_entry_exchange=9,
        trade_type="MARGIN_LONG" if margin else "SPOT",
    )
    if corporate:
        position["corporate_exit_close"] = DAY
    if hold:
        position["paper_reserved_qty"] = hold
    old, (new, orders, _, flows, evidence), cfg = replay(
        tmp_path,
        store,
        executor,
        d=False,
        low=low,
        state_patch=dict(positions=[position], cash=5000000 if margin else 4300000),
    )
    store.reconcile(DAY, old, new, orders, flows, cfg)
    assert old["positions"][0]["shares"] == 700
    assert sum(o["filled_qty"] for o in orders) <= 700
    assert all(o["requested_exchange"] == 9 and o["paper_only"] for o in orders)
    return new, orders, evidence


@pytest.mark.parametrize("account,credit", [(x, False) for x in ACCTS] + [(ACCTS[-1], True)])
def test_first_ordinary_bid_is_evidence_not_auction_size(tmp_path, monkeypatch, account, credit):
    state, orders, proof = simulate(tmp_path, monkeypatch, account=account, credit=credit, low=950)
    (order,) = orders
    assert (order["front_order_type"], order["exec_price"], order["filled_qty"]) == (13, 1000, 700)
    assert order["board_quote_qty"] == 100 and order["commission_yen"] == 0
    assert not state["positions"]
    (fill,) = [r for r in proof if r.get("opening_sell_rule")]
    assert fill["opening_sell_rule"] == "tse_open_auction_v2"
    assert fill["first_cumulative_volume"] == 200000 and fill["preopen_count"] == 1
    assert fill["displayed_depth_remaining"] is None
    if credit or account in ACCOUNTS[1:]:
        assert order["cash_margin"] == 3 and order["interest_yen"] > 0


@pytest.mark.parametrize("account", ACCTS)
@pytest.mark.parametrize("low,last,px", [(950, 30, 949), (980, 16, 1020)])
def test_confirmed_no_submission_releases_only_once(tmp_path, monkeypatch, account, low, last, px):
    state, orders, _ = simulate(
        tmp_path, monkeypatch, condition="restricted", account=account, low=low
    )
    first, second = orders
    assert first["fill_status"] == "PAPER_NOT_SENT" and first["filled_qty"] == 0
    assert (second["front_order_type"], second["filled_qty"], second["exec_price"]) == (
        last,
        700,
        px,
    )
    assert not state["positions"] and second["order_id"] != first["order_id"]


@pytest.mark.parametrize(
    "args",
    [
        dict(condition="special"),
        dict(condition="unknown"),
        dict(volume=None),
        dict(volume=600),
        dict(hold=100),
        dict(volume=0),
    ],
)
def test_unknown_or_oversized_cannot_be_retried(tmp_path, monkeypatch, args):
    state, orders, _ = simulate(tmp_path, monkeypatch, low=950, **args)
    assert len(orders) == 1 and orders[0]["fill_status"] == "PENDING_BOARD"
    assert state["positions"][0]["shares"] == 700 and state["positions"][0]["hold_days"] == 8


def test_expired_morning_may_only_use_afternoon_stop(tmp_path, monkeypatch):
    state, orders, _ = simulate(
        tmp_path, monkeypatch, condition="expired", trigger="12:35:00", low=950
    )
    assert [r["fill_status"] for r in orders] == ["PAPER_EXPIRED", "FILLED"]
    assert orders[1]["front_order_type"] == 30 and not state["positions"]


def test_stop_hold_blocks_second_close(tmp_path, monkeypatch):
    state, orders, _ = simulate(
        tmp_path, monkeypatch, condition="restricted", low=950, stop_qty=100
    )
    assert [r["front_order_type"] for r in orders] == [13, 30]
    assert state["positions"][0]["shares"] == 700 and orders[-1]["fill_status"] == "PENDING_BOARD"


def test_deferred_open_keeps_intent_before_deadline(tmp_path, monkeypatch):
    state, orders, _ = simulate(tmp_path, monkeypatch, condition="restricted", days=3)
    assert len(orders) == 1 and state["positions"][0]["sell_next_open"]


def test_corporate_close_survives_prior_expiry(tmp_path, monkeypatch):
    state, orders, _ = simulate(
        tmp_path, monkeypatch, condition="expired", kind="V", days=3, corporate=True
    )
    assert [o["front_order_type"] for o in orders] == [13, 16]
    assert not state["positions"]


def test_gap_stop_cannot_use_auction_rule(tmp_path, monkeypatch):
    state, orders, _ = simulate(tmp_path, monkeypatch, gap=True)
    assert len(orders) == 1 and orders[0]["front_order_type"] == 30
    assert orders[0]["filled_qty"] == 0 and state["positions"]


def test_timed_close_requires_own_book(tmp_path, monkeypatch):
    state, orders, _ = simulate(tmp_path, monkeypatch, condition="restricted", close_qty=100)
    assert [o["front_order_type"] for o in orders] == [13, 16]
    assert orders[1]["reason"] == "exit_depth_insufficient" and state["positions"]


@pytest.mark.parametrize("time", ["09:00:00", "10:00:00"])
def test_no_retroactive_open(tmp_path, monkeypatch, time):
    _, orders, _ = simulate(tmp_path, monkeypatch, intent=time)
    assert len(orders) == 1 and orders[0]["reason"] == "opening_instruction_unverified"


def test_prior_fill_or_hold_cannot_be_retried(tmp_path, monkeypatch):
    _, rows, _ = simulate(tmp_path, monkeypatch, condition="restricted")
    first, second = rows
    for status in ["PENDING_BOARD", "DEFERRED_STOP_LOW"]:
        with pytest.raises(ValueError, match="unreconciled_sell_retry"):
            cash.validate_orders(DAY, [dict(first, fill_status=status), second])
    with pytest.raises(ValueError, match="unreconciled_sell_retry"):
        cash.validate_orders(DAY, [dict(second, session_type="OPEN", order_id="other"), second])
    with pytest.raises(ValueError, match="unreconciled_sell_retry"):
        cash.validate_orders(DAY, [first, dict(second, event_at=first["known_at"])])
    with pytest.raises(ValueError, match="invalid_paper_release"):
        cash.validate_orders(DAY, [dict(first, broker_checked_at=None), second])
    with pytest.raises(ValueError, match="unreconciled_sell_retry"):
        cash.validate_orders(DAY, [first, dict(second, order_qty=800, filled_qty=800)])


def test_reservations_and_volume_across_sleeves():
    proof = dict(opening_sell_rule=sor_exits.RULE, first_cumulative_volume=1000)
    used = {}
    assert sor_exits.reserve_opening(proof, "12340", 700, used)
    with pytest.raises(sor_exits.BoardHold, match="volume_insufficient"):
        sor_exits.reserve_opening(proof, "12340", 400, used)
    assert sor_exits.reserve_opening(proof, "12340", 300, used)
    for held in (-1, True, 100, None, 900):
        with pytest.raises(sor_exits.BoardHold, match="quantity_unavailable"):
            sor_exits.check_available(dict(shares=700, paper_reserved_qty=held), 700)


def test_closing_print_does_not_create_a_second_stop():
    at = stamp("15:30:00")
    tick = at, dict(CurrentPrice=950, CurrentPriceTime=at.isoformat()), {}
    assert sor_exits.next_exit(
        DAY, [tick], low=950, close=950, stop=960, deadline="time_exit", after=stamp("09:00:00")
    ) == (at, 950, "CLOSE", "time_exit")
    with pytest.raises(sor_exits.BoardHold, match="stop_execution_unresolved"):
        sor_exits.next_exit(
            DAY, [tick], low=950, close=950, stop=960, deadline="time_exit", after=at
        )


def test_overdue_and_streak_preserve_prior_warnings(tmp_path, monkeypatch):
    state, orders, _ = simulate(tmp_path, monkeypatch, condition="unknown")
    cfg = cash.config(Path(__file__).resolve().parents[1])
    with closing(sqlite3.connect(":memory:")) as db:
        for table in ("closes", "decisions", "reviews"):
            db.execute(f"CREATE TABLE {table}(day TEXT PRIMARY KEY,body TEXT NOT NULL)")
        db.execute("CREATE TABLE resumes(id INTEGER PRIMARY KEY,body TEXT NOT NULL)")
        for day in ["2026-12-24", DAY]:
            db.execute(
                "INSERT INTO closes VALUES(?,?)",
                (day, json.dumps(dict(state=state, orders=orders))),
            )
        status = monitor.export(db, tmp_path, cfg)
        assert {"EXIT_OVERDUE", "EXIT_CARRY", "COST_INCOMPLETE", "EXECUTION_QUALITY"} <= {
            a["code"] for a in status["active_alerts"]
        }
        assert any("2営業日連続" in m for m in status["messages"])
        assert any("保有期限到達" in m for m in status["messages"])
        db.execute("INSERT INTO decisions VALUES('2026-12-28','{}')")
        waiting = monitor.export(db, tmp_path, cfg)
        assert any("保有期限到達" in m for m in waiting["messages"])
        state["positions"][0]["hold_days"] = 9
        db.execute(
            "INSERT INTO closes VALUES('2026-12-28',?)",
            (json.dumps(dict(state=state, orders=orders)),),
        )
        assert any("保有期限超過" in m for m in monitor.export(db, tmp_path, cfg)["messages"])
        db.execute(
            "INSERT INTO closes VALUES('2026-12-29',?)",
            (json.dumps(dict(state=dict(positions=[]), orders=[])),),
        )
        assert not any(
            a["code"].startswith("EXIT_")
            for a in monitor.export(db, tmp_path, cfg)["active_alerts"]
        )


def test_replay_rejects_changed_evidence(tmp_path, monkeypatch):
    _, orders, proof = simulate(tmp_path, monkeypatch)
    decision = dict(prospective=True, recorded_at=stamp("08:15:00").isoformat())
    sor_exits.validate_proofs(DAY, decision, orders, proof)
    (witness,) = [p for p in proof if p.get("opening_sell_rule")]
    witness["first_cumulative_volume"] = 500
    with pytest.raises(ValueError, match="volume_insufficient"):
        sor_exits.validate_proofs(DAY, decision, orders, proof)
    with pytest.raises(ValueError, match="auction_evidence_missing"):
        sor_exits.validate_proofs(DAY, decision, orders, [])
