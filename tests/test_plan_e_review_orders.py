from copy import deepcopy
from decimal import Decimal, localcontext

import pytest

from trading_system.research.plan_e_review_orders import review_orders

DAY = "2027-02-01"


def order(
    index=0,
    strategy="D",
    side="BUY",
    session="OPEN",
    status="FILLED",
    qty=100,
    requested=100,
    slip="10",
    day=DAY,
):
    with localcontext() as context:
        context.prec = 100
        ref = Decimal(1000)
        price = ref * (1 + Decimal(slip) / 10000 * (1 if side == "BUY" else -1))
        fee = 10 + price * qty * Decimal(".0005")
        return dict(
            trade_date=day,
            order_id=f"{day}-{index}",
            strategy=strategy,
            side=side,
            session_type=session,
            code=f"{1000 + index:04d}",
            limit_price="1100" if side == "BUY" else "",
            ref_price=str(ref),
            board_quote_price=str(price) if qty else "",
            board_quote_qty=str(max(100, qty)),
            order_qty=str(requested),
            filled_qty=str(qty),
            fill_status=status,
            exec_price=str(price) if qty else "",
            slip_bp=slip if qty else "",
            commission_yen=str(fee) if qty else "0",
            valuation_status="CONFIRMED",
        )


def inputs(orders, days=None):
    days = days or sorted({r["trade_date"] for r in orders}) or [DAY]
    gates, account, cash = [], [], Decimal(5_000_000)
    for day in days:
        rows = [r for r in orders if r["trade_date"] == day]
        gates.append(
            dict(
                trade_date=day,
                d_final_order_count=str(
                    sum(
                        r["strategy"] == "D"
                        and r["side"] == "BUY"
                        and r["session_type"] == "OPEN"
                        and r["fill_status"] != "SKIPPED_CASH"
                        for r in rows
                    )
                ),
            )
        )
        d = v = opened = later = Decimal(0)
        for r in rows:
            q = Decimal(r["filled_qty"])
            if not q:
                continue
            gross, fee = q * Decimal(r["exec_price"]), Decimal(r["commission_yen"])
            if r["side"] == "BUY":
                if r["strategy"] == "D":
                    d += gross + fee
                else:
                    v += gross + fee
            elif r["session_type"] == "OPEN":
                opened += gross - fee
            else:
                later += gross - fee
        before = cash + opened
        cash = before - d - v + later
        account.append(
            dict(
                trade_date=day,
                open_cash_before_buy=str(before),
                d_buy_used_cash=str(d),
                v_buy_used_cash=str(v),
                intraday_close_sell_cash=str(later),
                ending_cash=str(cash),
                cash_recon_diff_yen="0",
                valuation_status="CONFIRMED",
            )
        )
    return gates, account


def review(rows):
    gate, account = inputs(rows)
    before = deepcopy((rows, gate, account))
    result = review_orders(rows, gate, account)
    assert (rows, gate, account) == before
    return result


def test_d_denominator_skips_cash_partial_is_not_filled():
    rows = [order(i, slip="0") for i in range(4)] + [
        order(4, requested=200, qty=100, status="PARTIAL", slip="0"),
        order(5, qty=0, status="SKIPPED_CASH", slip="0"),
    ]
    result = review(rows)
    assert result["valid"]
    assert (result["d_count"], result["d_filled"], result["d_rate"]) == (5, 4, 0.8)
    assert result["fill_ok"]
    assert result["fills"] == 5


def test_signed_row_equal_slippage_linear_p95_and_sleeves():
    rows = [
        order(0, slip="-20"),
        order(1, slip="10", requested=1000, qty=1000),
        order(2, strategy="V", side="SELL", slip="30"),
        order(3, strategy="V", slip="100", requested=200, qty=100, status="PARTIAL"),
    ]
    result = review(rows)
    assert result["valid"]
    assert result["avg_bp"] == 30
    assert result["p95_bp"] == 89.5
    assert result["d_bp"] == -5
    assert result["v_bp"] == 65
    assert result["slip_ok"]


