from copy import deepcopy
from datetime import datetime

import pytest

from trading_system.research.plan_e_v3 import accounting, execution

DAY, SIGNAL = "2026-12-08", "2026-12-07"
CFG = dict(
    capital=5_000_000,
    d_weight=0.4,
    v_weight=0.8,
    lot=100,
    board_quote_policy="observed_non_special",
    quote_max_age_seconds=60,
    fee_fixed=10,
    fee_rate=0.0005,
    d=dict(
        position_cap=800_000,
        risk_cap=55_000,
        headwind_factor=0.0,
        stop_atr=2,
        target_atr=2,
        max_days=8,
    ),
    v=dict(slots=15),
    risk=dict(yellow_pct=-15, red_pct=-20),
    margin=dict(
        annual_interest_rate=0.028,
        day_count_basis=365,
        collateral_haircut=0.8,
        min_maint_ratio_for_new_entry=1.0,
    ),
)


def at(clock):
    return datetime.fromisoformat(f"{DAY}T{clock}+09:00")


def quote(
    clock="09:00:00",
    opening=1000,
    bid=999,
    ask=1000,
    qty=10_000,
    event_clock="09:00:00",
    current=None,
    low=None,
):
    known = at(clock)
    board = dict(
        _rss_non_special=True,
        OpeningPrice=opening,
        OpeningPriceTime=at(event_clock).isoformat(),
        Buy1=dict(Price=bid, Qty=qty, Time=known.isoformat()),
        Sell1=dict(Price=ask, Qty=qty, Time=known.isoformat()),
    )
    if current is not None:
        board.update(CurrentPrice=current, CurrentPriceTime=known.isoformat())
    if low is not None:
        board.update(LowPrice=low, LowPriceTime=known.isoformat())
    return (
        known,
        board,
        dict(sample_id=clock, known_at=known.isoformat(), sha256="retained-raw"),
    )


def bar(code="72030", **kw):
    return dict(dict(Code=code, Open=1000, High=1030, Low=980, Close=1020, Factor=1), **kw)


def order(code="72030", **kw):
    return dict(dict(code=code, limit_price=1010, shares=100, atr14=20, reserve=101100), **kw)


def position(strategy="D", code="72030", **kw):
    return dict(
        dict(
            strategy=strategy,
            code=code,
            shares=100,
            mark=1000,
            entry_price=1000,
            stop_price=960,
            atr14=20,
            hold_days=2,
            entry_date=SIGNAL,
            sell_next_open=False,
            trade_type=accounting.trade_type(strategy),
            accrued_interest=7 if strategy == "D" else 0,
            interest_last_calc_date=SIGNAL if strategy == "D" else None,
            entry_fee=60,
        ),
        **kw,
    )


@pytest.fixture
def replay(monkeypatch):
    source = {}
    monkeypatch.setattr(execution.shared.rss, "quote_policy", lambda _: "observed_non_special")
    monkeypatch.setattr(
        execution.shared.rss,
        "snapshots",
        lambda _, day, code, **kw: source.get(code, []),
    )
    return source


def settle(
    replay,
    positions=None,
    d=None,
    v=None,
    sell=None,
    bars=None,
    cash=5_000_000,
    state_kw=None,
    decision_kw=None,
):
    positions = positions or []
    state = dict(
        cash=cash,
        nav=accounting.metrics(dict(cash=cash, positions=positions), CFG)["nav"],
        peak=5_000_000,
        halt_ref_peak=5_000_000,
        halt_active=False,
        risk_state="GREEN",
        last_mark=SIGNAL,
        positions=positions,
    )
    state.update(state_kw or {})
    decision = dict(
        signal=SIGNAL,
        target=DAY,
        d_orders=d or [],
        v_orders=v or [],
        v_sell=sell or [],
        gate={},
        v_capital=4_000_000,
        d_capital=2_000_000,
    )
    decision.update(decision_kw or {})
    before = deepcopy((state, decision))
    result = execution.settle(None, decision, state, bars or [bar()], CFG)
    accounting.reconcile(DAY, state, result[0], result[1], result[3], CFG)
    assert (state, decision) == before
    return result


