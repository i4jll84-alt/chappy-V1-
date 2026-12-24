"""End-to-end credit ledger replay through the production read-only report adapter."""

import json
from datetime import datetime
from pathlib import Path

import pytest
from test_plan_e_sor import seed_sor_eligibility

from trading_system.research import forward_report_data
from trading_system.research.plan_e_v3 import accounting, execution, report, store

DAY, END = "2026-12-18", "2026-12-21"
NOW = datetime.fromisoformat(END + "T23:00:00+09:00")


def quote(day, opening, bid, ask):
    event = day + "T09:00:00+09:00"
    known = datetime.fromisoformat(day + "T09:00:01+09:00")
    return (
        known,
        dict(
            _rss_non_special=True,
            OpeningPrice=opening,
            OpeningPriceTime=event,
            TradingVolume=100000,
            TradingVolumeTime=event,
            Buy1=dict(Price=bid, Qty=10000, Time=known.isoformat(), Sign="0101"),
            Sell1=dict(Price=ask, Qty=10000, Time=known.isoformat(), Sign="0101"),
        ),
        dict(sample_id=day, known_at=known.isoformat(), sha256="synthetic-test-book"),
    )


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    source = Path(__file__).resolve().parents[1] / "config/plan-e-v3.json"
    (config / source.name).write_bytes(source.read_bytes())
    (config / "forward-plans.json").write_text(json.dumps(dict(plans=[])), encoding="utf-8")
    cfg = store.config(tmp_path)
    boards = {DAY: [quote(DAY, 1000, 999, 1000)], END: [quote(END, 1200, 1200, 1201)]}
    seed_sor_eligibility(tmp_path, [DAY, END])
    monkeypatch.setattr(execution.sor, "snapshots", lambda _, day, code, **kw: boards[day])
    db = store.connect(store.roots(tmp_path)[0], cfg)
    closes = {}
    try:
        for day, opening, low, close in [(DAY, 1000, 980, 1100), (END, 1200, 880, 900)]:
            old = store.get_state(db)
            decision = dict(
                target=day,
                signal=old["last_mark"],
                config_hash=store.CONFIG_HASH,
                cutoff=day + "T08:15:00+09:00",
                recorded_at=day + "T08:15:01+09:00",
                prospective=True,
                gate={},
                v_sell=[],
                v_audit=[],
                d_capital=2_000_000,
                v_capital=1_520_000,
                d_orders=[
                    dict(code="72030", limit_price=1010, shares=100, atr14=20, reserve=101100)
                ]
                if day == DAY
                else [],
                v_orders=[dict(code="72030", limit_price=1010)] if day == DAY else [],
            )
            bars = [dict(Code="72030", Open=opening, Low=low, Close=close, Factor=1)]
            state, orders, v_audit, flows, evidence = execution.settle(
                tmp_path, decision, old, bars, cfg
            )
            audit = accounting.reconcile(day, old, state, orders, flows, cfg)
            packet = dict(
                config_hash=store.CONFIG_HASH,
                orders=orders,
                state=state,
                recorded_at=day + "T22:00:00+09:00",
                evidence=evidence,
                refs=[],
                audit=audit,
                v_audit=v_audit,
                flows=flows,
            )
            with db:
                db.execute("INSERT INTO decisions VALUES(?,?)", (day, store.encoded(decision)))
                db.execute("INSERT INTO closes VALUES(?,?)", (day, store.encoded(packet)))
                store.write_state(db, state)
            closes[day] = packet
        plan = report.selection(forward_report_data._Reader(tmp_path, NOW), END)
        yield tmp_path, db, plan, closes
    finally:
        db.close()


def read_account(project, plan, day):
    return report.account(
        forward_report_data._Reader(project, NOW), plan, day, [DAY] if day == DAY else [DAY, END]
    )


def test_two_day_credit_report_recomputes_fees_interest_and_maintenance(ledger):
    project, _, plan, closes = ledger
    first, closed, fees, _ = read_account(project, plan, DAY)
    assert closed == []
    assert first["cash"] == 4_900_000
    assert first["nav"] == 5_019_993
    assert first["realized"] == 0
    assert first["unrealized"] == 19_993
    assert first["margin_notional"] == 100_000
    assert first["total_accrued_interest"] == 7
    assert first["maint_ratio"] == pytest.approx(4_997_993 / 100_000)
    assert sum(f["fee"] for f in fees) == 0  # SOR applies to both sleeves.
    d_entry = closes[DAY]["orders"][0]
    assert d_entry["trade_type"] == "MARGIN_LONG"
    assert d_entry["cash_effect_yen"] == 0
    assert d_entry["deferred_entry_fee_yen"] == 0

    last, closed, fees, _ = read_account(project, plan, END)
    assert len(closed) == 1 and closed[0]["strategy"] == "D"
    assert closed[0]["interest"] == 30  # Friday 7 + Saturday through Monday 23.
    assert closed[0]["fees"] == 0
    assert closed[0]["net"] == 19_970
    assert last["cash"] == 4_919_970
    assert last["nav"] == 5_009_970
    assert last["realized"] == 19_970
    assert last["unrealized"] == -10_000
    assert last["margin_notional"] == 0
    assert last["maint_ratio"] is None
    assert last["total_accrued_interest"] == 0
    assert sum(f["fee"] for f in fees) == 0
    assert [(p["strategy"], p["trade_type"]) for p in last["positions"]] == [("V", "SPOT")]


@pytest.mark.parametrize("fault", ["accrual", "exit_interest", "maintenance", "funding", "sor_fee"])
def test_report_independently_rejects_corrupted_credit_journal(ledger, fault):
    project, db, plan, closes = ledger
    day = END if fault == "exit_interest" else DAY
    packet = closes[day]
    if fault == "accrual":
        packet["state"]["positions"][0]["accrued_interest"] += 1
    elif fault == "exit_interest":
        packet["orders"][0]["interest_yen"] += 1
    elif fault == "sor_fee":
        packet["orders"][0]["commission_yen"] = 60
    elif fault == "maintenance":
        packet["audit"]["maint_ratio"] += 1
    else:
        packet["state"]["positions"][0]["trade_type"] = "SPOT"
    with db:
        db.execute("UPDATE closes SET body=? WHERE day=?", (store.encoded(packet), day))
    with pytest.raises(forward_report_data.ReportInputError):
        read_account(project, plan, END)
