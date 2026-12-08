from copy import deepcopy
from datetime import datetime

import pytest

from trading_system.research import plan_e_execution as execution

DAY, SIGNAL = "2026-12-08", "2026-12-07"
CFG = dict(
    capital=5_000_000,
    d_weight=0.5,
    v_weight=0.5,
    lot=100,
    board_quote_policy="observed_non_special",
    quote_max_age_seconds=60,
    fee_fixed=10,
    fee_rate=0.0005,
    d=dict(
        position_cap=800_000,
        risk_cap=55_000,
        headwind_factor=0.5,
        stop_atr=2,
        target_atr=2,
        max_days=8,
    ),
    v=dict(slots=15),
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
        nav=cash + sum(p["shares"] * p["mark"] for p in positions),
        peak=5_000_000,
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
        v_capital=2_500_000,
        d_capital=2_500_000,
    )
    decision.update(decision_kw or {})
    before = deepcopy((state, decision))
    result = execution.settle(None, decision, state, bars or [bar()], CFG)
    assert (state, decision) == before
    return result


def test_cash_principal_fee_and_marked_nav(replay):
    replay["72030"] = [quote(ask=1001)]
    result, logs, _, flow, proof = settle(replay, d=[order()])
    cost = 100100 + execution.fee(100100, CFG)
    assert result["cash"] == 5_000_000 - cost
    assert result["nav"] == result["cash"] + 102000
    assert result["positions"][0]["stop_price"] == 961
    assert flow["d_buy_used_cash"] == cost
    assert logs[0]["fill_status"] == "FILLED"
    assert any(p.get("estimated_fill_qty") == 100 and p.get("sha256") for p in proof)


def test_same_code_sleeves_share_depth_but_separate_positions(replay):
    replay["72030"] = [quote(qty=200)]
    result, logs, *_ = settle(replay, d=[order()], v=[dict(code="7203", limit_price=1030)])
    assert [(p["strategy"], p["shares"]) for p in result["positions"]] == [
        ("D", 100),
        ("V", 100),
    ]
    assert logs[1]["fill_status"] == "FILLED"


def test_same_code_no_pyramid_after_open_sale(replay):
    replay["72030"] = [quote()]
    result, logs, *_ = settle(replay, positions=[position(sell_next_open=True)], d=[order()])
    assert not result["positions"]
    assert [r["side"] for r in logs] == ["SELL"]


@pytest.mark.parametrize(
    "sale,buy,filled", [("09:00:00", "09:00:00", True), ("09:01:00", "09:00:00", False)]
)
def test_open_sales_not_retroactive(replay, sale, buy, filled):
    replay["72030"] = [quote(sale, bid=1100, ask=1100, event_clock=sale)]
    replay["67580"] = [quote(buy, event_clock=buy)]
    _, logs, *_ = settle(
        replay,
        positions=[position(sell_next_open=True)],
        d=[order("67580")],
        cash=0,
        bars=[bar(), bar("67580")],
    )
    assert any(r["side"] == "BUY" and r["filled_qty"] for r in logs) is filled


def test_sale_receipt_after_buy_event_not_available(replay):
    replay["72030"] = [quote("09:00:30", event_clock="09:00:00", bid=1100, ask=1100)]
    replay["67580"] = [quote("09:00:10", event_clock="09:00:10")]
    _, logs, *_ = settle(
        replay,
        positions=[position(sell_next_open=True)],
        d=[order("67580")],
        cash=0,
        bars=[bar(), bar("67580")],
    )
    assert not any(r["side"] == "BUY" and r["filled_qty"] for r in logs)


@pytest.mark.parametrize("state_kw", [dict(risk_state="RED_HALT_NEW"), dict(halt_active=True)])
def test_red_latch_halts_entries_but_allows_exit(replay, state_kw):
    replay["72030"] = [quote()]
    result, logs, *_ = settle(
        replay,
        positions=[position(sell_next_open=True)],
        d=[order()],
        state_kw=state_kw,
    )
    assert not result["positions"]
    assert [r["side"] for r in logs] == ["SELL"]


def test_lock_up_skip_and_low_defer(replay):
    replay["72030"] = [quote()]
    _, logs, *_ = settle(replay, d=[order()], bars=[bar(IsLimitUpLock=True)])
    assert not logs
    result, logs, *_ = settle(
        replay,
        positions=[position(sell_next_open=True)],
        bars=[bar(IsLimitDownLock=True)],
    )
    assert logs[0]["fill_status"] == "DEFERRED_STOP_LOW"
    assert result["positions"][0]["sell_next_open"]