def test_margin_entry_keeps_cash_defers_fee_and_accrues_interest(replay):
    replay["72030"] = [quote(ask=1001)]
    result, logs, _, flow, _ = settle(replay, d=[order()])
    assert result["cash"] == 5_000_000
    assert result["positions"][0]["accrued_interest"] == 7
    assert result["nav"] == 5_000_000 + 1900 - 7
    assert flow["d_buy_used_cash"] == 0
    assert logs[0]["cash_effect_yen"] == 0
    assert logs[0]["deferred_entry_fee_yen"] == pytest.approx(60.05)


def test_exit_charges_both_fees_and_cumulative_interest_once(replay):
    replay["72030"] = [quote(bid=1010, ask=1011)]
    p = position(entry_date="2026-12-04", accrued_interest=30, sell_next_open=True)
    result, logs, _, flow, _ = settle(replay, positions=[p])
    assert logs[0]["interest_yen"] == 37
    assert result["cash"] == 5_000_000 + 1000 - 60 - 60.5 - 37
    assert result["nav"] == result["cash"]
    assert flow["margin_interest_paid"] == 37
    assert result["maintenance_ratio"] is None


def test_interest_weekend_cumulative_rounding_and_entry_day():
    p = position(entry_date="2026-12-04", interest_last_calc_date=None, accrued_interest=0)
    assert accounting.interest(p, "2026-12-04", CFG) == 7
    p.update(accrued_interest=7, interest_last_calc_date="2026-12-04")
    assert accounting.interest(p, "2026-12-07", CFG) == 30
    p.update(accrued_interest=30, interest_last_calc_date="2026-12-07")
    assert accounting.interest(p, "2026-12-08", CFG) == 37


def test_headwind_blocks_new_d_but_retains_existing_exits(replay):
    replay["72030"] = [quote()]
    replay["83060"] = [quote()]
    result, logs, *_ = settle(
        replay,
        positions=[position(sell_next_open=True)],
        d=[order("83060")],
        bars=[bar(), bar("83060")],
        decision_kw={"gate": {"regime_headwind": True}},
    )
    assert not result["positions"]
    assert [r["side"] for r in logs] == ["SELL"]


def test_open_spot_sale_cash_never_funds_same_day_purchase(replay):
    replay["72030"] = [quote()]
    replay["83060"] = [quote()]
    result, logs, *_ = settle(
        replay,
        positions=[position("V", shares=10000)],
        v=[dict(code="83060", limit_price=1010)],
        sell=["72030"],
        bars=[bar(), bar("83060")],
        cash=0,
    )
    assert logs[0]["side"] == "SELL"
    assert not any(r["side"] == "BUY" and r["filled_qty"] for r in logs)
    assert result["cash"] > 0


def test_stale_board_preserves_position_and_accrues(replay):
    replay["72030"] = [quote(clock="09:02:00")]
    result, logs, *_ = settle(replay, positions=[position(sell_next_open=True)])
    assert logs[0]["fill_status"] == "PENDING_BOARD"
    assert result["positions"][0]["shares"] == 100
    assert result["positions"][0]["accrued_interest"] == 14


def test_prior_maintenance_below_one_blocks_new_margin(replay):
    replay["72030"] = [quote()]
    result, logs, *_ = settle(
        replay,
        positions=[position("D", "83060", shares=5000)],
        d=[order()],
        bars=[bar(), bar("83060")],
        cash=1_000_000,
    )
    assert not logs
    assert len(result["positions"]) == 1


def test_projected_maintenance_includes_entry_day_interest(replay):
    replay["72030"] = [quote()]
    result, logs, *_ = settle(
        replay,
        d=[order()],
        cash=101_000,
        state_kw={"nav": 5_000_000},
        decision_kw={"d_capital": 2_000_000},
    )
    assert logs[0]["filled_qty"] == 0
    assert not result["positions"]


def test_six_month_deadline_uses_last_documented_session():
    p = position(entry_date="2026-06-08")
    assert accounting.maturity(p).isoformat() == "2026-12-08"
    dates = ["2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09"]
    assert not accounting.maturity_due(p, "2026-12-04", dates)
    assert accounting.maturity_due(p, "2026-12-07", dates)
    assert accounting.maturity_due(p, "2026-12-08", [])


