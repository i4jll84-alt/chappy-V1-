"""Plan E v3 spot/standard-margin accounting; no broker calls or file writes."""

import calendar
import math
from datetime import date, timedelta
from decimal import ROUND_FLOOR, Decimal

from .. import plan_e_sor as sor
from ..plan_e_store import check, risk
from ..plan_e_v2.store import validate_orders


def trade_type(strategy):
    return "MARGIN_LONG" if strategy == "D" else "SPOT"


def interest(position, day, cfg):
    """Existing accrual plus this close's floored calendar-period interest."""
    current = date.fromisoformat(day)
    last = position.get("interest_last_calc_date")
    if last:
        elapsed = (current - date.fromisoformat(last)).days
        prior = position.get("accrued_interest", 0)
    else:
        elapsed = (current - date.fromisoformat(position["entry_date"])).days + 1
        prior = 0
    if elapsed < 0 or (not last and elapsed <= 0):
        raise ValueError("plan_e_interest_date")
    margin = cfg.get("margin", {})
    value = (
        Decimal(str(position["entry_price"]))
        * Decimal(str(position["shares"]))
        * Decimal(str(margin.get("annual_interest_rate", 0.028)))
        * elapsed
        / Decimal(str(margin.get("day_count_basis", 365)))
    )
    return prior + int(value.to_integral_value(rounding=ROUND_FLOOR))


def maturity(position):
    entry = date.fromisoformat(position["entry_date"])
    month = entry.month + 6
    year, month = entry.year + (month - 1) // 12, (month - 1) % 12 + 1
    return date(year, month, min(entry.day, calendar.monthrange(year, month)[1]))


def maturity_due(position, day, trading_calendar):
    """Use last documented session strictly before maturity; never extend term.

    If archived coverage ends within a week of maturity, exit on its last
    documented session and expose that calendar gap in the execution evidence.
    Ordinarily D's eight-session exit has already closed the holding.
    """
    today, deadline = date.fromisoformat(day), maturity(position)
    sessions = sorted({date.fromisoformat(x) for x in trading_calendar})
    before = [d for d in sessions if d < deadline]
    if sessions and sessions[-1] >= deadline and before:
        return today >= before[-1]
    last_confirmed = max(before, default=today)
    return today >= deadline or (today >= deadline - timedelta(days=7) and today >= last_confirmed)


def metrics(state, cfg):
    spot = principal = margin_mark = unrealized = accrued = 0.0
    for p in state["positions"]:
        value = p["shares"] * p["mark"]
        if p["strategy"] == "V":
            spot += value
        elif p["strategy"] == "D":
            principal += p["shares"] * p["entry_price"]
            margin_mark += value
            unrealized += (p["mark"] - p["entry_price"]) * p["shares"]
            accrued += p.get("accrued_interest", 0)
        else:
            raise ValueError("plan_e_position_strategy")
    nav = state["cash"] + spot + unrealized - accrued
    collateral = (
        state["cash"]
        + cfg.get("margin", {}).get("collateral_haircut", 0.8) * spot
        + unrealized
        - accrued
    )
    return dict(
        nav=nav,
        spot_market_value=spot,
        margin_principal=principal,
        margin_notional=principal,
        margin_market_value=margin_mark,
        margin_unrealized_pnl=unrealized,
        accrued_interest=accrued,
        total_accrued_interest=accrued,
        collateral_value=collateral,
        maint_ratio=collateral / principal if principal else None,
        maintenance_ratio=collateral / principal if principal else None,
        gross_leverage=(spot + principal) / nav if nav > 0 else None,
    )


