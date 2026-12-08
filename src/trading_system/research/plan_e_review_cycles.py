"""Reconcile the two specified V3 rebalance cycles using the four forward CSVs.

This module adds no fill-rate gate. Confirmed one-session buy non-fills resolve
an attempt; deferred/partial sales remain obligations until the inventory is
sold. A CSV with no V audit rows requires an explicit sealed-zero decision.
"""

import re
from datetime import date
from decimal import Decimal, InvalidOperation

QUARTERS = ("2027-02", "2027-05")
ACTIONS = {"KEEP", "NEW_BUY", "DROP_SELL", "HEADWIND_SELL", "SKIPPED_UNIT"}
SELLS = {"DROP_SELL", "HEADWIND_SELL"}
TERMINAL_BUYS = {"FILLED", "PARTIAL", "MISSED_LIMIT", "MISSED_LIQUIDITY", "SKIPPED_CASH"}
SELL_STATUSES = {"FILLED", "PARTIAL", "MISSED_LIQUIDITY", "DEFERRED_STOP_LOW"}


def _day(value):
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError("invalid_iso_date")
    return value


def _bool(value):
    text = str(value).strip().lower()
    if text in {"true", "1"}:
        return True
    if text in {"false", "0"}:
        return False
    return None


def _qty(value):
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation as exc:
        raise ValueError("quantity_unknown") from exc
    if not number.is_finite() or number < 0 or number != number.to_integral_value():
        raise ValueError("quantity_invalid")
    return int(number)


def _code(value):
    text = str(value).strip()
    if not re.fullmatch(r"[0-9][0-9A-Z]{3}0?", text):
        raise ValueError("code_invalid")
    return text[:4]


def _confirmed(row):
    status = str(row.get("valuation_status", "")).strip().upper()
    flag = _bool(row.get("confirmed")) if "confirmed" in row else None
    return (status == "CONFIRMED" or flag is True) and not (
        (status and status != "CONFIRMED") or flag is False
    )


def _unique(rows, field, value, kind, reasons):
    selected = [row for row in rows if row.get(field) == value]
    if len(selected) != 1:
        reasons.append(f"{kind}_{'missing' if not selected else 'duplicate'}:{value}")
        return None
    return selected[0]


def _account(day, account, reasons):
    row = _unique(account, "trade_date", day, "account", reasons)
    if row is not None and not _confirmed(row):
        reasons.append("account_not_confirmed:" + day)
    return row is not None and _confirmed(row)


def _order(row, reasons):
    """Validate the quantity/status identity before any cross-log matching."""
    try:
        requested, filled = _qty(row.get("order_qty")), _qty(row.get("filled_qty"))
    except ValueError as exc:
        reasons.append(str(exc) + ":" + str(row.get("order_id", "")))
        return None
    status = str(row.get("fill_status", "")).upper()
    if not _confirmed(row):
        reasons.append("order_not_confirmed:" + str(row.get("order_id", "")))
    if row.get("session_type") not in {"OPEN", "INTRADAY_STOP", "CLOSE"}:
        reasons.append("order_session_invalid:" + str(row.get("order_id", "")))
    if not row.get("order_id"):
        reasons.append("one_way_order_id_missing")
    if (
        filled > requested
        or (status == "FILLED") != (0 < filled == requested)
        or (status == "PARTIAL") != (0 < filled < requested)
    ):
        reasons.append("order_status_quantity_conflict:" + str(row.get("order_id", "")))
    if requested == 0 and status != "SKIPPED_CASH":
        reasons.append("zero_order_quantity_without_cash_skip")
    return requested, filled, status


def _disclosure(row, action, reasons):
    known = _bool(row.get("disclosure_cutoff_ok"))
    if action not in SELLS:
        if known is not True:
            reasons.append("disclosure_cutoff_not_confirmed:" + str(row.get("code", "")))
        return "required"
    values = [row.get("pbr"), row.get("expected_div_yield")]
    populated = any(value not in (None, "") for value in values)
    raw = row.get("disclosure_cutoff_ok")
    if known is False or (known is None and (populated or raw not in (None, ""))):
        reasons.append("sell_disclosure_cutoff_unconfirmed:" + str(row.get("code", "")))
    return "confirmed" if known is True else "not_applicable_price_or_rank_exit"


