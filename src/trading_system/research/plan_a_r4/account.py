"""Conservative board replay and independent cash/holdings reconciliation."""

import math
import sqlite3
from copy import deepcopy
from datetime import datetime
from decimal import Decimal

from .. import sor_exits as exits
from ..daytrade_universe import dated_inputs
from . import boards, risk
from .base import INITIAL, KEY, seal, stamp

UNVERIFIED = (OSError, EOFError, ValueError, TypeError, KeyError, sqlite3.Error)


def bars_for(project, day, codes, cutoff):
    if cutoff < stamp(day, 16, 30):
        raise ValueError("plan_a_prior_to_close")
    market, _, sources = dated_inputs(project / "data/jquants", [day], cutoff)
    raw = {}
    for code in set(codes):
        if code not in market:
            continue
        (row,) = market[code]
        if row["Date"] != day:
            raise ValueError("plan_a_wrong_daily_price")
        raw[code] = row
    return raw, sources


def validated(raw):
    if not raw:
        raise exits.BoardHold("daily_price_missing")
    data = dict(raw)
    for key in ("O", "H", "L", "C", "Vo", "AdjFactor"):
        if not raw.get(key) or not math.isfinite(float(raw[key])) or float(raw[key]) <= 0:
            raise exits.BoardHold("daily_price_missing")
        data[key] = float(raw[key])
    if not data["L"] <= min(data["O"], data["C"]) <= max(data["O"], data["C"]) <= data["H"]:
        raise exits.BoardHold("invalid_daily_price")
    if any(str(data.get(k)) not in ("0", "1") for k in ("UL", "LL")):
        raise exits.BoardHold("daily_limits_unknown")
    return data


def guard(previous, decision, gate):
    day = decision["target"]
    recorded = datetime.fromisoformat(decision["recorded_at"])
    if (
        decision["previous"] != seal(previous)
        or decision.get("paper_only") is not True
        or day <= decision["signal"]
        or (previous["last_mark"] and decision["signal"] != previous["last_mark"])
        or (decision["prospective"] and not stamp(day, 8, 15) <= recorded < stamp(day, 9))
        or (not decision["prospective"] and decision["orders"])
        or (
            decision["status"] == "ready"
            and (not decision["prospective"] or recorded >= stamp(day, 8, 45))
        )
        or (decision["orders"] and decision["status"] != "ready")
        or (
            decision.get("checked_at") and datetime.fromisoformat(decision["checked_at"]) > recorded
        )
    ):
        raise ValueError("plan_a_decision_unverified")
    if gate:
        signed = datetime.fromisoformat(gate["recorded_at"])
        names = {row["code"] for row in decision["orders"]}
        if (
            gate["decision"] != seal(decision)
            or not decision["prospective"]
            or decision["status"] != "ready"
            or not names
            or set(gate["approved"]) & set(gate["denied"])
            or set(gate["approved"]) | set(gate["denied"]) != names
            or gate["target"] != day
            or not (recorded <= signed and stamp(day, 8, 55) <= signed < stamp(day, 9))
        ):
            raise ValueError("plan_a_gate_unverified")


def pending(day, code, side, qty, orders, reason):
    last = orders[-1] if orders else {}
    if not (
        last.get("code") == code
        and last.get("side") == side
        and last.get("fill_status") == "PENDING_BOARD"
    ):
        last = boards.order(
            day, code, side, qty, "INTRADAY_STOP" if side == "SELL" else "OPEN", reason
        )
        orders.append(last)
    last["reason"] = reason


def apply_buy(state, row, item, permit, cfg):
    qty, px = item["filled_qty"], item["exec_price"]
    cost = px * qty + item["commission_yen"] + item["slip_yen"]
    if (
        cost > row["reserved"] + 0.0001
        or cost > state["cash"] + 0.0001
        or row["code"] in state["positions"]
    ):
        raise ValueError("plan_a_buy_capacity")
    basis = risk.round_tick(px * (1 + cfg["slip"]), permit["group"], up=True)
    stop, target = risk.levels(basis, row["atr"], permit["group"], cfg)
    state["cash"] -= cost
    state["positions"][row["code"]] = dict(
        code=row["code"],
        sector=row["sector"],
        shares=qty,
        entry_date=item["event_at"][:10],
        entry_price=px,
        mark=px,
        cost=cost,
        stop=stop,
        target=target,
        age=0,
        paper_reserved_qty=0,
        deferred=None,
    )