def test_close_target_queues_next_open(replay):
    replay["72030"] = [quote()]
    result, logs, *_ = settle(replay, positions=[position()], bars=[bar(Close=1040)])
    assert not logs
    assert result["positions"][0]["sell_reason"] == "target_next_open"


def test_stop_requires_received_event_and_uses_bid(replay):
    replay["72030"] = [quote(), quote("10:00:00", bid=949, ask=950, low=950)]
    result, logs, _, flow, _ = settle(replay, positions=[position()], bars=[bar(Low=950)])
    assert not result["positions"]
    assert logs[0]["exec_price"] == 949
    assert flow["open_cash_before_buy"] == 5_000_000
    assert flow["intraday_close_sell_cash"] == 94900 - execution.fee(94900, CFG)


def test_missing_receipt_is_review_not_fill(replay):
    replay["72030"] = [quote()]
    state = dict(
        cash=0,
        nav=100000,
        peak=100000,
        risk_state="GREEN",
        last_mark=SIGNAL,
        positions=[position()],
    )
    prior = deepcopy(state)
    with pytest.raises(execution.PlanEReview, match="stop_execution_unresolved"):
        execution.settle(None, dict(target=DAY, signal=SIGNAL), state, [bar(Low=950)], CFG)
    assert state == prior


def test_no_source_is_review(replay):
    with pytest.raises(execution.PlanEReview, match="no_received_board"):
        settle(replay, d=[order()])


def test_day8_closing_requires_depth_and_receipt(replay):
    replay["72030"] = [quote(), quote("15:30:00", bid=1019, ask=1020, current=1020)]
    result, logs, *_ = settle(replay, positions=[position(hold_days=7)])
    assert not result["positions"]
    assert logs[0]["session_type"] == "CLOSE"
    assert logs[0]["exec_price"] == 1019


def test_v_equal_remaining_cash_and_audit(replay):
    replay["72030"] = [quote()]
    replay["67580"] = [quote()]
    result, logs, audit, flow, _ = settle(
        replay,
        v=[dict(code="72030", limit_price=1000), dict(code="67580", limit_price=1000)],
        cash=201000,
        bars=[bar(), bar("67580")],
        decision_kw=dict(
            v_audit=[
                dict(code="72030", action="BUY", exec_qty=0, recalc_alloc_yen=None),
                dict(code="67580", action="BUY", exec_qty=0, recalc_alloc_yen=None),
            ]
        ),
    )
    assert [r["filled_qty"] for r in logs] == [100, 100]
    assert audit[0]["recalc_alloc_yen"] == 100500
    assert audit[0]["exec_qty"] == 100
    assert flow["v_buy_used_cash"] == 200120
    assert result["cash"] == 880


def test_d_pending_reserve_prevents_earlier_v_spending(replay):
    replay["72030"] = [quote("09:01:00", event_clock="09:01:00")]
    replay["67580"] = [quote()]
    _, logs, *_ = settle(
        replay,
        d=[order()],
        v=[dict(code="67580", limit_price=1000)],
        cash=101100,
        bars=[bar(), bar("67580")],
    )
    assert [(r["strategy"], r["filled_qty"]) for r in logs] == [("V", 0), ("D", 100)]


def test_split_requires_evidence_and_adjusts_d_cost_basis(replay):
    replay["72030"] = [quote(opening=500, bid=499, ask=500)]
    result, logs, *_ = settle(
        replay,
        positions=[position()],
        bars=[bar(Open=500, Low=490, Close=510, Factor=0.5)],
        decision_kw=dict(
            corporate_actions=[
                dict(
                    type="split",
                    code="72030",
                    ratio=2,
                    effective_date=DAY,
                    known_at=f"{SIGNAL}T12:00:00+09:00",
                    source_ref="source-sha256",
                )
            ]
        ),
    )
    assert not logs
    held = result["positions"][0]
    assert (held["shares"], held["entry_price"], held["stop_price"], held["atr14"]) == (
        200,
        500,
        480,
        10,
    )


def test_unconfirmed_split_is_review(replay):
    replay["72030"] = [quote()]
    with pytest.raises(execution.PlanEReview, match="corporate_action_unresolved"):
        settle(replay, positions=[position()], bars=[bar(Factor=0.5)])