def reconcile(day, old, new, orders, flows, cfg):
    """Independently verify settlement cash, positions, interest and marked NAV."""
    validate_orders(day, orders)
    for p in old["positions"]:
        if p.get("trade_type") != trade_type(p["strategy"]):
            raise ValueError("plan_e_position_trade_type")
    v_buy = s_open = s_later = realized = paid_interest = paid_fees = 0.0
    expected_positions = {(p["strategy"], p["code"]): dict(p) for p in old["positions"]}
    for action in flows.get("corporate_actions", []):
        code = action["code"][:4] + "0"
        for key, p in list(expected_positions.items()):
            if p["code"] != code or action["type"] not in {"split", "transfer"}:
                continue
            p["shares"] = round(p["shares"] * action["ratio"])
            p["entry_price"] /= action["ratio"]
            if action["type"] == "transfer":
                expected_positions.pop(key)
                p["code"] = action["new_code"][:4] + "0"
                expected_positions[(p["strategy"], p["code"])] = p
    for r in orders:
        strategy = r["strategy"]
        if r.get("trade_type", trade_type(strategy)) != trade_type(strategy):
            raise ValueError("plan_e_trade_type")
        qty = r["filled_qty"]
        if not qty:
            continue
        gross = qty * r["exec_price"]
        fee = sor.expected_commission(day, r, cfg)
        check(r["commission_yen"], fee, "fee")
        key = strategy, r["code"]
        if r["side"] == "BUY":
            if old.get("halt_active") or r["session_type"] != "OPEN" or key in expected_positions:
                raise ValueError("plan_e_prohibited_buy")
            expected_positions[key] = dict(
                strategy=strategy,
                code=r["code"],
                shares=qty,
                entry_price=r["exec_price"],
                entry_date=day,
                entry_fee=fee,
            )
            effect = -(gross + fee) if strategy == "V" else 0.0
            if strategy == "V":
                v_buy += gross + fee
            else:
                check(r.get("deferred_entry_fee_yen", fee), fee, "deferred_entry_fee")
        else:
            p = expected_positions.get(key)
            if p is None or qty != p["shares"]:
                raise ValueError("plan_e_exit_position")
            if strategy == "D":
                entry_fee = p.get("entry_fee")
                if entry_fee is None:
                    entry_cfg = sor.order_config(p["entry_date"], cfg)
                    entry_fee = (
                        entry_cfg["fee_fixed"] + p["entry_price"] * qty * entry_cfg["fee_rate"]
                    )
                charge = interest(p, day, cfg)
                pnl = (r["exec_price"] - p["entry_price"]) * qty
                check(r["interest_yen"], charge, "interest_paid")
                check(r["entry_fee_yen"], entry_fee, "entry_fee_paid")
                check(r["realized_pnl_yen"], pnl, "margin_realized")
                effect = pnl - fee - entry_fee - charge
                realized += pnl
                paid_interest += charge
                paid_fees += fee + entry_fee
            else:
                effect = gross - fee
            expected_positions.pop(key)
            if r["session_type"] == "OPEN":
                s_open += effect
            else:
                s_later += effect
        check(r["cash_effect_yen"], effect, "fill_cash_effect")
    expected = dict(
        open_cash_before_buy=old["cash"],
        d_buy_used_cash=0.0,
        v_buy_used_cash=v_buy,
        intraday_close_sell_cash=s_later,
        open_sell_cash_reserved=s_open,
        margin_realized_pnl=realized,
        margin_interest_paid=paid_interest,
        margin_fees_paid=paid_fees,
    )
    for key, value in expected.items():
        check(flows.get(key, 0), value, key)
    check(new["cash"], old["cash"] - v_buy + s_open + s_later, "cash")
    if v_buy > max(0.0, old["cash"]) + 1e-6:
        raise ValueError("plan_e_cash_overdraft")
    active = set()
    for p in new["positions"]:
        key = p["strategy"], p["code"]
        if (
            key in active
            or type(p["shares"]) is not int
            or p["shares"] <= 0
            or p["mark"] <= 0
            or not math.isfinite(p["mark"])
        ):
            raise ValueError("plan_e_position")
        active.add(key)
        expected_position = expected_positions.get(key)
        if expected_position is None or p["shares"] != expected_position["shares"]:
            raise ValueError("plan_e_position_quantity")
        check(p["entry_price"], expected_position["entry_price"], "entry_price")
        if p["entry_date"] != expected_position["entry_date"]:
            raise ValueError("plan_e_position_entry_date")
        check(p["entry_fee"], expected_position["entry_fee"], "entry_fee")
        if p.get("trade_type") != trade_type(p["strategy"]):
            raise ValueError("plan_e_position_trade_type")
        if p["strategy"] == "D":
            check(p["accrued_interest"], interest(expected_position, day, cfg), "accrued_interest")
            if p.get("interest_last_calc_date") != day:
                raise ValueError("plan_e_interest_last_calc_date")
    if active != set(expected_positions):
        raise ValueError("plan_e_position_missing")
    values = metrics(new, cfg)
    check(new["nav"], values["nav"], "equity")
    state, dd, halt_dd = risk(old, new["nav"], cfg)
    new.update(state, last_mark=day, **{k: v for k, v in values.items() if k != "nav"})
    return dict(
        trade_date=day,
        prev_equity=old["nav"],
        **expected,
        ending_cash=new["cash"],
        cash_recon_diff_yen=0.0,
        d_market_value=values["margin_market_value"],
        v_market_value=values["spot_market_value"],
        ending_equity=new["nav"],
        equity_peak=new["peak"],
        drawdown_pct=dd,
        risk_state=new["risk_state"],
        halt_active=new["halt_active"],
        halt_ref_peak=new["halt_ref_peak"],
        halt_ref_drawdown_pct=halt_dd,
        valuation_status="CONFIRMED",
        **values,
    )