def apply_sale(state, pos, item):
    proceeds = item["filled_qty"] * item["exec_price"] - item["commission_yen"] - item["slip_yen"]
    state["cash"] += proceeds
    pnl = proceeds - pos["cost"]
    item.update(net_pnl=pnl, entry_date=pos["entry_date"], age=pos["age"] + 1)
    state["closed"] += 1
    state["realized"] += pnl
    state["wins"] += int(pnl > 0)
    state["gross_profit"] += max(0, pnl)
    state["gross_loss"] += max(0, -pnl)
    del state["positions"][pos["code"]]


def issue(exc):
    return str(exc) if isinstance(exc, exits.BoardHold) else "unverified_" + type(exc).__name__


def replay(project, previous, decision, gate, bars, cfg, *, reader=boards.samples, cancel=None):
    guard(previous, decision, gate)
    day = decision["target"]
    state = deepcopy(previous)
    orders, evidence, marks, splits, issues = [], [], {}, {}, []
    permitted = gate["approved"] if gate and not cancel else {}
    exits_by_code = {r["code"]: r for r in decision["exits"]}
    buys = {r["code"]: r for r in decision["orders"]}
    if (
        set(buys) & set(previous["positions"])
        or set(permitted) - set(buys)
        or len(buys) != len(decision["orders"])
        or set(exits_by_code) != set(previous["positions"])
    ):
        raise ValueError("plan_a_instruction_mismatch")
    state["last_issue"] = None
    if decision["status"] != "ready" or (buys and not gate) or cancel:
        state["missed"] += 1
        state["last_issue"] = (
            "寄付前の停止を確認・買付なし"
            if cancel
            else "寄付前の判定または板の確認が未完了・新規買付なし"
        )
    for code in [*buys, *previous["positions"]]:
        # Release each symbol's board history before reading the next one.
        after, rows = None, None
        if code in buys:
            row = buys[code]
            item = boards.order(day, code, "BUY", row["order_qty"], "OPEN", "opening_entry")
            orders.append(item)
            if code not in permitted:
                item.update(
                    fill_status="NOT_SUBMITTED",
                    reason=(
                        "operator_stop"
                        if cancel
                        else gate["denied"].get(code, "gate_blocked")
                        if gate
                        else "no_preopen_gate"
                    ),
                )
                continue
            try:
                bar = validated(bars.get(code))
                rows = reader(project, day, code)
                marks[code] = boards.observation(rows, day)
                boards.buy(project, decision, item, permitted[code], bar, rows, cfg, evidence)
            except UNVERIFIED as exc:
                pending(day, code, "BUY", row["order_qty"], orders, issue(exc))
                state["reserved_cash"] += row["reserved"]
                issues.append(dict(code=code, reason=issue(exc)))
                continue
            if item["filled_qty"] == 0:
                continue
            apply_buy(state, row, item, permitted[code], cfg)
            after = datetime.fromisoformat(item["known_at"])
            plan = dict(opening=None, deadline=None, review=False, ex_rights=False)
        else:
            plan = exits_by_code[code]
        pos = state["positions"][code]
        if plan["review"]:
            issues.append(dict(code=code, reason="corporate_review"))
        current = None
        try:
            current = validated(bars.get(code))
            if code not in buys:
                if (
                    plan["qty"] != pos["shares"]
                    or plan["stop"] != pos["stop"]
                    or plan["target"] != pos["target"]
                ):
                    raise exits.BoardHold("position_instruction_mismatch")
                ratio = risk.split(pos, current["AdjFactor"])
                if ratio != 1:
                    splits[code] = ratio
                    if not plan["ex_rights"]:
                        raise exits.BoardHold("unannounced_split")
                elif plan["ex_rights"] or current.get("ExRT") not in ("", None, "0", 0):
                    raise exits.BoardHold("corporate_action_unresolved")
            pos["mark"] = current["C"]
            if pos.get("paper_reserved_qty"):
                raise exits.BoardHold("prior_sale_unresolved")
            if not decision["prospective"]:
                raise exits.BoardHold("missed_preopen")
            needed = (
                plan["opening"]
                or plan["deadline"]
                or current["H"] > pos["target"]
                or current["L"] <= pos["stop"]
            )
            if needed:
                if rows is None:
                    rows = reader(project, day, code)
                sale = boards.sell(
                    project, decision, pos, plan, current, rows, cfg, orders, evidence, after
                )
                if sale:
                    apply_sale(state, pos, sale)
                    continue
        except UNVERIFIED as exc:
            reason = issue(exc)
            issues.append(dict(code=code, reason=reason))
            if reason not in ("prior_sale_unresolved", "missed_preopen"):
                pending(day, code, "SELL", pos["shares"], orders, reason)
                pos["paper_reserved_qty"] = pos["shares"]
        pos["age"] += 1
    if issues:
        state["reviews"].extend(dict(day=day, **r) for r in issues)
        state["halt_active"] = True
    finish(state, day, orders)
    audit = reconcile(previous, state, decision, orders, evidence, splits, cfg)
    return dict(
        target=day,
        previous=seal(previous),
        decision=seal(decision),
        gate=seal(gate),
        entry_stop=cancel,
        state=state,
        orders=orders,
        evidence=evidence,
        splits=splits,
        reference_prices=marks,
        issues=issues,
        audit=audit,
        valuation_complete=not bool(state["reviews"]),
    )