def _buy(row, matched, reasons, notes):
    skip = row.get("execution_skip_reason")
    if skip not in (None, ""):
        if skip not in {"ONE_PRICE_LIMIT_UP", "CORPORATE_EXCLUSION"}:
            reasons.append("unknown_new_buy_execution_skip_reason:" + row["code"])
            return None
        if (
            matched
            or _qty(row.get("exec_qty")) != 0
            or row.get("actual_exec_date") not in (None, "")
        ):
            reasons.append("new_buy_execution_skip_conflicts_with_execution:" + row["code"])
            return None
        notes.append(
            dict(
                code=row["code"],
                outcome=skip,
                treatment="confirmed_evidenced_new_buy_not_submitted",
            )
        )
        return row["exec_date"]
    if not matched:
        reasons.append("new_buy_attempt_missing:" + row["code"])
        return None
    if len(matched) != 1:
        reasons.append("multiple_new_buy_attempts_for_one_target:" + row["code"])
    filled = 0
    for order in matched:
        values = _order(order, reasons)
        if values is None:
            continue
        _, quantity, status = values
        filled += quantity
        if order.get("session_type") != "OPEN" or status not in TERMINAL_BUYS:
            reasons.append("new_buy_attempt_unresolved:" + str(order.get("order_id", "")))
        if status != "FILLED":
            notes.append(
                dict(
                    code=row["code"],
                    outcome=status,
                    treatment="confirmed_day_order_attempt_completed_without_requiring_full_fill",
                )
            )
    expected = _qty(row.get("exec_qty"))
    if filled != expected:
        reasons.append("buy_audit_quantity_mismatch:" + row["code"])
    actual = row.get("actual_exec_date", "")
    if filled and actual not in (None, "", row["exec_date"]):
        reasons.append("buy_actual_execution_date_mismatch:" + row["code"])
    return row["exec_date"]


def _sell(row, matched, sessions, account, as_of, reasons, notes):
    scheduled = row["exec_date"]
    actual = row.get("actual_exec_date")
    if not actual:
        # Old same-day exports predate actual_exec_date. Positive same-day
        # quantity plus the matching filled order can still establish the date.
        if "actual_exec_date" not in row and _qty(row.get("exec_qty")) > 0:
            actual = scheduled
        else:
            reasons.append("sell_resolution_date_missing:" + row["code"])
            return None
    try:
        actual = _day(actual)
    except ValueError:
        reasons.append("sell_resolution_date_invalid:" + row["code"])
        return None
    if not scheduled <= actual <= as_of or actual not in sessions:
        reasons.append("sell_resolution_date_outside_observed_sessions:" + row["code"])
        return None
    attempts = [order for order in matched if scheduled <= order["trade_date"] <= actual]
    if not attempts:
        reasons.append("sell_attempt_missing:" + row["code"])
        return None
    attempt_days = {order["trade_date"] for order in attempts}
    window = [day for day in sessions if scheduled <= day <= actual]
    for day in window:
        _account(day, account, reasons)
        if day not in attempt_days:
            reasons.append("deferred_sell_attempt_missing:" + day + ":" + row["code"])
    ordering = {"OPEN": 0, "INTRADAY_STOP": 1, "CLOSE": 2}
    attempts.sort(key=lambda o: (o["trade_date"], ordering.get(o.get("session_type"), 99)))
    remaining, final_day_filled = None, 0
    for order in attempts:
        values = _order(order, reasons)
        if values is None:
            continue
        requested, filled, status = values
        if status not in SELL_STATUSES:
            reasons.append("sell_attempt_status_unresolved:" + str(order.get("order_id", "")))
        if remaining is not None and requested != remaining:
            reasons.append("deferred_sell_remaining_quantity_mismatch:" + row["code"])
        remaining = requested - filled
        if order["trade_date"] == actual:
            final_day_filled += filled
        if status != "FILLED":
            notes.append(
                dict(
                    code=row["code"],
                    outcome=status,
                    treatment="sale_obligation_carried_until_remaining_quantity_is_zero",
                )
            )
    if remaining != 0:
        reasons.append("sell_obligation_still_open:" + row["code"])
    if final_day_filled <= 0 or _qty(row.get("exec_qty")) != final_day_filled:
        reasons.append("sell_final_day_audit_quantity_mismatch:" + row["code"])
    if any(o["trade_date"] > actual for o in matched):
        notes.append(
            dict(
                code=row["code"],
                outcome="later_sales_not_assigned",
                treatment="orders_after_recorded_resolution_are_not_silently_added_to_this_cycle",
            )
        )
    return actual