def test_partial_buy_uses_only_displayed_lots(replay):
    replay["72030"] = [quote(qty=250)]
    result, logs, *_ = settle(replay, d=[order(shares=300, reserve=303200)])
    assert result["positions"][0]["shares"] == 200
    assert logs[0]["fill_status"] == "PARTIAL"
    assert logs[0]["order_qty"] == 300


def test_insufficient_exit_depth_preserves_prior_state_and_raw(replay):
    replay["72030"] = [quote(qty=100)]
    with pytest.raises(execution.PlanEReview, match="exit_depth_insufficient") as caught:
        settle(replay, positions=[position(shares=200, sell_next_open=True)])
    assert any(p.get("requested_qty") == 200 and p.get("sha256") for p in caught.value.evidence)


def test_stop_has_priority_over_day8_close(replay):
    replay["72030"] = [quote(), quote("10:00:00", bid=949, ask=950, low=950)]
    _, logs, *_ = settle(replay, positions=[position(hold_days=7)], bars=[bar(Low=950)])
    assert [r["session_type"] for r in logs] == ["INTRADAY_STOP"]


def test_intraday_sale_cannot_fund_open_purchase(replay):
    replay["72030"] = [quote(), quote("10:00:00", bid=949, ask=950, low=950)]
    replay["67580"] = [quote()]
    _, logs, *_ = settle(
        replay,
        positions=[position()],
        d=[order("67580")],
        cash=0,
        bars=[bar(Low=950), bar("67580")],
    )
    assert not any(r["side"] == "BUY" and r["filled_qty"] for r in logs)


def test_target_uses_signal_atr_not_current_atr(replay):
    replay["72030"] = [quote()]
    result, _, *_ = settle(replay, positions=[position()], bars=[bar(Close=1040, ATR14=100)])
    assert result["positions"][0]["sell_next_open"]


@pytest.mark.parametrize("rebalance,expected", [(False, False), (True, True)])
def test_v_headwind_only_exits_on_rebalance(replay, rebalance, expected):
    replay["72030"] = [quote()]
    result, logs, *_ = settle(
        replay,
        positions=[position(strategy="V")],
        decision_kw=dict(
            v_sell=["72030"] if rebalance else [],
            gate=dict(regime_headwind=True, v_rebalance_day=rebalance),
        ),
    )
    assert bool(logs) is expected
    assert bool(result["positions"]) is not expected


@pytest.mark.parametrize(
    "low,days,reason,session",
    [(980, 7, "day8_limit_down", "CLOSE"), (950, 2, "stop_limit_down", "INTRADAY_STOP")],
)
def test_limit_down_defers_new_intraday_or_time_exit(replay, low, days, reason, session):
    replay["72030"] = [quote()]
    result, logs, *_ = settle(
        replay, positions=[position(hold_days=days)], bars=[bar(Low=low, IsLimitDownLock=True)]
    )
    assert result["positions"][0]["sell_reason"] == reason
    assert logs[0]["session_type"] == session
    assert logs[0]["fill_status"] == "DEFERRED_STOP_LOW"


def test_full_exit_sells_non_lot_quantity(replay):
    replay["72030"] = [quote(qty=150)]
    result, logs, *_ = settle(replay, positions=[position(shares=150, sell_next_open=True)])
    assert not result["positions"]
    assert logs[0]["filled_qty"] == 150


def test_intraday_reference_is_frozen_stop_not_crossing_print(replay):
    replay["72030"] = [quote(), quote("10:00:00", bid=949, ask=950, low=950)]
    _, logs, _, _, proof = settle(replay, positions=[position()], bars=[bar(Low=950)])
    assert logs[0]["ref_price"] == 960
    assert logs[0]["slip_bp"] == pytest.approx((1 - 949 / 960) * 10000)
    assert any(p.get("observed_trade_price") == 950 for p in proof)


def test_d_sleeve_cannot_exceed_capital_after_prior_fill(replay):
    replay["72030"] = [quote()]
    replay["67580"] = [quote()]
    result, logs, *_ = settle(
        replay,
        d=[order(), order("67580")],
        bars=[bar(), bar("67580")],
        decision_kw=dict(d_capital=150000),
    )
    assert [r["filled_qty"] for r in logs] == [100, 0]
    assert sum(p["entry_price"] * p["shares"] for p in result["positions"]) <= 150000


