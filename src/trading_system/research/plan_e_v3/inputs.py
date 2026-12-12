"""Use v2's prospective selection, with additional D-only credit eligibility checks."""

from datetime import date

from trading_system.research.daytrade_universe import calendar_days, dated_inputs

from .. import plan_e_sor as sor
from ..plan_e_v2 import inputs as frozen
from . import restrictions
from .restrictions import capture_if_due

prepare_quarter = frozen.prepare_quarter
__all__ = ["capture_if_due", "prepare", "prepare_quarter"]


def prepare(project, signal, target, cutoff, state, cfg):
    doc = frozen.prepare(project, signal, target, cutoff, state, cfg)
    gate = doc["gate"]
    # A gap in the dated exchange calendar must not silently become a settlement deadline.
    try:
        flags, refs = calendar_days(
            project / "data/jquants", date.fromisoformat(target), cutoff, future_days=210
        )
        doc["trading_calendar"] = sorted(d for d, f in flags.items() if f in ("1", "2"))
        doc["refs"].extend(refs)
    except frozen.ERRORS as exc:
        doc["trading_calendar"] = []
        doc["errors"].append({"strategy": "D", "reason": "credit_calendar_missing:" + str(exc)})
    guard = None
    if gate.get("regime_headwind") is None or gate["regime_headwind"]:
        guard = "headwind" if gate.get("regime_headwind") else "unknown_regime"
    elif state.get("margin_notional", 0) and (
        state.get("maint_ratio") is None
        or state["maint_ratio"] < cfg["margin"]["min_maint_ratio_for_new_entry"]
    ):
        guard = "prior_maintenance_below_100"
    elif not doc["trading_calendar"]:
        guard = "credit_calendar_missing"
    gate.update(d_margin_guard=guard, margin_screen="no_candidate", d_excluded_margin=0)
    if guard:
        doc["d_orders"] = []
        gate["margin_screen"] = "blocked_by_guard"
    if not doc["d_orders"]:
        return doc
    try:
        blocked, receipt = {}, {}
        if not sor.active(target):
            published, blocked, receipt = restrictions.read(project, target, cutoff)
            if not signal <= published <= target:
                raise ValueError("broker_restriction_publication_stale:" + published)
            doc["refs"].append({"dataset": "rakuten_standard_margin_restrictions", **receipt})
        _, master, refs = dated_inputs(project / "data/jquants", [signal], cutoff)
        doc["refs"].extend(refs)
        accepted, excluded = [], []
        for order in doc["d_orders"]:
            code = order["code"]
            row = master.get(code, {})
            if (
                row.get("Date") != signal
                or row.get("Mkt") not in ("0111", "0112", "0113")
                or str(row.get("Mrgn")) not in ("1", "2")
            ):
                reason = ["standard_margin_ineligible_or_unconfirmed"]
            else:
                reason = blocked.get(code, [])
            if reason:
                excluded.append(dict(code=code, reasons=reason))
            else:
                accepted.append(
                    dict(
                        order,
                        margin_eligible=True,
                        margin_master_date=signal,
                        margin_class=str(row["Mrgn"]),
                        restriction_sha256=receipt.get("sha256"),
                    )
                )
        doc.update(d_orders=accepted, margin_exclusions=excluded)
        gate.update(
            margin_screen="mufg_check_at_execution" if sor.active(target) else "checked",
            d_excluded_margin=len(excluded),
        )
    except frozen.ERRORS + (KeyError,) as exc:
        doc["d_orders"] = []
        doc["d_ready"] = False
        gate["margin_screen"] = "unconfirmed"
        doc["errors"].append(dict(strategy="D", reason="margin_evidence_unavailable:" + str(exc)))
    return doc
