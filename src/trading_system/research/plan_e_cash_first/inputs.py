"""Preserve V cash and determine each D order's funding before observing any fills."""

from datetime import date

from trading_system.research.daytrade_universe import calendar_days, dated_inputs

from .. import plan_e_sor as sor
from ..plan_e_v2 import inputs as base

prepare_quarter = base.prepare_quarter


def prepare(project, signal, target, cutoff, state, cfg):
    doc = base.prepare(project, signal, target, cutoff, state, cfg)
    gate = doc["gate"]
    gate.update(margin_screen="no_candidate", d_excluded_margin=0)
    doc["trading_calendar"] = []
    if not sor.active(target) or target < cfg["first_session"]:
        raise ValueError("cash_first_outside_sor_period")
    if gate.get("regime_headwind") is not False:
        doc["d_orders"] = []
    if doc["d_orders"] or state.get("margin_notional"):
        try:
            dates, refs = calendar_days(
                project / "data/jquants", date.fromisoformat(target), cutoff, future_days=210
            )
            doc["trading_calendar"] = sorted(d for d, f in dates.items() if f in ("1", "2"))
            doc["refs"].extend(refs)
            if doc["d_orders"]:
                _, master, refs = dated_inputs(project / "data/jquants", [signal], cutoff)
                doc["refs"].extend(refs)
                for order in doc["d_orders"]:
                    row = master.get(order["code"], {})
                    order["margin_eligible"] = bool(
                        doc["trading_calendar"]
                        and row.get("Date") == signal
                        and row.get("Mkt") in ("0111", "0112", "0113")
                        and str(row.get("Mrgn")) in ("1", "2")
                    )
                    order["margin_master_date"] = row.get("Date")
                    order["margin_class"] = str(row.get("Mrgn"))
                gate["margin_screen"] = "mufg_check_at_execution"
        except base.ERRORS + (KeyError,) as exc:
            for order in doc["d_orders"]:
                order["margin_eligible"] = False
            gate["margin_screen"] = "unconfirmed"
            doc["errors"].append(dict(strategy="D", reason="credit_evidence_missing:" + str(exc)))
    return doc


def freeze_funding(doc, state, cfg):
    # Called after combining the prior evening's V selection with morning exclusions.
    gate = doc["gate"]
    off = gate.get("regime_headwind")
    v = [p for p in state["positions"] if p["strategy"] == "V"]
    d = [p for p in state["positions"] if p["strategy"] == "D"]
    d_used = sum(
        p["shares"] * (p["entry_price"] if p["trade_type"] == "MARGIN_LONG" else p["mark"])
        for p in d
    )
    v_used = sum(p["shares"] * p["mark"] for p in v)
    cash = state["cash"]
    room = max(0, doc["v_capital"] - v_used)
    unit = doc["v_capital"] / cfg["v"]["slots"]
    reserve = min(cash, room, unit * len(doc["v_orders"]))
    gross = max(
        0,
        state["nav"] * (0.4 if off else cfg["allocation"]["max_gross_leverage"]) - d_used - v_used,
    )
    left = max(0, state["nav"] * cfg["d_weight"] - d_used)
    ok = (
        not state.get("margin_notional")
        or (state.get("maint_ratio") or 0) >= cfg["margin"]["min_maint_ratio_for_new_entry"]
    )
    blocked = {p["code"] for p in v} | {o["code"] for o in doc["v_orders"]}
    doc["reserved_v"] = reserve
    doc["funding_log"] = []
    buys = []
    for o in doc["d_orders"]:
        cost = o["limit_price"] * o["shares"]
        amount = o["reserve"]
        code = o["code"]
        method = "skip"
        if off is False and not state["halt_active"] and amount <= left and cost <= gross:
            if amount <= cash - reserve:
                method = "cash"
                cash -= amount
            elif ok and o.get("margin_eligible") and code not in blocked:
                method = "margin"
            else:
                gate["d_excluded_margin"] = gate.get("d_excluded_margin", 0) + 1
            if method != "skip":
                left -= amount
                gross -= cost
                buys.append(dict(o, funding=method, sor_preopen_max_qty=o["shares"]))
        doc["funding_log"].append(dict(code=code, method=method, amount=amount))
    doc["d_orders"] = buys
    # Cap V against unreserved cash and prior holdings. Never enlarge after a failed fill.
    credit_codes = {p["code"] for p in d if p["trade_type"] == "MARGIN_LONG"}
    doc["v_orders"] = [o for o in doc["v_orders"] if o["code"] not in credit_codes]
    v_state = dict(state, cash=cash, positions=v, nav=state["nav"])
    v_doc = dict(doc, d_orders=[])
    caps = sor.preopen_caps(v_doc, v_state, cfg)
    for o in doc["v_orders"]:
        qty = caps["V", o["code"]]
        unit_cost = cfg["lot"] * o["limit_price"]
        o["sor_preopen_max_qty"] = (
            min(qty, int(gross // unit_cost) * cfg["lot"]) if off is not None else 0
        )
        gross = max(0, gross - o["sor_preopen_max_qty"] * o["limit_price"])