def test_empty_authorized_v_sell_does_not_liquidate_on_failed_quarter_gate(replay):
    replay["72030"] = [quote()]
    result, logs, *_ = settle(
        replay,
        positions=[position(strategy="V")],
        decision_kw=dict(gate=dict(regime_headwind=True, v_rebalance_day=True)),
    )
    assert result["positions"]
    assert not logs


def test_nullable_v_audit_actions_are_updated(replay):
    replay["72030"] = [quote()]
    _, _, audit, *_ = settle(
        replay,
        v=[dict(code="72030", limit_price=1000)],
        decision_kw=dict(
            v_audit=[dict(code="72030", action="NEW_BUY", exec_qty=None, recalc_alloc_yen=None)]
        ),
    )
    assert audit[0]["exec_qty"] == 100
    assert audit[0]["recalc_alloc_yen"] == pytest.approx(2_500_000 / 15)
    _, _, audit, *_ = settle(
        replay,
        positions=[position(strategy="V")],
        sell=["72030"],
        decision_kw=dict(v_audit=[dict(code="72030", action="DROP_SELL", exec_qty=None)]),
    )
    assert audit[0]["exec_qty"] == 100


def test_failed_d_reservation_not_reused_by_other_d_or_v(replay):
    replay["72030"] = [quote(opening=1020, ask=1020)]
    replay["67580"] = [quote()]
    replay["99840"] = [quote()]
    _, logs, *_ = settle(
        replay,
        cash=150000,
        d=[order(), order("67580")],
        v=[dict(code="99840", limit_price=1000)],
        bars=[bar(Open=1020), bar("67580"), bar("99840")],
    )
    assert [r["fill_status"] for r in logs] == ["MISSED_LIMIT", "FILLED", "SKIPPED_CASH"]


def test_d_rank_is_preserved_when_higher_rank_opens_later(replay):
    replay["72030"] = [quote("09:01:00", event_clock="09:01:00")]
    replay["67580"] = [quote()]
    _, logs, *_ = settle(
        replay, cash=150000, d=[order(), order("67580")], bars=[bar(), bar("67580")]
    )
    assert [(r["code"], r["filled_qty"]) for r in logs] == [("67580", 0), ("72030", 100)]


def test_full_notional_position_cap_does_not_shrink_for_fee(replay):
    replay["72030"] = [quote()]
    _, logs, *_ = settle(replay, d=[order(limit_price=1000, shares=800, reserve=800410)])
    assert logs[0]["filled_qty"] == 800


@pytest.mark.parametrize("strategy", ["D", "V"])
def test_evidenced_final_trade_date_exits_at_close_not_open(replay, strategy):
    replay["72030"] = [quote(), quote("15:30:00", bid=1019, ask=1020, current=1020)]
    result, logs, *_ = settle(
        replay,
        positions=[position(strategy=strategy)],
        decision_kw=dict(
            corporate_actions=[
                dict(
                    code="72030",
                    type="exit",
                    effective_date=DAY,
                    known_at=f"{SIGNAL}T12:00:00+09:00",
                    source_ref="retained-raw",
                )
            ]
        ),
    )
    assert not result["positions"]
    assert [(r["session_type"], r["reason"]) for r in logs] == [("CLOSE", "corporate_exit")]


def test_processed_d_missed_cash_is_available_to_v(replay):
    replay["72030"] = [quote(opening=1020, ask=1020)]
    replay["67580"] = [quote()]
    _, logs, *_ = settle(
        replay,
        cash=150000,
        d=[order()],
        v=[dict(code="67580", limit_price=1000)],
        bars=[bar(Open=1020), bar("67580")],
    )
    assert [r["fill_status"] for r in logs] == ["MISSED_LIMIT", "FILLED"]


def test_sale_first_reconsiders_provisional_lower_rank_d_reservation(replay):
    replay["72030"] = [quote()]
    replay["67580"] = [quote()]
    replay["99840"] = [quote()]
    _, logs, *_ = settle(
        replay,
        cash=405000,
        positions=[position(strategy="V", shares=300)],
        sell=["72030"],
        d=[order("67580", shares=600, reserve=606313), order("99840", shares=400, reserve=404212)],
        bars=[bar(), bar("67580"), bar("99840")],
    )
    assert [(r["strategy"], r["filled_qty"]) for r in logs] == [("V", 300), ("D", 600), ("D", 0)]


