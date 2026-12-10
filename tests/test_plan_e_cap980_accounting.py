"""Cap account cash isolation, settlement timing and withdrawal-adjusted risk."""

import json
from copy import deepcopy
from pathlib import Path

import pytest
from test_plan_e_v3_execution import DAY, SIGNAL, bar, order, position, quote

from trading_system.research.plan_e_v3_cap980 import accounting, capital, execution

CFG = json.loads(
    (Path(__file__).resolve().parents[1] / "config/plan-e-v3-cap980.json").read_text(
        encoding="utf-8-sig"
    )
)
CAL = ["2027-02-26", "2027-03-01", "2027-03-02", "2027-03-03", "2027-03-04", "2027-03-05"]


def state(nav=5_000_000, cash=None, **kw):
    value = dict(
        cash=nav if cash is None else cash,
        nav=nav,
        peak=nav,
        halt_ref_peak=nav,
        halt_active=False,
        risk_state="NORMAL",
        positions=[],
        last_mark=SIGNAL,
        **capital.initial_fields(CFG),
    )
    value["dd_peak_equity"] = nav
    value.update(kw)
    if value["locked_withdrawal_cash"] and "withdrawal_reservations" not in kw:
        amount = value["locked_withdrawal_cash"]
        value["withdrawal_reservations"] = [
            dict(
                id="test-reserve",
                trade_date=CAL[1],
                eligible_date=CAL[3],
                amount=amount,
                remaining=amount,
            )
        ]
    return value


def close(day, old, cash=None, orders=None, calendar=CAL, plan=None):
    pre = deepcopy(old)
    pre["last_mark"] = day
    if cash is not None:
        pre["nav"] += cash - pre["cash"]
        pre["cash"] = cash
    return capital.apply_close(day, old, pre, orders or [], CFG, calendar, plan)


@pytest.mark.parametrize(
    "hwm,equity,expected,new_hwm",
    [
        (5_000_000, 5_400_000, 100_000, 5_300_000),
        (9_600_000, 10_000_000, 200_000, 9_800_000),
        (9_800_000, 10_200_000, 400_000, 9_800_000),
    ],
)
def test_quarter_reservation_is_economic_atomic_and_idempotent(hwm, equity, expected, new_hwm):
    old = state(equity, hwm_equity=hwm)
    new, audit = close(CAL[0], old)
    assert audit["new_withdrawal"] == expected
    assert new["cash"] == equity and new["nav"] == equity
    assert new["locked_withdrawal_cash"] == expected
    assert new["hwm_equity"] == new_hwm
    assert new["effective_equity"] <= 9_800_000
    replay, again = capital.reserve_quarter(CAL[0], CAL[1], new, CFG, CAL)
    assert replay == new and again["new_withdrawal"] == 0
    assert new["withdrawal_reservations"][0]["eligible_date"] == "2027-03-03"


def test_existing_lock_is_not_reserved_again_at_later_quarter():
    old = state(5_400_000, hwm_equity=5_300_000, locked_withdrawal_cash=100_000)
    new, audit = capital.reserve_quarter("2027-05-31", "2027-06-01", old, CFG, ["2027-06-01"])
    assert new["locked_withdrawal_cash"] == 100_000
    assert audit["new_withdrawal"] == 0


def test_cash_withdrawal_waits_until_calendar_t_plus_two():
    old, _ = close(CAL[0], state(5_400_000))
    first, a1 = close(CAL[1], old)
    second, a2 = close(CAL[2], first)
    third, a3 = close(CAL[3], second)
    assert a1["actual_withdraw"] == a2["actual_withdraw"] == 0
    assert a3["actual_withdraw"] == 100_000
    assert third["cash"] == 5_300_000
    assert third["total_wealth"] == 5_400_000
    assert third["dd_peak_equity"] == 5_300_000
    assert a3["drawdown_pct"] == 0
    fourth, a4 = close(CAL[4], third)
    assert a4["actual_withdraw"] == 0
    assert fourth["cumulative_withdrawn"] == 100_000


def test_delayed_fill_cannot_use_original_rebalance_settlement_date():
    old, _ = close(CAL[0], state(5_400_000, cash=0))
    sale = dict(side="SELL", filled_qty=100, cash_effect_yen=100_000, order_id="late-exit")
    filled, _ = close(CAL[2], old, cash=100_000, orders=[sale])
    early, early_audit = close(CAL[3], filled)
    paid, paid_audit = close(CAL[4], early)
    assert early_audit["actual_withdraw"] == 0
    assert early["locked_withdrawal_cash"] == 100_000
    assert early["unsettled_sell_cash"] == 100_000
    assert paid_audit["actual_withdraw"] == 100_000
    assert paid["cash"] == 0


