"""Settle the two funding types from the same paper-only preopen decision."""

from .. import plan_e_sor as sor
from ..plan_e_store import check, risk
from ..plan_e_v2 import execution as spot
from ..plan_e_v2 import store
from ..plan_e_v3 import accounting
from ..plan_e_v3 import execution as margin


def credit_position(p):
    if p.get("trade_type") not in ("SPOT", "MARGIN_LONG") or (
        p["strategy"] == "V" and p["trade_type"] != "SPOT"
    ):
        raise ValueError("invalid_cash_first_funding")
    return p["trade_type"] == "MARGIN_LONG"


def marked(positions):
    return sum(p["shares"] * p["mark"] for p in positions)


def metrics(state, cfg):
    proxy = [p if credit_position(p) else dict(p, strategy="V") for p in state["positions"]]
    return accounting.metrics(dict(state, positions=proxy), cfg)


def settle(project, doc, old, bars, cfg):
    """Partition D by funding. Keep a single real cash balance across the two simulations."""
    today = doc["target"]
    if not sor.active(today):
        raise ValueError("SOR observations required")
    for o in doc["d_orders"]:
        if o.get("funding") not in ("cash", "margin") or (
            o["funding"] == "margin" and not o.get("margin_eligible")
        ):
            raise ValueError("missing_funding_eligibility")
        if o.get("sor_preopen_max_qty") != o["shares"]:
            raise ValueError("missing_preopen_limit")
    cash_positions = [p for p in old["positions"] if not credit_position(p)]
    credit_positions = [p for p in old["positions"] if credit_position(p)]
    d_cash = [o for o in doc["d_orders"] if o["funding"] == "cash"]
    d_margin = [o for o in doc["d_orders"] if o["funding"] == "margin"]
    cash_codes = {p["code"] for p in cash_positions + d_cash + doc["v_orders"]}
    margin_codes = {p["code"] for p in credit_positions + d_margin}
    for action in doc.get("corporate_actions", []):
        for codes in (cash_codes, margin_codes):
            if action["code"] in codes and action.get("new_code"):
                codes.add(action["new_code"])
    if cash_codes & margin_codes:
        raise ValueError("overlapping_board_depth_review")
    spot_config = dict(cfg, account="cash", margin={})
    spot_open = dict(old, positions=cash_positions)
    spot_dec = dict(doc, d_orders=d_cash)
    s, orders, audit, flows, evidence = spot.settle(project, spot_dec, spot_open, bars, spot_config)
    store.reconcile(today, spot_open, s, orders, flows, spot_config)
    for order in orders:
        order["trade_type"] = "SPOT"
        order["interest_yen"] = 0.0
        order["cash_effect_yen"] = (order.get("exec_price") or 0) * order["filled_qty"] * (
            1 if order["side"] == "SELL" else -1
        ) - (order.get("commission_yen") or 0)
    for p in s["positions"]:
        p["trade_type"] = "SPOT"
    # Credit may not use the proceeds or depth of a simultaneous cash sale.
    sold = any(
        o["side"] == "SELL" and o["session_type"] == "OPEN" and o["filled_qty"] for o in orders
    )
    if sold and d_margin:
        evidence.append(dict(kind="simultaneous_sale_block", codes=[o["code"] for o in d_margin]))
        d_margin = []
    new = dict(old, cash=s["cash"], positions=s["positions"])
    if credit_positions or d_margin:
        # Conservative collateral proxy, with spot purchases valued at the haircut.
        spend = flows["d_buy_used_cash"] + flows["v_buy_used_cash"]
        collateral = (
            old["cash"]
            - spend
            + (marked(cash_positions) + spend) * cfg["margin"]["collateral_haircut"]
        )
        before = dict(old, positions=credit_positions, cash=collateral)
        credit_dec = dict(doc, d_orders=d_margin, v_orders=[], v_sell=[], v_audit=[])
        m, logs, _, mflows, ev = margin.settle(project, credit_dec, before, bars, cfg)
        accounting.reconcile(today, before, m, logs, mflows, cfg)
        new["cash"] += m["cash"] - collateral
        new["positions"] = s["positions"] + m["positions"]
        orders.extend(logs)
        evidence.extend(
            e for e in ev if e not in evidence or e.get("kind") != "observed_corporate_action"
        )
        flows["credit"] = mflows
    if new["cash"] < -1e-6:
        raise ValueError("negative_paper_cash")
    return new, orders, audit, flows, evidence


def reconcile(day, old, new, orders, flows, cfg):
    store.validate_orders(day, orders)
    if any(not o["paper_only"] for o in orders):
        raise ValueError("paper_only")
    cash = old["cash"]
    for o in orders:
        if not o["filled_qty"]:
            continue
        check(o["commission_yen"], sor.expected_commission(day, o, cfg), "fee")
        if o["trade_type"] == "MARGIN_LONG":
            cash += o["cash_effect_yen"]
        else:
            cash += (
                o["exec_price"] * o["filled_qty"] * (1 if o["side"] == "SELL" else -1)
                - o["commission_yen"]
            )
    if abs(cash - new["cash"]) > 1e-6:
        raise ValueError("combined_cash_discrepancy")

    values = metrics(new, cfg)
    flags, dd, halt_dd = risk(old, values["nav"], cfg)
    new.update(values, **flags, last_mark=day)
    credit = flows.get("credit", {})
    spot_sales = flows["open_cash_before_buy"] - old["cash"]
    return dict(
        trade_date=day,
        prev_equity=old["nav"],
        open_cash_before_buy=old["cash"],
        d_buy_used_cash=flows["d_buy_used_cash"],
        v_buy_used_cash=flows["v_buy_used_cash"],
        open_sell_cash_reserved=spot_sales + credit.get("open_sell_cash_reserved", 0),
        intraday_close_sell_cash=flows["intraday_close_sell_cash"]
        + credit.get("intraday_close_sell_cash", 0),
        margin_realized_pnl=credit.get("margin_realized_pnl", 0),
        margin_interest_paid=credit.get("margin_interest_paid", 0),
        margin_fees_paid=credit.get("margin_fees_paid", 0),
        ending_cash=cash,
        cash_recon_diff_yen=0.0,
        d_market_value=marked([p for p in new["positions"] if p["strategy"] == "D"]),
        v_market_value=marked([p for p in new["positions"] if p["strategy"] == "V"]),
        ending_equity=new["nav"],
        equity_peak=new["peak"],
        drawdown_pct=dd,
        risk_state=new["risk_state"],
        halt_active=new["halt_active"],
        halt_ref_peak=new["halt_ref_peak"],
        halt_ref_drawdown_pct=halt_dd,
        valuation_status="CONFIRMED",
        pending_board=sum(o["fill_status"] == "PENDING_BOARD" for o in orders),
        **values,
    )