def test_corporate_unresolved_always_holds_account(replay):
    with pytest.raises(execution.PlanEReview, match="held_corporate_actions_unresolved"):
        settle(replay, decision_kw=dict(corporate_unresolved=["72030"]))


def test_quote_policy_drift_requires_review(replay):
    replay["72030"] = [quote()]
    cfg = dict(CFG, board_quote_policy="strict")
    state = dict(cash=500000, nav=500000, last_mark=SIGNAL, positions=[])
    with pytest.raises(execution.PlanEReview, match="frozen_quote_policy_mismatch"):
        execution.settle(
            None, dict(signal=SIGNAL, target=DAY, d_orders=[order()]), state, [bar()], cfg
        )


def test_review_carries_unconfirmed_order_without_fake_status(replay):
    replay["72030"] = [quote(qty=100)]
    with pytest.raises(execution.PlanEReview) as caught:
        settle(replay, positions=[position(shares=200, sell_next_open=True)])
    pending = caught.value.orders[0]
    assert (pending["strategy"], pending["side"], pending["session_type"]) == ("D", "SELL", "OPEN")
    assert pending["filled_qty"] is None
    assert pending["fill_status"] is None
    assert pending["board_quote_qty"] == 100


def test_deferred_v_exit_retains_original_quarter_audit(replay):
    replay["72030"] = [quote()]
    original = dict(
        judge_date="2026-09-30",
        exec_date=SIGNAL,
        code="72030",
        action="DROP_SELL",
        disclosure_cutoff_ok=True,
        pbr=1,
        expected_div_yield=3,
        target_alloc_yen=0,
        recalc_alloc_yen=None,
        exec_qty=None,
    )
    held = position(
        strategy="V",
        sell_next_open=True,
        sell_reason="v_non_target",
        v_exit_audit=original,
        v_exit_rebalance_id="2026-Q4",
    )
    _, logs, audit, *_ = settle(replay, positions=[held])
    assert logs[0]["v_rebalance_id"] == "2026-Q4"
    assert logs[0]["v_original_exec_date"] == SIGNAL
    assert audit[0]["judge_date"] == "2026-09-30"
    assert audit[0]["exec_date"] == DAY
    assert audit[0]["exec_qty"] == 100


def test_v_corporate_lock_down_remembers_exit(replay):
    replay["72030"] = [quote()]
    result, logs, *_ = settle(
        replay,
        positions=[position(strategy="V")],
        bars=[bar(IsLimitDownLock=True)],
        decision_kw=dict(
            corporate_actions=[
                dict(
                    code="72030",
                    type="exit",
                    effective_date=DAY,
                    known_at=f"{SIGNAL}T12:00:00+09:00",
                    source_ref="retained",
                )
            ]
        ),
    )
    assert result["positions"][0]["sell_next_open"]
    assert logs[0]["fill_status"] == "DEFERRED_STOP_LOW"


def test_headwind_default_d_allowance_is_quarter_nav(replay):
    for code in ("72030", "67580", "99840"):
        replay[code] = [quote()]
    state = dict(cash=1_000_000, nav=1_000_000, last_mark=SIGNAL, positions=[])
    decision = dict(
        signal=SIGNAL,
        target=DAY,
        d_orders=[order(c) for c in replay],
        gate=dict(regime_headwind=True),
    )
    _, logs, *_ = execution.settle(None, decision, state, [bar(c) for c in replay], CFG)
    assert [row["filled_qty"] for row in logs] == [100, 100, 0]


def test_v_bucket_deducts_entry_commission(replay):
    replay["72030"] = [quote()]
    replay["67580"] = [quote(opening=500, bid=499, ask=500)]
    replay["99840"] = [quote()]
    cfg = deepcopy(CFG)
    cfg["v"]["slots"] = 3
    state = dict(
        cash=300000, nav=549910, last_mark=SIGNAL, positions=[position(strategy="V", mark=2499.1)]
    )
    decision = dict(
        signal=SIGNAL,
        target=DAY,
        v_capital=400000,
        v_orders=[dict(code="67580", limit_price=500), dict(code="99840", limit_price=1000)],
    )
    _, logs, *_ = execution.settle(
        None,
        decision,
        state,
        [bar(), bar("67580", Open=500, Low=490, Close=510), bar("99840")],
        cfg,
    )
    assert [r["filled_qty"] for r in logs] == [100, 0]


