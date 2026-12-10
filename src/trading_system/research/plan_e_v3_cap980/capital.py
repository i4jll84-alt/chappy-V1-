"""Deterministic cap/HWM reservations and exchange-calendar cash transfers."""

import copy
import math
from decimal import ROUND_FLOOR, Decimal

from ..plan_e_store import risk


def initial_fields(cfg):
    cm = cfg["capital_management"]
    seed = cm["initial_capital"]
    return dict(
        equity_cap=cm["equity_cap"],
        hwm_equity=seed,
        locked_withdrawal_cash=0.0,
        dd_peak_equity=seed,
        cumulative_withdrawn=0.0,
        entry_maint_ratio=None,
        effective_equity=min(seed, cm["equity_cap"]),
        usable_cash=seed,
        total_wealth=seed,
        withdrawal_reservations=[],
        unsettled_sales=[],
        last_withdrawal_quarter=None,
        capital_last_close=None,
        capital_last_close_audit=None,
        withdrawal_plan=None,
        known_trading_calendar=[],
        forced_withdrawal_sale_count=0,
        forced_withdrawal_quarters=[],
        counted_forced_sales=[],
    )


def validate(state, cfg):
    for key in (
        "equity_cap",
        "hwm_equity",
        "locked_withdrawal_cash",
        "cumulative_withdrawn",
        "dd_peak_equity",
    ):
        value = state.get(key)
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError("cap980_invalid_" + key)
    if state["equity_cap"] != cfg["capital_management"]["equity_cap"]:
        raise ValueError("cap980_equity_cap_mismatch")
    if state["hwm_equity"] > state["equity_cap"]:
        raise ValueError("cap980_hwm_above_cap")
    obligations = state.get("withdrawal_reservations", [])
    ids = set()
    total = 0.0
    for item in obligations:
        if item.get("id") in ids or not item.get("id"):
            raise ValueError("cap980_duplicate_reservation")
        ids.add(item["id"])
        for field in ("amount", "remaining"):
            value = item.get(field)
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError("cap980_invalid_reservation_amount")
        if item["remaining"] > item["amount"]:
            raise ValueError("cap980_invalid_reservation_remaining")
        total += item["remaining"]
    if not math.isclose(total, state["locked_withdrawal_cash"], rel_tol=0, abs_tol=1e-6):
        raise ValueError("cap980_locked_obligations_mismatch")


def canonical_calendar(previous, current):
    current = sorted(set(current))
    if not current:
        return sorted(set(previous))
    return sorted({d for d in previous if d < current[0]} | set(current))


def effective_equity(state, cfg):
    return min(
        cfg["capital_management"]["equity_cap"],
        max(0.0, state["nav"] - state.get("locked_withdrawal_cash", 0)),
    )


def usable_cash(state):
    return max(0.0, state["cash"] - state.get("locked_withdrawal_cash", 0))


def settlement_date(trade_date, calendar, lag=2):
    sessions = sorted(set(calendar))
    if trade_date not in sessions:
        return None
    index = sessions.index(trade_date) + lag
    return sessions[index] if index < len(sessions) else None


def reserve_quarter(day, next_day, state, cfg, calendar):
    validate(state, cfg)
    result = copy.deepcopy(state)
    cm = cfg["capital_management"]
    if result.get("last_withdrawal_quarter") == day:
        return result, dict(
            new_withdrawal=0.0,
            withdrawal_reservation_id=day,
            hwm_profit=0.0,
            reservation_replayed=True,
        )
    # Previously locked equity is not fresh distributable profit.
    equity = max(0.0, result["nav"] - result["locked_withdrawal_cash"])
    profit = max(0.0, equity - result["hwm_equity"])
    portion = int(
        (Decimal(str(profit)) * Decimal(str(cm["withdraw_ratio"]))).to_integral_value(
            rounding=ROUND_FLOOR
        )
    )
    retained = min(result["equity_cap"], equity - portion)
    amount = max(0.0, equity - retained)
    result["locked_withdrawal_cash"] += amount
    result["hwm_equity"] = min(result["equity_cap"], max(result["hwm_equity"], retained))
    result["last_withdrawal_quarter"] = day
    if amount:
        result["withdrawal_reservations"].append(
            dict(
                id=day,
                quarter_date=day,
                trade_date=next_day,
                amount=amount,
                remaining=amount,
                eligible_date=settlement_date(
                    next_day, calendar, cm["settlement_lag_business_days"]
                ),
            )
        )
    return result, dict(
        new_withdrawal=amount,
        withdrawal_reservation_id=day,
        hwm_profit=profit,
        target_retained_equity=retained,
        reservation_replayed=False,
    )