def test_metrics_haircut_losses_interest_and_no_credit_null():
    assert accounting.metrics(dict(cash=10, positions=[]), CFG)["maintenance_ratio"] is None
    state = dict(
        cash=1_000_000,
        positions=[position("V", shares=1000), position(mark=900, accrued_interest=10)],
    )
    m = accounting.metrics(state, CFG)
    assert m["nav"] == 1_989_990
    assert m["collateral_value"] == 1_789_990
    assert m["maintenance_ratio"] == 17.8999


@pytest.mark.parametrize("nav,status", [(4_250_000, "YELLOW_INSPECT"), (4_000_000, "RED_HALT_NEW")])
def test_drawdown_boundaries_and_halt_persists(nav, status):
    old = dict(
        cash=nav,
        nav=nav,
        peak=5_000_000,
        halt_ref_peak=5_000_000,
        halt_active=False,
        positions=[],
        last_mark=SIGNAL,
    )
    new = deepcopy(old)
    flows = dict(
        open_cash_before_buy=nav, d_buy_used_cash=0, v_buy_used_cash=0, intraday_close_sell_cash=0
    )
    accounting.reconcile(DAY, old, new, [], flows, CFG)
    assert new["risk_state"] == status
    if status == "RED_HALT_NEW":
        recovered = dict(new, cash=5_000_000, nav=5_000_000)
        flows["open_cash_before_buy"] = 5_000_000
        recovered_new = deepcopy(recovered)
        accounting.reconcile(DAY, recovered, recovered_new, [], flows, CFG)
        assert recovered_new["halt_active"]


def test_same_day_d_v_share_quote_depth_and_d_priority(replay):
    replay["72030"] = [quote(qty=200)]
    result, logs, *_ = settle(replay, d=[order()], v=[dict(code="72030", limit_price=1030)])
    assert [(p["strategy"], p["shares"], p["trade_type"]) for p in result["positions"]] == [
        ("D", 100, "MARGIN_LONG"),
        ("V", 100, "SPOT"),
    ]
    assert [r["filled_qty"] for r in logs] == [100, 100]
    assert result["cash"] == 5_000_000 - 100000 - 60


def test_headwind_preserves_existing_d_without_new_entry(replay):
    result, logs, *_ = settle(
        replay,
        positions=[position()],
        d=[order("83060")],
        bars=[bar(), bar("83060")],
        decision_kw={"gate": {"regime_headwind": True}},
    )
    assert not logs
    assert result["positions"][0]["shares"] == 100


def test_reconciliation_rejects_interest_and_cash_double_charge(replay):
    replay["72030"] = [quote()]
    result, logs, _, flows, _ = settle(replay, d=[order()])
    old = dict(
        cash=5_000_000,
        nav=5_000_000,
        peak=5_000_000,
        halt_ref_peak=5_000_000,
        halt_active=False,
        positions=[],
        last_mark=SIGNAL,
    )
    result["cash"] -= 7
    with pytest.raises(ValueError, match="reconciliation_cash"):
        accounting.reconcile(DAY, old, result, logs, flows, CFG)


def test_maturity_incomplete_calendar_does_not_force_month_start():
    p = position(entry_date="2026-06-28")
    assert not accounting.maturity_due(p, "2026-12-01", ["2026-12-01"])
    assert accounting.maturity_due(p, "2026-12-25", ["2026-12-25"])


def test_positive_margin_pnl_counts_in_collateral_but_not_gross_principal():
    state = dict(cash=100_000, positions=[position(mark=1100, accrued_interest=0)])
    m = accounting.metrics(state, CFG)
    assert m["collateral_value"] == 110_000
    assert m["maint_ratio"] == 1.1
    assert m["gross_leverage"] == 100_000 / 110_000


def test_exit_can_realize_negative_cash_and_blocks_new_spot(replay):
    replay["72030"] = [quote(bid=500, ask=501, opening=500)]
    replay["83060"] = [quote()]
    result, logs, *_ = settle(
        replay,
        positions=[position(sell_next_open=True)],
        cash=10,
        v=[dict(code="83060", limit_price=1010)],
        bars=[bar(Open=500, Low=490, Close=500), bar("83060")],
    )
    assert logs[0]["filled_qty"] == 100
    assert result["cash"] < 0
    assert not any(r["side"] == "BUY" and r["filled_qty"] for r in logs)
    assert result["halt_active"]