def test_stop_review_has_identified_pending_instruction(replay):
    replay["72030"] = [quote()]
    with pytest.raises(execution.PlanEReview) as caught:
        settle(replay, positions=[position()], bars=[bar(Low=950)])
    assert caught.value.orders[-1]["session_type"] == "INTRADAY_STOP"
    assert caught.value.orders[-1]["ref_price"] == 960
    assert caught.value.orders[-1]["filled_qty"] is None


@pytest.mark.parametrize(
    "strategy,close,queued", [("V", 1020, False), ("D", 1020, False), ("D", 1040, True)]
)
def test_no_execution_marks_holdings_from_confirmed_daily_without_board(
    replay, monkeypatch, strategy, close, queued
):
    def unexpected(*args, **kwargs):
        raise AssertionError("retained board must not be read for a mark-only position")

    monkeypatch.setattr(execution.shared.rss, "snapshots", unexpected)
    monkeypatch.setattr(execution.shared.rss, "quote_policy", unexpected)
    result, logs, _, flows, proof = settle(
        replay, positions=[position(strategy=strategy)], bars=[bar(Close=close)], cash=1000
    )
    assert result["cash"] == 1000
    assert result["nav"] == 1000 + close * 100
    assert result["positions"][0]["hold_days"] == 3
    assert bool(result["positions"][0]["sell_next_open"]) is queued
    assert logs == []
    assert flows["d_buy_used_cash"] == flows["v_buy_used_cash"] == 0
    assert any(row.get("kind") == "confirmed_daily_mark_without_execution" for row in proof)


def test_mark_only_v_missing_board_does_not_block_other_sleeve_execution(replay):
    replay["67580"] = [quote()]
    result, logs, *_ = settle(
        replay, positions=[position(strategy="V")], d=[order("67580")], bars=[bar(), bar("67580")]
    )
    assert len(result["positions"]) == 2
    assert [(row["strategy"], row["code"], row["filled_qty"]) for row in logs] == [
        ("D", "67580", 100)
    ]
    assert result["nav"] == result["cash"] + 204000


@pytest.mark.parametrize(
    "held,bar_kwargs,session",
    [
        (position(strategy="V", sell_next_open=True), {}, "OPEN"),
        (position(), dict(Low=950), "INTRADAY_STOP"),
        (position(), dict(Open=950, Low=940), "OPEN"),
        (position(hold_days=7), {}, "CLOSE"),
    ],
)
def test_actual_exit_still_holds_without_board(replay, held, bar_kwargs, session):
    with pytest.raises(execution.PlanEReview, match="no_received_board") as caught:
        settle(replay, positions=[held], bars=[bar(**bar_kwargs)])
    assert caught.value.orders[0]["side"] == "SELL"
    assert caught.value.orders[0]["session_type"] == session
    assert caught.value.orders[0]["filled_qty"] is None
    assert caught.value.orders[0]["fill_status"] is None


def test_pending_and_confirmed_ids_match_and_no_v_placeholder(replay):
    with pytest.raises(execution.PlanEReview) as caught:
        settle(replay, positions=[position(strategy="V")], d=[order()])
    pending = caught.value.orders
    assert len(pending) == 1
    assert pending[0]["strategy"] == "D"
    assert pending[0]["side"] == "BUY"
    replay["72030"] = [quote()]
    _, confirmed, *_ = settle(replay, positions=[position(strategy="V")], d=[order()])
    assert pending[0]["order_id"] == confirmed[0]["order_id"]
    assert confirmed[0]["order_id"] == "E-2026-12-08-D-BUY-72030-OPEN"


def test_corporate_close_still_requires_execution_board(replay):
    with pytest.raises(execution.PlanEReview, match="no_received_board") as caught:
        settle(
            replay,
            positions=[position(strategy="V")],
            decision_kw=dict(
                corporate_actions=[
                    dict(
                        code="72030",
                        type="exit",
                        effective_date=DAY,
                        known_at=f"{SIGNAL}T12:00:00+09:00",
                        source_ref="retained",
                    )
                ]
            ),
        )
    assert caught.value.orders[0]["session_type"] == "CLOSE"


def test_mark_without_board_still_rejects_missing_official_close(replay):
    with pytest.raises(execution.PlanEReview, match="daily_close"):
        settle(replay, positions=[position(strategy="V")], bars=[bar(Close=None)])