def merge_plan(old_plan, new_plan):
    """Repeated sealed decisions cannot cancel later forced-exit commitments."""
    if new_plan is None:
        return copy.deepcopy(old_plan)
    result = copy.deepcopy(new_plan)
    if old_plan and old_plan.get("signal") == result.get("signal"):
        result["suppress_v_buys"] = bool(
            result.get("suppress_v_buys") or old_plan.get("suppress_v_buys")
        )
        result["forced_sell"] = list(
            dict.fromkeys([*result.get("forced_sell", []), *old_plan.get("forced_sell", [])])
        )
        result["keep_by_rank"] = [
            c for c in result.get("keep_by_rank", []) if c not in result["forced_sell"]
        ]
    return result


def _forced_shortfall(state, cfg, plan):
    if not plan or not state["locked_withdrawal_cash"]:
        return []
    positions = {p["code"]: p for p in state["positions"] if p["strategy"] == "V"}
    safety = cfg["capital_management"]["forced_sell_safety_factor"]
    projected = state["cash"] + sum(
        p["mark"] * p["shares"] * safety for p in positions.values() if p.get("sell_next_open")
    )
    added = []
    for code in reversed(plan.get("keep_by_rank", [])):
        if projected >= state["locked_withdrawal_cash"]:
            break
        p = positions.get(code)
        if p is None or p.get("sell_next_open"):
            continue
        p.update(sell_next_open=True, sell_reason="withdrawal_cash_shortfall")
        projected += p["mark"] * p["shares"] * safety
        added.append(code)
    if added:
        plan["forced_sell"] = list(dict.fromkeys([*plan.get("forced_sell", []), *added]))
        plan["suppress_v_buys"] = True
        plan["keep_by_rank"] = [c for c in plan.get("keep_by_rank", []) if c not in added]
    return added


