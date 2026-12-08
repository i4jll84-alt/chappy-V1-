"""Read-only Step 4 audit of raw Plan E order, gate and account CSV rows.

Inputs are already period-filtered CSV dictionaries. Empty cells remain unknown.
Fractions retain decimal input precision for thresholds and reconciliations.
No account state or source file is changed.
"""

import math
import re
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from fractions import Fraction

STATUSES = {
    "FILLED",
    "PARTIAL",
    "MISSED_LIMIT",
    "MISSED_LIQUIDITY",
    "DEFERRED_STOP_LOW",
    "SKIPPED_CASH",
}
SESSIONS = {"OPEN", "INTRADAY_STOP", "CLOSE"}
TOLERANCE = Fraction(1, 1_000_000)
CASH_TOLERANCE = Fraction(1, 100)


def review_orders(orders, gate, account, *, opening_cash=None):
    """Return diagnostics and fail-closed metrics, preserving every input row.

    D rate counts only FILLED among D/BUY/OPEN rows other than SKIPPED_CASH.
    Slippage uses signed, equal-row-weighted fills, including PARTIAL, and a
    linearly interpolated 95th percentile. Invalid evidence cannot pass a gate.
    Pass the frozen seed cash to reconcile first-day opening sale proceeds too.
    """
    issues, limitations = [], []

    def issue(label, detail):
        value = f"{label}:{detail}"
        if value not in issues:
            issues.append(value)

    def text(row, field, label, optional=False):
        raw = row.get(field)
        if not isinstance(raw, str):
            if not optional or raw is not None:
                issue(label, f"{field}_not_csv_string")
            return None
        value = raw.strip()
        if not value:
            if not optional:
                issue(label, f"{field}_missing")
            return None
        return value

    def number(
        row, field, label, *, optional=False, integer=False, positive=False, nonnegative=False
    ):
        value = text(row, field, label, optional)
        if value is None:
            return None
        try:
            parsed = Decimal(value)
            if not parsed.is_finite() or not math.isfinite(float(parsed)):
                raise ValueError
            result = Fraction(parsed)
            if (
                integer
                and result.denominator != 1
                or positive
                and result <= 0
                or nonnegative
                and result < 0
            ):
                raise ValueError
            return int(result) if integer else result
        except (InvalidOperation, ValueError, OverflowError):
            issue(label, f"{field}_invalid")
            return None

    def day(row, label):
        value = text(row, "trade_date", label)
        try:
            if value is None or date.fromisoformat(value).isoformat() != value:
                raise ValueError
        except ValueError:
            issue(label, "trade_date_invalid")
            return None
        return value

    def unique_days(rows, name):
        result = {}
        for index, row in enumerate(rows):
            label = f"{name}[{index}]"
            if not isinstance(row, dict):
                issue(label, "row_not_dict")
                continue
            stamp = day(row, label)
            if stamp in result:
                issue(label, f"duplicate_trade_date:{stamp}")
            elif stamp:
                result[stamp] = row
        return result

    gates, accounts = unique_days(gate, "gate"), unique_days(account, "account")
    by_day, ids = defaultdict(list), set()
    d_count = d_filled = fills = 0
    d_complete = True
    slip_values = {"D": [], "V": []}
    slip_complete = {"D": True, "V": True}
    unknown_fill = False
    for index, row in enumerate(orders):
        label = f"orders[{index}]"
        if not isinstance(row, dict):
            issue(label, "row_not_dict")
            unknown_fill = True
            continue
        before = len(issues)
        stamp = day(row, label)
        identity = text(row, "order_id", label)
        if identity in ids:
            issue(label, f"duplicate_order_id:{identity}")
        elif identity:
            ids.add(identity)
        strategy, side, session, status = (
            text(row, field, label) for field in ("strategy", "side", "session_type", "fill_status")
        )
        if text(row, "valuation_status", label) != "CONFIRMED":
            issue(label, "unconfirmed_order")
        for field, value, allowed in (
            ("strategy", strategy, {"D", "V"}),
            ("side", side, {"BUY", "SELL"}),
            ("session_type", session, SESSIONS),
            ("fill_status", status, STATUSES),
        ):
            if value not in allowed:
                issue(label, f"{field}_invalid")
        code = text(row, "code", label)
        if code is None or not re.fullmatch(r"[0-9][0-9A-Z]{3}", code):
            issue(label, "code_invalid")
        if side == "BUY" and session != "OPEN" or strategy == "V" and session == "INTRADAY_STOP":
            issue(label, "prohibited_session")
        requested = number(row, "order_qty", label, integer=True, nonnegative=True)
        quantity = number(row, "filled_qty", label, integer=True, nonnegative=True)
        reference = number(row, "ref_price", label, positive=True)
        limit = number(row, "limit_price", label, optional=side != "BUY", positive=True)
        is_d = strategy == "D" and side == "BUY" and session == "OPEN" and status != "SKIPPED_CASH"
        d_count += is_d
        if requested is not None and quantity is not None:
            if quantity > requested or requested == 0 and status != "SKIPPED_CASH":
                issue(label, "quantity_inconsistent")
            expected = (
                "FILLED"
                if quantity and quantity == requested
                else "PARTIAL"
                if 0 < quantity < requested
                else None
            )
            if (status in {"FILLED", "PARTIAL"} and status != expected) or (
                status not in {"FILLED", "PARTIAL"} and quantity
            ):
                issue(label, "status_quantity_inconsistent")
            if side == "BUY" and (requested % 100 or quantity % 100):
                issue(label, "buy_quantity_not_lot")
        if status in {"SKIPPED_CASH", "MISSED_LIMIT"} and (side != "BUY" or session != "OPEN"):
            issue(label, "status_side_inconsistent")
        if status == "DEFERRED_STOP_LOW" and side != "SELL":
            issue(label, "status_side_inconsistent")
        declared_fill = status in {"FILLED", "PARTIAL"} or quantity is not None and quantity > 0
        if declared_fill:
            fills += 1
            price = number(row, "exec_price", label, positive=True)
            slip = number(row, "slip_bp", label)
            commission = number(row, "commission_yen", label, nonnegative=True)
            quote = number(row, "board_quote_price", label, positive=True)
            depth = number(row, "board_quote_qty", label, integer=True, positive=True)
            if strategy not in slip_values:
                unknown_fill = True
            if quantity is not None and depth is not None and quantity > depth:
                issue(label, "fill_exceeds_displayed_quantity")
            if price is not None and quote is not None and abs(price - quote) > TOLERANCE:
                issue(label, "fill_quote_price_mismatch")
            if price is not None and limit is not None and side == "BUY" and price > limit:
                issue(label, "buy_above_limit")
            if (
                price is not None
                and reference is not None
                and slip is not None
                and side in {"BUY", "SELL"}
            ):
                expected_slip = (
                    (price - reference) / reference * 10000 * (1 if side == "BUY" else -1)
                )
                if abs(slip - expected_slip) > TOLERANCE:
                    issue(label, "slip_price_inconsistent")
            if price is not None and quantity is not None and commission is not None:
                if abs(commission - (10 + price * quantity / 2000)) > TOLERANCE:
                    issue(label, "commission_inconsistent")
            if strategy in slip_values:
                if slip is not None and len(issues) == before:
                    slip_values[strategy].append(slip)
                else:
                    slip_complete[strategy] = False
        else:
            price = number(row, "exec_price", label, optional=True)
            slip = number(row, "slip_bp", label, optional=True)
            commission = number(row, "commission_yen", label, optional=True, nonnegative=True)
            if price is not None or slip is not None or commission not in (None, 0):
                issue(label, "unfilled_price_or_cost")
            if quantity is None or status not in STATUSES:
                unknown_fill = True
        valid_row = len(issues) == before
        if is_d:
            d_complete &= valid_row
            d_filled += status == "FILLED" and valid_row
        if stamp:
            by_day[stamp].append(
                dict(
                    strategy=strategy,
                    side=side,
                    session=session,
                    quantity=quantity,
                    price=price,
                    commission=commission,
                    status=status,
                    valid=valid_row,
                )
            )
    all_days = set(gates) | set(accounts) | set(by_day)
    if not all_days:
        issue("period", "no_daily_evidence")
    previous_cash = None
    previous_day = None
    if opening_cash is not None:
        if isinstance(opening_cash, bool):
            issue("period", "opening_cash_invalid")
        else:
            previous_cash = number(
                {"opening_cash": str(opening_cash)}, "opening_cash", "period", nonnegative=True
            )
            if previous_cash is not None:
                previous_day = "opening_cash"
    for stamp in sorted(all_days):
        label = f"day[{stamp}]"
        daily, gate_row, account_row = by_day[stamp], gates.get(stamp), accounts.get(stamp)
        if gate_row is None:
            issue(label, "gate_missing")
        else:
            count = number(gate_row, "d_final_order_count", label, integer=True, nonnegative=True)
            actual = sum(
                r["strategy"] == "D"
                and r["side"] == "BUY"
                and r["session"] == "OPEN"
                and r["status"] != "SKIPPED_CASH"
                for r in daily
            )
            if count is not None and count != actual:
                issue(label, "d_final_order_count_mismatch")
        if account_row is None:
            issue(label, "account_missing")
            previous_cash = None
            continue
        if text(account_row, "valuation_status", label) != "CONFIRMED":
            issue(label, "account_unconfirmed")
        numbers = {
            field: number(account_row, field, label, nonnegative=field != "cash_recon_diff_yen")
            for field in (
                "open_cash_before_buy",
                "d_buy_used_cash",
                "v_buy_used_cash",
                "intraday_close_sell_cash",
                "ending_cash",
                "cash_recon_diff_yen",
            )
        }
        if (
            numbers["cash_recon_diff_yen"] is not None
            and abs(numbers["cash_recon_diff_yen"]) > CASH_TOLERANCE
        ):
            issue(label, "cash_recon_diff_nonzero")
        flow_fields = (
            "open_cash_before_buy",
            "d_buy_used_cash",
            "v_buy_used_cash",
            "intraday_close_sell_cash",
        )
        if all(numbers[field] is not None for field in (*flow_fields, "ending_cash")):
            expected_cash = (
                numbers["open_cash_before_buy"]
                - numbers["d_buy_used_cash"]
                - numbers["v_buy_used_cash"]
                + numbers["intraday_close_sell_cash"]
            )
            if abs(numbers["ending_cash"] - expected_cash) > CASH_TOLERANCE:
                issue(label, "daily_cash_identity_mismatch")
            if (
                numbers["open_cash_before_buy"]
                - numbers["d_buy_used_cash"]
                - numbers["v_buy_used_cash"]
                < -CASH_TOLERANCE
            ):
                issue(label, "opening_cash_overdraft")
        if all(row["valid"] for row in daily):
            cashflows = dict(
                d_buy_used_cash=Fraction(0),
                v_buy_used_cash=Fraction(0),
                intraday_close_sell_cash=Fraction(0),
            )
            opening_sales = Fraction(0)
            for row in daily:
                if not row["quantity"]:
                    continue
                gross = row["price"] * row["quantity"]
                if row["side"] == "BUY":
                    cashflows[
                        "d_buy_used_cash" if row["strategy"] == "D" else "v_buy_used_cash"
                    ] += gross + row["commission"]
                elif row["session"] == "OPEN":
                    opening_sales += gross - row["commission"]
                else:
                    cashflows["intraday_close_sell_cash"] += gross - row["commission"]
            for field, expected in cashflows.items():
                if numbers[field] is not None and abs(numbers[field] - expected) > CASH_TOLERANCE:
                    issue(label, f"{field}_orders_mismatch")
            if previous_cash is not None and numbers["open_cash_before_buy"] is not None:
                if (
                    abs(numbers["open_cash_before_buy"] - previous_cash - opening_sales)
                    > CASH_TOLERANCE
                ):
                    issue(label, f"opening_sell_cash_mismatch:previous_day={previous_day}")
            elif previous_day is None:
                limitations.append(
                    f"{stamp}:first_day_open_sales_not_independently_reconciled_without_prior_cash"
                )
        previous_cash, previous_day = numbers["ending_cash"], stamp
    rate = Fraction(d_filled, d_count) if d_count and d_complete else None
    means = {
        s: sum(values, Fraction(0)) / len(values)
        if values and slip_complete[s] and not unknown_fill
        else None
        for s, values in slip_values.items()
    }
    all_slips = slip_values["D"] + slip_values["V"]
    avg = (
        sum(all_slips, Fraction(0)) / len(all_slips)
        if all_slips and all(slip_complete.values()) and not unknown_fill
        else None
    )
    p95 = None
    if avg is not None:
        ordered = sorted(all_slips)
        position = Fraction(95, 100) * (len(ordered) - 1)
        lower = position.numerator // position.denominator
        upper = min(lower + 1, len(ordered) - 1)
        p95 = ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)
    valid = not issues
    return dict(
        valid=valid,
        issues=issues,
        limitations=limitations,
        d_count=d_count,
        d_filled=d_filled,
        d_rate=float(rate) if rate is not None else None,
        fill_ok=valid and rate is not None and rate >= Fraction(4, 5),
        fills=fills,
        avg_bp=float(avg) if avg is not None else None,
        p95_bp=float(p95) if p95 is not None else None,
        d_bp=float(means["D"]) if means["D"] is not None else None,
        v_bp=float(means["V"]) if means["V"] is not None else None,
        slip_ok=valid and avg is not None and avg <= 30,
    )
