"""Pre-committed sizes, cash reservations and split-safe exit levels."""

import math
from collections import Counter
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from ..plan_e_sor import TICKS
from .base import INITIAL, VERSION


def initial():
    return dict(
        version=VERSION,
        cash=INITIAL,
        nav=INITIAL,
        peak=INITIAL,
        last_mark=None,
        positions={},
        sessions=0,
        closed=0,
        missed=0,
        drawdown_pct=0.0,
        max_drawdown_pct=0.0,
        reserved_cash=0.0,
        reviews=[],
        slip_streak=0,
        halt_active=False,
        turnover=0.0,
        fees=0.0,
        modeled_slippage=0.0,
        realized=0.0,
        wins=0,
        gross_profit=0.0,
        gross_loss=0.0,
    )


def round_tick(value, group, *, up):
    if group not in TICKS or not math.isfinite(value) or value <= 0:
        raise ValueError("plan_a_invalid_tick_or_price")
    tick = Decimal(str(next(step for boundary, step in TICKS[group] if value <= boundary)))
    units = (Decimal(str(value)) / tick).to_integral_value(
        rounding=ROUND_CEILING if up else ROUND_FLOOR
    )
    return float(tick * units)


def levels(price, atr, group, cfg):
    risk = cfg["sl_mult"] * atr
    # The long branch of the frozen simulator rounds both barriers up.
    sl = round_tick(price - risk, group, up=True)
    tp = round_tick(price + cfg["rr"] * risk, group, up=True)
    if not 0 < sl < price < tp:
        raise ValueError("plan_a_invalid_levels")
    return sl, tp


def lots(quantity, cfg):
    return int(quantity // cfg["lot"]) * cfg["lot"]


def allocation(row, nav, free, cfg):
    close = row["close"]
    fee, slip = cfg["fee"], cfg["slip"]
    cap = min(cfg["slot_frac"] * nav, cfg["adv_frac"] * row["adv"])
    risk = cfg["risk_frac"] * nav
    cost = (1 + fee) * (1 + slip)
    loss = cfg["sl_mult"] * row["atr"]
    if not all(math.isfinite(x) and x > 0 for x in (close, cap, risk, loss)):
        raise ValueError("plan_a_invalid_sizing_input")
    qty = lots(min(cap / (close * cost), risk / (loss + 2 * close * (fee + slip))), cfg)
    if qty < cfg["lot"]:
        return {}, "LOT_OR_CAP_SHORTAGE"
    if qty * close * cost > free:
        return {}, "cash_limit"
    # Fix a price guard and shares *before* seeing any opening price. This lot
    # can never use an intraday sale, an expired reservation or a later quote.
    economic_limit = min(
        min(cap, free) / qty / (1 + fee), (risk / qty - loss) / (2 * (fee + slip)) * (1 + slip)
    )
    reserve = economic_limit * qty * (1 + fee)
    return dict(order_qty=qty, max_price=economic_limit, reserved=reserve), ""


def decide(inputs, state, cfg, *, allow=True):
    positions = state["positions"]
    sectors = Counter(p["sector"] for p in positions.values())
    free = state["cash"] - state["reserved_cash"]
    approved, rejected, exits = [], [], []
    by_rank = sorted(inputs["signals"], key=lambda r: (-r["score"], r["code"]))
    if len({r["code"] for r in by_rank}) != len(by_rank):
        raise ValueError("duplicate_plan_a_candidate")
    for row in by_rank:
        sizing = {}
        if row["exclusions"]:
            reason = row["exclusions"][0]
        elif not allow or state["halt_active"] or state["reviews"]:
            reason = "entries_stopped"
        elif row["code"] in positions:
            reason = "already_held"
        elif sectors[row["sector"]] >= cfg["max_per_sector"]:
            reason = "SECTOR_CAP"
        elif len(positions) + len(approved) >= cfg["hold_limit"]:
            reason = "POSITION_CAP"
        else:
            sizing, reason = allocation(row, state["nav"], free, cfg)
        if reason:
            rejected.append(dict(row, reason=reason))
        else:
            approved.append(dict(row, **sizing))
            free -= sizing["reserved"]
            sectors[row["sector"]] += 1
    actions = inputs.get("company", {})
    for code, p in positions.items():
        delisting = actions.get("delisting", {}).get(code)
        reason = (
            "delisting"
            if delisting and delisting <= inputs["following"]
            else ("time" if p["age"] + 1 >= cfg["max_hold"] else None)
        )
        review = code in actions.get("other", []) or code in actions.get("supervised", [])
        exits.append(
            dict(
                code=code,
                qty=p["shares"],
                stop=p["stop"],
                target=p["target"],
                opening=p.get("deferred"),
                deadline=reason,
                review=review,
                ex_rights=code in actions.get("rights", []),
            )
        )
    return dict(
        orders=approved,
        rejected=rejected,
        exits=exits,
        watch_codes=list(positions) + [r["code"] for r in approved],
        reserved_cash=sum(r["reserved"] for r in approved),
    )


def split(position, factor):
    if not math.isfinite(factor) or factor <= 0:
        raise ValueError("plan_a_invalid_factor")
    if math.isclose(factor, 1, abs_tol=1e-9):
        return 1
    multiple = max(factor, 1 / factor)
    if not math.isclose(multiple, round(multiple), abs_tol=1e-7, rel_tol=0):
        raise ValueError("plan_a_special_rights")
    ratio = round(multiple) if factor > 1 else 1 / round(multiple)
    qty = position["shares"] / ratio
    reserved = position.get("paper_reserved_qty", 0) / ratio
    if (
        not math.isclose(qty, round(qty))
        or round(qty) % 100
        or not math.isclose(reserved, round(reserved))
    ):
        raise ValueError("plan_a_fractional_or_odd_lot")
    position.update(shares=round(qty), paper_reserved_qty=round(reserved))
    for field in ("entry_price", "stop", "target", "mark"):
        position[field] *= ratio
    return ratio
