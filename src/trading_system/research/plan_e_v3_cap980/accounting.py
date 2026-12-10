"""Independent cap-account reconciliation around the verified credit trade journal."""

import copy

from ..plan_e_v3 import accounting as base
from . import capital

interest, trade_type = base.interest, base.trade_type
maturity, maturity_due = base.maturity, base.maturity_due


def metrics(state, cfg):
    values = base.metrics(state, cfg)
    entry_collateral = values["collateral_value"] - state["cash"] + capital.usable_cash(state)
    principal = values["margin_notional"]
    values.update(
        entry_collateral_value=entry_collateral,
        entry_maint_ratio=entry_collateral / principal if principal else None,
        effective_equity=capital.effective_equity(state, cfg),
        usable_cash=capital.usable_cash(state),
        total_wealth=state["nav"] + state.get("cumulative_withdrawn", 0),
    )
    return values


def reconcile(day, old, new, orders, flows, cfg):
    if flows.get("v_buy_used_cash", 0) > capital.usable_cash(old) + 1e-6:
        raise ValueError("cap980_locked_cash_used_for_purchase")
    trade_state = copy.deepcopy(new)
    # A caller retrying this same object must not count the cash transfer twice.
    if trade_state.get("capital_last_close") == day:
        previous = trade_state["capital_last_close_audit"]
        trade_state["cash"] = previous["prewithdraw_cash"]
        trade_state["nav"] = previous["prewithdraw_equity"]
    trade_audit = base.reconcile(day, old, trade_state, orders, flows, cfg)
    final, capital_audit = capital.apply_close(
        day,
        old,
        trade_state,
        orders,
        cfg,
        flows.get("trading_calendar", []),
        flows.get("withdrawal_plan"),
    )
    values = metrics(final, cfg)
    final.update({k: v for k, v in values.items() if k != "nav"})
    audit = dict(trade_audit, **values)
    audit.update(
        capital_audit,
        ending_cash=final["cash"],
        ending_equity=final["nav"],
        equity_peak=final["peak"],
        risk_state=final["risk_state"],
        halt_active=final["halt_active"],
        halt_ref_peak=final["halt_ref_peak"],
        cash_recon_diff_yen=0.0,
    )
    new.clear()
    new.update(final)
    return audit