def _cycle(month, gate, orders, v3, account, sessions, as_of):
    reasons, notes, details = [], [], []
    month_sessions = [day for day in sessions if day.startswith(month)]
    later = [day for day in sessions if day[:7] > month]
    judge = max(month_sessions) if month_sessions else None
    execute = min(later) if later else None
    result = dict(
        quarter=month,
        judge_date=judge,
        exec_date=execute,
        completed=False,
        reasons=reasons,
        legal_nonfills=notes,
        actions=details,
    )
    if as_of[:7] <= month:
        reasons.append("quarter_not_due")
        return result
    if judge is None or execute is None:
        reasons.append(
            "scheduled_execution_not_yet_observed" if judge else "judge_calendar_session_missing"
        )
        return result
    gate_row = _unique(gate, "trade_date", execute, "gate", reasons)
    _account(judge, account, reasons)
    _account(execute, account, reasons)
    if gate_row is None:
        return result
    if _bool(gate_row.get("v_rebalance_day")) is not True:
        reasons.append("scheduled_gate_not_rebalance")
    records = [row for row in v3 if str(row.get("judge_date", "")).startswith(month)]
    wrong = [row.get("judge_date") for row in records if row.get("judge_date") != judge]
    if wrong:
        reasons.append(
            "unexpected_judge_dates_in_quarter:" + ",".join(sorted(set(map(str, wrong))))
        )
    current = [row for row in records if row.get("judge_date") == judge]
    result["audit_rows"] = len(current)
    new_schema = "v_quarter_sealed" in gate_row or "v_audit_row_count" in gate_row
    if new_schema:
        if _bool(gate_row.get("v_quarter_sealed")) is not True:
            reasons.append("quarter_not_sealed_before_execution")
        try:
            if _qty(gate_row.get("v_audit_row_count")) != len(current):
                reasons.append("sealed_v_audit_row_count_mismatch")
        except ValueError:
            reasons.append("sealed_v_audit_row_count_unknown")
    else:
        reasons.append("legacy_csv_cannot_prove_prior_seal_and_complete_expected_audit_count")
    seen, used = set(), set()
    visible_orders = [row for row in orders if row.get("trade_date", "") <= as_of]
    ids = {}
    for order in visible_orders:
        identity = order.get("order_id")
        if identity:
            ids.setdefault(identity, []).append(order)
    relevant_v = []
    for order in visible_orders:
        if order.get("strategy") != "V":
            continue
        try:
            code = _code(order.get("code"))
        except ValueError:
            if order.get("trade_date") == execute:
                reasons.append("v_order_code_invalid")
            continue
        relevant_v.append(dict(order, code=code))
    resolution_dates = [execute]
    for original in current:
        row = dict(original)
        try:
            code = _code(row.get("code"))
            row["code"] = code
            action = row.get("action")
            if code in seen:
                reasons.append("duplicate_v_decision_code:" + code)
            seen.add(code)
            if action not in ACTIONS:
                reasons.append("unknown_v_action:" + str(action))
                continue
            if row.get("exec_date") != execute:
                reasons.append("scheduled_exec_date_mismatch:" + code)
            if action != "NEW_BUY" and row.get("execution_skip_reason") not in (None, ""):
                reasons.append("execution_skip_reason_on_non_new_buy_action:" + code)
            applicable = _disclosure(row, action, reasons)
            _qty(row.get("exec_qty"))
            side = "SELL" if action in SELLS else "BUY"
            matched = [
                order
                for order in relevant_v
                if order["code"] == code
                and order.get("side") == side
                and (
                    execute <= order.get("trade_date", "")
                    if action in SELLS
                    else order.get("trade_date") == execute
                )
            ]
            if action in {"KEEP", "SKIPPED_UNIT"}:
                if _qty(row.get("exec_qty")) != 0:
                    reasons.append("nontrading_v_action_has_execution_quantity:" + code)
                if any(o["code"] == code and o.get("trade_date") == execute for o in relevant_v):
                    reasons.append("unexpected_trade_for_nontrading_v_action:" + code)
                end = execute
            elif action == "NEW_BUY":
                end = _buy(row, matched, reasons, notes)
            else:
                actual = row.get("actual_exec_date") or execute
                for other in v3:
                    if other.get("judge_date") == judge or other.get("action") not in SELLS:
                        continue
                    if (
                        _code(other.get("code")) == code
                        and execute < other.get("exec_date", "") <= actual
                    ):
                        reasons.append("overlapping_quarter_sell_assignment_ambiguous:" + code)
                end = _sell(row, matched, sessions, account, as_of, reasons, notes)
            for order in matched:
                if end and order["trade_date"] <= end:
                    identity = order.get("order_id")
                    if not identity or len(ids.get(identity, [])) != 1:
                        reasons.append("one_way_order_id_not_unique:" + str(identity))
                    used.add(identity)
            details.append(
                dict(
                    code=code,
                    action=action,
                    disclosure_cutoff=applicable,
                    resolution_date=end,
                    audit_exec_qty=_qty(row.get("exec_qty")),
                )
            )
            if end:
                resolution_dates.append(end)
        except (ValueError, TypeError, KeyError) as exc:
            reasons.append("v_action_unconfirmed:" + str(original.get("code", "")) + ":" + str(exc))
    for order in relevant_v:
        if order.get("trade_date") == execute and order.get("order_id") not in used:
            reasons.append("unmatched_v_order_on_rebalance:" + str(order.get("order_id", "")))
    result["resolution_date"] = max(resolution_dates)
    result["completed"] = not reasons
    return result


def check_cycles(gate, orders, v3, account, sessions, as_of):
    """Count February/May 2027 once each after their complete reconciled cycle.

    Inputs are unmodified CSV string records. The caller supplies verified
    exchange sessions after the account seed through as_of, without a weekday
    approximation. Unknowns remain failures, not zero counts or false booleans.
    """
    try:
        as_of = _day(as_of)
        normalized = [_day(day) for day in sessions]
        if normalized != sorted(set(normalized)) or any(day > as_of for day in normalized):
            raise ValueError("sessions_not_unique_ordered_and_bounded")
    except (ValueError, TypeError) as exc:
        cycles = [dict(quarter=m, completed=False, reasons=[str(exc)]) for m in QUARTERS]
    else:
        cycles = [_cycle(month, gate, orders, v3, account, normalized, as_of) for month in QUARTERS]
    completed = sum(cycle["completed"] for cycle in cycles)
    return dict(completed=completed, required=2, passed=completed >= 2, cycles=cycles)