def test_calendar_missing_does_not_guess_weekdays_then_resolves():
    old, _ = close(CAL[0], state(5_400_000), calendar=CAL[:2])
    assert old["withdrawal_reservations"][0]["eligible_date"] is None
    held, audit = close(CAL[2], old, calendar=[CAL[2]])
    assert audit["actual_withdraw"] == 0
    paid, audit = close(CAL[3], held, calendar=CAL[2:])
    assert audit["actual_withdraw"] == 100_000
    assert paid["locked_withdrawal_cash"] == 0


def test_forced_cash_shortfall_uses_lowest_rank_and_persists():
    positions = [
        dict(strategy="V", code=code, mark=1000, shares=4000) for code in ("72030", "83060")
    ]
    old = state(
        8_000_000,
        cash=0,
        positions=positions,
        locked_withdrawal_cash=300_000,
        last_withdrawal_quarter=CAL[0],
    )
    plan = dict(
        signal=CAL[0],
        target=CAL[1],
        keep_by_rank=["72030", "83060"],
        forced_sell=[],
        suppress_v_buys=False,
    )
    new, audit = close(CAL[1], old, plan=plan)
    assert audit["forced_withdrawal_sell_codes"] == ["83060"]
    assert new["positions"][1]["sell_next_open"]
    assert new["withdrawal_plan"]["suppress_v_buys"]
    assert new["usable_cash"] == 0
    later, audit = close(CAL[2], new)
    assert audit["forced_withdrawal_sell_codes"] == []
    assert later["forced_withdrawal_sale_count"] == 1
    assert later["positions"][1]["sell_next_open"]


def test_new_quarter_expires_stale_ranking_without_clearing_exit():
    old = state(
        5_400_000,
        cash=0,
        withdrawal_plan=dict(signal="2026-11-30", keep_by_rank=["72030"]),
        positions=[dict(strategy="V", code="72030", mark=1000, shares=100, sell_next_open=True)],
    )
    new, audit = close(CAL[0], old)
    assert new["withdrawal_plan"] is None
    assert new["positions"][0]["sell_next_open"]
    assert audit["forced_withdrawal_sell_codes"] == []


def test_400k_withdrawal_adjusts_both_dd_references_without_clearing_manual_halt():
    reserve = dict(
        id="prior", trade_date=CAL[1], eligible_date=CAL[3], remaining=400_000, amount=400_000
    )
    old = state(
        9_800_000,
        locked_withdrawal_cash=400_000,
        withdrawal_reservations=[reserve],
        halt_active=True,
    )
    new, audit = close(CAL[3], old)
    assert new["nav"] == new["dd_peak_equity"] == new["halt_ref_peak"] == 9_400_000
    assert audit["drawdown_pct"] == 0
    assert new["halt_active"]


@pytest.fixture
def replay(monkeypatch):
    source = {}
    monkeypatch.setattr(execution.shared.rss, "quote_policy", lambda _: CFG["board_quote_policy"])
    monkeypatch.setattr(
        execution.shared.rss, "snapshots", lambda _, day, code, **kw: source.get(code, [])
    )
    return source


def execute(old, d=None, v=None):
    decision = dict(
        target=DAY,
        signal=SIGNAL,
        d_orders=d or [],
        v_orders=v or [],
        v_sell=[],
        v_audit=[],
        gate={},
    )
    return execution.settle(None, decision, old, [bar(), bar("83060")], CFG)


def test_locked_cash_is_excluded_from_v_purchase(replay):
    replay["72030"] = [quote()]
    old = state(5_000_000, cash=100_060, locked_withdrawal_cash=100_000)
    result, orders, *_ = execute(old, v=[dict(code="72030", limit_price=1010)])
    assert not any(row["filled_qty"] for row in orders)
    assert result["cash"] == old["cash"]


def test_lock_excluded_from_previous_and_projected_d_collateral(replay):
    replay["72030"] = [quote()]
    old = state(5_000_000, cash=200_000, locked_withdrawal_cash=100_000)
    result, orders, *_ = execute(old, d=[order()])
    assert orders[0]["filled_qty"] == 0
    old["positions"] = [position("D", "83060")]
    old["cash"] = 150_000
    m = accounting.metrics(old, CFG)
    assert m["maint_ratio"] > 1 and m["entry_maint_ratio"] < 1
    result, orders, *_ = execute(old, d=[order()])
    assert orders == []


def test_forced_quarter_never_refills_v_even_after_cash_is_paid(replay):
    replay["72030"] = [quote()]
    old = state(withdrawal_plan=dict(signal=CAL[0], suppress_v_buys=True))
    result, orders, *_ = execute(old, v=[dict(code="72030", limit_price=1010)])
    assert orders == [] and result["positions"] == []


def test_cap_does_not_increase_fixed_d_position_limit(replay):
    replay["72030"] = [quote()]
    old = state(10_200_000)
    with pytest.raises(execution.PlanEReview, match="frozen_capacity"):
        execute(old, d=[order(shares=900, reserve=910000)])