def test_same_day_margin_exit_entry_uses_released_notional_not_sale_cash(replay):
    replay["72030"] = [quote()]
    replay["83060"] = [quote()]
    result, logs, *_ = settle(
        replay,
        positions=[position(sell_next_open=True)],
        d=[order("83060")],
        bars=[bar(), bar("83060")],
    )
    assert [(r["side"], r["filled_qty"]) for r in logs] == [("SELL", 100), ("BUY", 100)]
    assert result["positions"][0]["code"] == "83060"


def test_existing_trade_type_cannot_be_reinterpreted(replay):
    with pytest.raises(execution.PlanEReview, match="position_trade_type"):
        settle(replay, positions=[position(trade_type="SPOT")])


@pytest.mark.parametrize(
    "field,value,error",
    [
        ("entry_date", "2026-12-07", "entry_date"),
        ("entry_fee", 99, "entry_fee"),
        ("accrued_interest", 8, "accrued_interest"),
    ],
)
def test_reconcile_rejects_mutated_lot_basis(replay, field, value, error):
    replay["72030"] = [quote()]
    result, logs, _, flows, _ = settle(replay, d=[order()])
    old = dict(
        cash=5_000_000,
        nav=5_000_000,
        peak=5_000_000,
        halt_ref_peak=5_000_000,
        halt_active=False,
        positions=[],
        last_mark=SIGNAL,
    )
    result["positions"][0][field] = value
    with pytest.raises(ValueError, match=error):
        accounting.reconcile(DAY, old, result, logs, flows, CFG)


def test_each_close_rounding_and_same_day_idempotent_interest():
    p = position(entry_date="2026-12-04", interest_last_calc_date=None, accrued_interest=0)
    p.update(
        accrued_interest=accounting.interest(p, "2026-12-04", CFG),
        interest_last_calc_date="2026-12-04",
    )
    assert accounting.interest(p, "2026-12-04", CFG) == 7
    p.update(
        accrued_interest=accounting.interest(p, "2026-12-07", CFG),
        interest_last_calc_date="2026-12-07",
    )
    p.update(
        accrued_interest=accounting.interest(p, "2026-12-08", CFG),
        interest_last_calc_date="2026-12-08",
    )
    assert p["accrued_interest"] == 37
    assert accounting.interest(p, "2026-12-08", CFG) == 37


@pytest.mark.parametrize(
    "headwind,d_shares,v_shares,cash,limit",
    [
        (False, 3000, 2900, 2_100_000, 1.2),
        (True, 1000, 900, 4_100_000, 0.4),
    ],
)
def test_new_spot_budget_respects_total_principal_gross_cap(
    replay, headwind, d_shares, v_shares, cash, limit
):
    replay["94320"] = [quote(opening=999, bid=998, ask=999)]
    held = [position("D", "72030", shares=d_shares), position("V", "83060", shares=v_shares)]
    result, orders, *_ = settle(
        replay,
        positions=held,
        cash=cash,
        v=[dict(code="94320", limit_price=999)],
        bars=[bar(Close=1000), bar("83060", Close=1000), bar("94320", Open=999, Close=999)],
        decision_kw={"gate": {"regime_headwind": headwind}},
    )
    assert orders[0]["filled_qty"] == 100
    gross = sum(
        p["shares"] * (p["entry_price"] if p["strategy"] == "D" else p["mark"])
        for p in result["positions"]
    )
    prior_nav = accounting.metrics(dict(cash=cash, positions=held), CFG)["nav"]
    assert gross <= prior_nav * limit


def test_second_close_interest_uses_prior_accrual_in_reconciliation():
    old = dict(
        cash=5_000_000,
        nav=4_999_993,
        peak=5_000_000,
        halt_ref_peak=5_000_000,
        halt_active=False,
        positions=[position()],
        last_mark=SIGNAL,
    )
    new = deepcopy(old)
    new["positions"][0].update(accrued_interest=14, interest_last_calc_date=DAY)
    new["nav"] = 4_999_986
    flows = dict(
        open_cash_before_buy=5_000_000,
        d_buy_used_cash=0,
        v_buy_used_cash=0,
        intraday_close_sell_cash=0,
    )
    accounting.reconcile(DAY, old, new, [], flows, CFG)
    new["positions"][0]["accrued_interest"] = 15
    with pytest.raises(ValueError, match="accrued_interest"):
        accounting.reconcile(DAY, old, new, [], flows, CFG)
