"""Cap account using the same read-only RSS execution and board-depth engine."""

import copy

from ..plan_e_v3 import execution as base
from . import accounting, capital

PlanEReview, fee, shared = base.PlanEReview, base.fee, base.shared


def settle(project, decision, state, close_frame, cfg):
    dec = copy.deepcopy(decision)
    plan = capital.merge_plan(state.get("withdrawal_plan"), dec.get("withdrawal_plan"))
    if plan and plan.get("suppress_v_buys"):
        dec["v_orders"] = []
    result, orders, audit, flows, evidence = base.settle(
        project,
        dec,
        state,
        close_frame,
        cfg,
        accountant=accounting,
        capital_policy=capital,
    )
    flows["trading_calendar"] = list(dec.get("trading_calendar", []))
    if plan:
        flows["withdrawal_plan"] = copy.deepcopy(plan)
    evidence.append(
        dict(
            kind="cap980_cash_isolation",
            locked_withdrawal_cash=state.get("locked_withdrawal_cash", 0),
            effective_equity=capital.effective_equity(state, cfg),
            usable_cash=capital.usable_cash(state),
        )
    )
    return result, orders, audit, flows, evidence


execute = settle