def test_threshold_uses_unrounded_signed_mean():
    row = order(slip="30.000000000000000000000000001")
    gates, accounts = inputs([row])
    # Preserve exact price/fee arithmetic in cash evidence as well.
    with localcontext() as ctx:
        ctx.prec = 100
        cost = Decimal(row["exec_price"]) * 100 + Decimal(row["commission_yen"])
        accounts[0]["d_buy_used_cash"] = str(cost)
        accounts[0]["ending_cash"] = str(Decimal(5_000_000) - cost)
    result = review_orders([row], gates, accounts)
    assert result["valid"]
    assert result["avg_bp"] == 30
    assert not result["slip_ok"]


@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("valuation_status", "PENDING_REVIEW", "unconfirmed_order"),
        ("filled_qty", "", "filled_qty_missing"),
        ("filled_qty", "100.5", "filled_qty_invalid"),
        ("filled_qty", "-1", "filled_qty_invalid"),
        ("order_qty", "0", "quantity_inconsistent"),
        ("fill_status", "FILLED_UNKNOWN", "fill_status_invalid"),
        ("fill_status", "PARTIAL", "status_quantity_inconsistent"),
        ("slip_bp", "", "slip_bp_missing"),
        ("slip_bp", "NaN", "slip_bp_invalid"),
        ("slip_bp", "Infinity", "slip_bp_invalid"),
        ("slip_bp", "1e9999", "slip_bp_invalid"),
        ("slip_bp", "11", "slip_price_inconsistent"),
        ("board_quote_qty", "99", "fill_exceeds_displayed_quantity"),
        ("board_quote_price", "1002", "fill_quote_price_mismatch"),
        ("commission_yen", "0", "commission_inconsistent"),
        ("session_type", "CLOSE", "prohibited_session"),
        ("code", "72030", "code_invalid"),
    ],
)
def test_invalid_rows_fail_closed(field, value, reason):
    rows = [order()]
    gate, account = inputs(rows)
    rows[0][field] = value
    result = review_orders(rows, gate, account)
    assert not result["valid"]
    assert not result["fill_ok"]
    assert not result["slip_ok"]
    assert any(reason in issue for issue in result["issues"])


def test_missing_slip_cannot_be_silently_excluded_from_mean():
    rows = [order(0, slip="0"), order(1, slip="100")]
    gate, account = inputs(rows)
    rows[1]["slip_bp"] = ""
    result = review_orders(rows, gate, account)
    assert result["fills"] == 2
    assert result["avg_bp"] is None
    assert result["p95_bp"] is None
    assert result["d_bp"] is None


def test_duplicate_order_ids_and_dates_are_detected():
    rows = [order(0), order(1)]
    gate, account = inputs(rows)
    rows[1]["order_id"] = rows[0]["order_id"]
    result = review_orders(rows, gate + gate, account + account)
    assert any("duplicate_order_id" in issue for issue in result["issues"])
    assert any("duplicate_trade_date" in issue for issue in result["issues"])


@pytest.mark.parametrize(
    "strategy,side,session,field",
    [
        ("D", "BUY", "OPEN", "d_buy_used_cash"),
        ("V", "BUY", "OPEN", "v_buy_used_cash"),
        ("D", "SELL", "INTRADAY_STOP", "intraday_close_sell_cash"),
        ("V", "SELL", "CLOSE", "intraday_close_sell_cash"),
    ],
)
def test_missing_execution_row_detected_from_daily_flows(strategy, side, session, field):
    row = order(strategy=strategy, side=side, session=session)
    gate, account = inputs([row])
    result = review_orders([], gate, account)
    assert not result["valid"]
    assert any(field + "_orders_mismatch" in issue for issue in result["issues"])


def test_opening_sale_omission_detected_with_prior_day_cash():
    row = order(strategy="V", side="SELL", day="2027-02-02")
    gate, account = inputs([row], days=[DAY, "2027-02-02"])
    result = review_orders([], gate, account)
    assert any("opening_sell_cash_mismatch" in issue for issue in result["issues"])


def test_first_day_opening_sale_reconciliation_limit_is_explicit():
    result = review([order(strategy="V", side="SELL")])
    assert result["valid"]
    assert result["limitations"]


