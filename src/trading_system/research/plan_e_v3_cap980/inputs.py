"""Freeze a ranking-informed funding plan from the confirmed signal-close ledger."""

from copy import deepcopy

from ..plan_e_v3 import inputs as hybrid


def prepare(project, signal, target, cutoff, state, cfg):
    sizing_state = dict(state, nav=state["effective_equity"])
    doc = hybrid.prepare(project, signal, target, cutoff, sizing_state, cfg)
    gate = doc["gate"]
    if state["margin_notional"] and (
        state.get("entry_maint_ratio") is None
        or state["entry_maint_ratio"] < cfg["margin"]["min_maint_ratio_for_new_entry"]
    ):
        gate.update(
            d_margin_guard="prior_unlocked_maintenance_below_100", margin_screen="blocked_by_guard"
        )
        doc["d_orders"] = []
    gate.update(
        effective_equity=state["effective_equity"],
        locked_withdrawal_cash=state["locked_withdrawal_cash"],
    )
    return doc


def funding_plan(quarter, state, cfg, signal, target):
    if not quarter["v_ready"]:
        return quarter
    v = {p["code"]: p for p in state["positions"] if p["strategy"] == "V"}
    normal = set(quarter["v_sell"]) | {code for code, p in v.items() if p.get("sell_next_open")}
    keep = [code for code in quarter["v_ranked_codes"] if code in v and code not in normal]
    if set(keep) != v.keys() - normal or not normal.issubset(v):
        raise ValueError("cap980_quarter_holdings_not_ranked")
    factor = cfg["capital_management"]["forced_sell_safety_factor"]
    projected = state["cash"] + sum(v[c]["mark"] * v[c]["shares"] * factor for c in sorted(normal))
    lock = state["locked_withdrawal_cash"]
    forced = []
    while projected < lock and keep:
        code = keep.pop()
        forced.append(code)
        projected += v[code]["mark"] * v[code]["shares"] * factor
    quarter["v_sell"] = sorted(normal | set(forced))
    if forced:
        quarter["v_orders"] = []
    for key in ("v_audit", "v_candidate_audit"):
        for item in quarter.get(key, []):
            if item["code"] in forced:
                item.update(action="DROP_SELL", cash_management_reason="withdrawal_cash")
            elif forced and item["action"] == "NEW_BUY":
                item.update(action="SKIP_WITHDRAWAL", cash_management_reason="withdrawal_cash")
    quarter["withdrawal_plan"] = dict(
        signal=signal,
        target=target,
        keep_by_rank=keep,
        normal_sell=sorted(normal),
        forced_sell=forced,
        projected_cash=projected,
        locked_withdrawal_cash=lock,
        suppress_v_buys=bool(forced),
    )
    return quarter


def prepare_quarter(project, signal, target, asof, state, cfg):
    sizing = dict(state, nav=state["effective_equity"])
    q = hybrid.prepare_quarter(project, signal, target, asof, sizing, cfg)
    return funding_plan(deepcopy(q), state, cfg, signal, target)