def finish(state, day, orders):
    state["sessions"] += 1
    state["last_mark"] = day
    value = sum(p["mark"] * p["shares"] for p in state["positions"].values())
    state["nav"] = state["cash"] + value
    state["peak"] = max(state["peak"], state["nav"])
    state["drawdown_pct"] = 100 * (1 - state["nav"] / state["peak"])
    state["max_drawdown_pct"] = max(state["drawdown_pct"], state["max_drawdown_pct"])
    state["invested_pct"] = 100 * value / state["nav"] if state["nav"] else 0
    for order in sorted((o for o in orders if o["filled_qty"]), key=lambda o: o["known_at"]):
        state["turnover"] += order["filled_qty"] * order["exec_price"]
        state["fees"] += order["commission_yen"]
        state["modeled_slippage"] += order["slip_yen"]
        state["slip_streak"] = state["slip_streak"] + 1 if order["observed_slip_bp"] > 25 else 0
        state["halt_active"] |= state["slip_streak"] >= 10
    state["halt_active"] |= state["max_drawdown_pct"] > 12
    state["sample_ready"] = state["sessions"] - state["missed"] >= 60 and state["closed"] >= 25
    state["ready_for_review"] = (
        state["sample_ready"] and not state["halt_active"] and not state["reviews"]
    )
    state["paper_only"] = True


def money(value):
    return Decimal(str(value))


def reconcile(previous, state, decision, orders, evidence, splits, cfg):
    """Independent ledger replay with decimal arithmetic, including same-day round trips."""
    day = decision["target"]
    exits.validate_sequence(day, orders)
    exits.validate_proofs(day, decision, orders, evidence)
    cash = money(previous["cash"])
    available = cash - money(previous["reserved_cash"])
    shares = {k: round(p["shares"] / splits.get(k, 1)) for k, p in previous["positions"].items()}
    seen = set()
    for o in orders:
        qty = o["filled_qty"]
        code = o["code"]
        if (
            o["order_id"] in seen
            or o["strategy"] != KEY
            or o["paper_only"] is not True
            or not 0 <= qty <= o["order_qty"]
            or qty % cfg["lot"]
        ):
            raise ValueError("plan_a_audit_order")
        seen.add(o["order_id"])
        if not qty:
            if o["exec_price"] is not None or o["commission_yen"] or o["slip_yen"]:
                raise ValueError("plan_a_audit_unfilled")
            continue
        gross = money(o["exec_price"]) * qty
        fee = gross * money(cfg["fee"])
        buy = o["side"] == "BUY"
        ref = money(o["ref_price"]) * qty
        adverse = max(0, (gross - ref) * (1 if buy else -1))
        slip = max(0, ref * money(cfg["slip"]) - adverse)
        if abs(fee - money(o["commission_yen"])) >= money(0.01) or abs(
            slip - money(o["slip_yen"])
        ) >= money(0.01):
            raise ValueError("plan_a_audit_charge")
        if buy:
            if code in shares:
                raise ValueError("plan_a_double_purchase")
            shares[code] = qty
            cash -= gross + fee + slip
            available -= gross + fee + slip
        else:
            if shares.pop(code, None) != qty:
                raise ValueError("plan_a_double_sale")
            cash += gross - fee - slip
    held = state["positions"]
    if (
        shares != {k: p["shares"] for k, p in held.items()}
        or any(not 0 <= p.get("paper_reserved_qty", 0) <= p["shares"] for p in held.values())
        or available < money(-0.001)
        or money(state["reserved_cash"]) > cash + money(0.001)
    ):
        raise ValueError("plan_a_audit_inventory")
    value = sum(money(p["mark"]) * p["shares"] for p in held.values())
    basis = sum(money(p["cost"]) for p in held.values())
    errors = [
        abs(cash - money(state["cash"])),
        abs(cash + value - money(state["nav"])),
        abs(cash + basis - INITIAL - money(state["realized"])),
    ]
    if max(errors) >= money(0.01):
        raise ValueError("plan_a_ledger_imbalance")
    return dict(
        status="verified",
        max_diff_yen=float(max(errors)),
        remaining=shares,
        liquid_cash=float(cash - money(state["reserved_cash"])),
    )