@pytest.mark.parametrize(
    "field",
    [
        "d_buy_used_cash",
        "v_buy_used_cash",
        "intraday_close_sell_cash",
        "open_cash_before_buy",
        "ending_cash",
        "cash_recon_diff_yen",
    ],
)
def test_blank_daily_flow_is_unknown_even_when_no_orders(field):
    gate, account = inputs([])
    account[0][field] = ""
    result = review_orders([], gate, account)
    assert not result["valid"]
    assert any(field + "_missing" in issue for issue in result["issues"])


def test_blank_d_count_is_unknown_not_zero():
    gate, account = inputs([])
    gate[0]["d_final_order_count"] = ""
    result = review_orders([], gate, account)
    assert not result["valid"]
    assert any("d_final_order_count_missing" in issue for issue in result["issues"])


def test_empty_period_and_confirmed_no_order_period():
    assert not review_orders([], [], [])["valid"]
    result = review([])
    assert result["valid"]
    assert result["d_rate"] is result["avg_bp"] is None
    assert not result["fill_ok"] and not result["slip_ok"]


def test_no_fill_must_not_carry_price_slip_or_fee():
    row = order(qty=0, status="MISSED_LIMIT")
    gate, account = inputs([row])
    row["slip_bp"] = "0"
    result = review_orders([row], gate, account)
    assert not result["valid"]
    assert any("unfilled_price_or_cost" in issue for issue in result["issues"])


def test_missing_gate_and_account_days_are_detected():
    row = order()
    result = review_orders([row], [], [])
    assert any("gate_missing" in issue for issue in result["issues"])
    assert any("account_missing" in issue for issue in result["issues"])


def test_frozen_seed_cash_reconciles_first_day_opening_sale():
    rows = [order(strategy="V", side="SELL")]
    gate, account = inputs(rows)
    result = review_orders(rows, gate, account, opening_cash=5_000_000)
    assert result["valid"]
    assert result["limitations"] == []
    omitted = review_orders([], gate, account, opening_cash=5_000_000)
    assert not omitted["valid"]
    assert any("opening_sell_cash_mismatch" in issue for issue in omitted["issues"])


def test_frozen_seed_cash_checks_mark_only_first_day():
    gate, account = inputs([])
    assert review_orders([], gate, account, opening_cash=5_000_000)["valid"]
    wrong = review_orders([], gate, account, opening_cash=4_999_999)
    assert not wrong["valid"]
    assert any("opening_sell_cash_mismatch" in issue for issue in wrong["issues"])


@pytest.mark.parametrize("opening_cash", ["", "NaN", float("inf"), -1, True])
def test_invalid_initial_cash_is_not_known_zero(opening_cash):
    gate, account = inputs([])
    result = review_orders([], gate, account, opening_cash=opening_cash)
    assert not result["valid"]
    assert any("opening_cash" in issue for issue in result["issues"])


@pytest.mark.parametrize(
    "difference,valid", [("0.01", True), ("-0.01", True), ("0.01001", False), ("-0.01001", False)]
)
@pytest.mark.parametrize("field", ["cash_recon_diff_yen", "ending_cash"])
def test_cash_tolerance_includes_exact_one_sen(difference, valid, field):
    gate, account = inputs([])
    account[0][field] = str(Decimal(account[0][field]) + Decimal(difference))
    result = review_orders([], gate, account, opening_cash=5_000_000)
    assert result["valid"] is valid


@pytest.mark.parametrize("difference,valid", [("0.01", True), ("0.01001", False)])
def test_order_cashflow_uses_one_sen_tolerance(difference, valid):
    rows = [order()]
    gate, account = inputs(rows)
    account[0]["d_buy_used_cash"] = str(
        Decimal(account[0]["d_buy_used_cash"]) + Decimal(difference)
    )
    account[0]["ending_cash"] = str(Decimal(account[0]["ending_cash"]) - Decimal(difference))
    assert review_orders(rows, gate, account, opening_cash=5_000_000)["valid"] is valid


def test_fee_formula_keeps_separate_strict_tolerance():
    rows = [order()]
    gate, account = inputs(rows)
    rows[0]["commission_yen"] = str(Decimal(rows[0]["commission_yen"]) + Decimal("0.00001"))
    result = review_orders(rows, gate, account, opening_cash=5_000_000)
    assert not result["valid"]
    assert any("commission_inconsistent" in issue for issue in result["issues"])