def apply_close(day, old, prewithdraw_state, orders, cfg, calendar, withdrawal_plan=None):
    """Replay a close from trade cash/NAV; never mutate input or infer holidays."""
    validate(old, cfg)
    result = copy.deepcopy(prewithdraw_state)
    for key, default in initial_fields(cfg).items():
        result[key] = copy.deepcopy(old.get(key, default))
    if old.get("capital_last_close") == day:
        raise ValueError("cap980_duplicate_close_requires_prior_state")
    cm = cfg["capital_management"]
    calendar = canonical_calendar(old.get("known_trading_calendar", []), calendar)
    result["known_trading_calendar"] = calendar
    lag = cm["settlement_lag_business_days"]
    events = []
    pending = []
    for item in result["unsettled_sales"]:
        item = dict(item)
        item["settlement_date"] = settlement_date(item["trade_date"], calendar, lag)
        if item.get("settlement_date") and item["settlement_date"] <= day:
            events.append(dict(item, outcome="settled"))
        else:
            pending.append(item)
    seen = {item["order_id"] for item in pending}
    for order in orders:
        if order["side"] != "SELL" or not order["filled_qty"]:
            continue
        amount = max(0.0, order["cash_effect_yen"])
        if not amount:
            continue
        if order["order_id"] in seen:
            raise ValueError("cap980_duplicate_sale_receivable")
        seen.add(order["order_id"])
        item = dict(
            order_id=order["order_id"],
            trade_date=day,
            amount=amount,
            settlement_date=settlement_date(day, calendar, lag),
        )
        pending.append(item)
        events.append(dict(item, outcome="unsettled"))
    result["unsettled_sales"] = pending
    unsettled = sum(item["amount"] for item in pending)
    available = max(0.0, result["cash"] - unsettled)
    actual = 0.0
    transfers = []
    remaining_reservations = []
    for reserve in result["withdrawal_reservations"]:
        reserve["eligible_date"] = settlement_date(reserve["trade_date"], calendar, lag)
        amount = 0.0
        if reserve.get("eligible_date") and reserve["eligible_date"] <= day:
            amount = min(available, reserve["remaining"])
            available -= amount
            reserve["remaining"] -= amount
            actual += amount
        if amount:
            transfers.append(
                dict(
                    reservation_id=reserve["id"],
                    amount=amount,
                    eligible_date=reserve["eligible_date"],
                    executed_date=day,
                )
            )
        if reserve["remaining"] > 0:
            remaining_reservations.append(reserve)
    result["withdrawal_reservations"] = remaining_reservations
    result["cash"] -= actual
    result["nav"] -= actual
    result["locked_withdrawal_cash"] -= actual
    result["cumulative_withdrawn"] += actual
    peak = max(old.get("dd_peak_equity", old["peak"]), prewithdraw_state["nav"])
    adjusted_peak = max(0.0, peak - actual)
    # Manual-resume reference follows the same cash adjustment without resetting
    # an existing halt; only the explicit resume path may clear halt_active.
    ref = max(old["halt_ref_peak"], prewithdraw_state["nav"])
    risk_old = dict(old, peak=adjusted_peak, halt_ref_peak=max(0.0, ref - actual))
    risk_state, dd, halt_dd = risk(risk_old, result["nav"], cfg)
    result.update(risk_state, dd_peak_equity=adjusted_peak)
    reservation = dict(new_withdrawal=0.0, withdrawal_reservation_id=None, hwm_profit=0.0)
    next_day = next((d for d in calendar if d > day), None)
    if (
        day in calendar
        and next_day
        and next_day[:7] != day[:7]
        and int(day[5:7]) in cm["withdraw_schedule_months"]
    ):
        result, reservation = reserve_quarter(day, next_day, result, cfg, calendar)
        result["withdrawal_plan"] = None
    if withdrawal_plan is not None and withdrawal_plan.get("signal") == result.get(
        "last_withdrawal_quarter"
    ):
        result["withdrawal_plan"] = merge_plan(result.get("withdrawal_plan"), withdrawal_plan)
    plan = result.get("withdrawal_plan")
    forced = (
        _forced_shortfall(result, cfg, plan)
        if plan and plan.get("signal") == result.get("last_withdrawal_quarter")
        else []
    )
    if plan:
        for code in plan.get("forced_sell", []):
            key = str(plan.get("signal")) + ":" + code
            if key not in result["counted_forced_sales"]:
                result["counted_forced_sales"].append(key)
                result["forced_withdrawal_sale_count"] += 1
        if (
            plan.get("forced_sell")
            and plan.get("signal") not in result["forced_withdrawal_quarters"]
        ):
            result["forced_withdrawal_quarters"].append(plan.get("signal"))
    result.update(
        effective_equity=effective_equity(result, cfg),
        usable_cash=usable_cash(result),
        total_wealth=result["nav"] + result["cumulative_withdrawn"],
        unsettled_sell_cash=unsettled,
        settled_cash_available=available,
        forced_withdrawal_quarter_count=len(result["forced_withdrawal_quarters"]),
    )
    validate(result, cfg)
    audit = dict(
        equity_cap=result["equity_cap"],
        actual_withdraw=actual,
        **reservation,
        hwm_equity=result["hwm_equity"],
        locked_withdrawal_cash=result["locked_withdrawal_cash"],
        cumulative_withdrawn=result["cumulative_withdrawn"],
        effective_equity=result["effective_equity"],
        usable_cash=result["usable_cash"],
        total_wealth=result["total_wealth"],
        settled_cash_available=available,
        unsettled_sell_cash=unsettled,
        dd_peak_equity=adjusted_peak,
        drawdown_pct=dd,
        halt_ref_drawdown_pct=halt_dd,
        settlement_calendar=calendar,
        settlement_events=events,
        withdrawal_events=transfers,
        forced_withdrawal_sell_codes=forced,
        forced_withdrawal_sale_count=result["forced_withdrawal_sale_count"],
        forced_withdrawal_quarter_count=result["forced_withdrawal_quarter_count"],
        prewithdraw_cash=prewithdraw_state["cash"],
        prewithdraw_equity=prewithdraw_state["nav"],
    )
    result["capital_last_close"] = day
    result["capital_last_close_audit"] = copy.deepcopy(audit)
    return result, audit