def test_empty_day_reconcile_and_retry_does_not_double_reserve_or_transfer():
    old = state(5_400_000, last_mark="2027-02-25")
    new = deepcopy(old)
    flows = dict(
        open_cash_before_buy=old["cash"],
        d_buy_used_cash=0,
        v_buy_used_cash=0,
        intraday_close_sell_cash=0,
        trading_calendar=CAL,
    )
    audit = accounting.reconcile(CAL[0], old, new, [], flows, CFG)
    snapshot = deepcopy(new)
    repeat = accounting.reconcile(CAL[0], old, new, [], flows, CFG)
    assert new == snapshot and repeat == audit
    before = deepcopy(new)
    before["last_mark"] = CAL[2]
    before["capital_last_close"] = CAL[2]
    paid = deepcopy(before)
    flows["open_cash_before_buy"] = before["cash"]
    a1 = accounting.reconcile(CAL[3], before, paid, [], flows, CFG)
    snapshot = deepcopy(paid)
    a2 = accounting.reconcile(CAL[3], before, paid, [], flows, CFG)
    assert a1["actual_withdraw"] == 100_000
    assert a1 == a2 and paid == snapshot


def test_lock_above_cash_clamps_usable_cash_without_negative_collateral_cash():
    old = state(
        5_000_000,
        cash=10_000,
        locked_withdrawal_cash=300_000,
        positions=[position("D"), position("V", "83060", shares=1000)],
    )
    m = accounting.metrics(old, CFG)
    assert m["usable_cash"] == 0
    assert m["entry_collateral_value"] == m["collateral_value"] - 10_000
    assert m["entry_maint_ratio"] == (800_000 - 7) / 100_000


def test_replayed_original_quarter_plan_cannot_cancel_emergency_sale(replay):
    replay["72030"] = [quote()]
    original = dict(signal=CAL[0], suppress_v_buys=False, forced_sell=[], keep_by_rank=["72030"])
    old = state(
        withdrawal_plan=dict(original, suppress_v_buys=True, forced_sell=["72030"], keep_by_rank=[])
    )
    decision = dict(
        target=DAY,
        signal=SIGNAL,
        d_orders=[],
        v_orders=[dict(code="72030", limit_price=1010)],
        v_sell=[],
        v_audit=[],
        gate={},
        withdrawal_plan=original,
    )
    result, orders, _, flows, _ = execution.settle(None, decision, old, [bar()], CFG)
    assert orders == []
    assert flows["withdrawal_plan"]["suppress_v_buys"]
    assert flows["withdrawal_plan"]["forced_sell"] == ["72030"]


def test_quarter_close_cannot_restore_old_plan_from_daily_decision():
    stale = dict(signal="2026-11-30", keep_by_rank=["72030"], suppress_v_buys=True)
    new, _ = close(CAL[0], state(5_400_000, withdrawal_plan=stale), plan=stale)
    assert new["withdrawal_plan"] is None


@pytest.mark.parametrize(
    "field,value,error",
    [
        ("equity_cap", 99_000_000, "equity_cap_mismatch"),
        ("hwm_equity", -1, "invalid_hwm"),
        ("locked_withdrawal_cash", float("nan"), "invalid_locked"),
        ("cumulative_withdrawn", -1, "invalid_cumulative"),
        ("hwm_equity", 10_000_000, "hwm_above_cap"),
    ],
)
def test_corrupted_capital_fields_rejected(field, value, error):
    old = state()
    old[field] = value
    with pytest.raises(ValueError, match=error):
        close(CAL[0], old)
    with pytest.raises(ValueError, match=error):
        capital.reserve_quarter(CAL[0], CAL[1], old, CFG, CAL)


def test_lock_must_equal_remaining_reserved_obligations():
    old = state(locked_withdrawal_cash=100_000)
    old["withdrawal_reservations"][0]["remaining"] -= 1
    with pytest.raises(ValueError, match="locked_obligations"):
        close(CAL[0], old)


def test_corrected_holiday_delays_pending_sale_and_withdrawal():
    old, _ = close(CAL[0], state(5_400_000, cash=0))
    sale = dict(
        side="SELL", filled_qty=100, cash_effect_yen=100_000, order_id="exit-before-new-holiday"
    )
    old, _ = close(CAL[1], old, cash=100_000, orders=[sale])
    corrected = [CAL[0], CAL[1], CAL[2], CAL[4], CAL[5]]
    pending, audit = close(CAL[3], old, calendar=corrected)
    assert CAL[3] not in audit["settlement_calendar"]
    assert audit["actual_withdraw"] == 0
    assert pending["unsettled_sales"][0]["settlement_date"] == CAL[4]
    assert pending["withdrawal_reservations"][0]["eligible_date"] == CAL[4]
    final, audit = close(CAL[4], pending, calendar=corrected)
    assert audit["actual_withdraw"] == 100_000
    assert final["cash"] == 0
