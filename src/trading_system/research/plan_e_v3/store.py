"""Separate ledger identity, paper-risk settings and audit exports for Plan E v3."""

from functools import partial

from ..plan_e_store import write_state
from ..plan_e_v2 import store as base
from .accounting import interest, metrics, reconcile

CONFIG_HASH = "688731b7dcbe7b855d36b4a08c5921f99c0d34b2bcb85af32019e20a749dae6b"
config = partial(base.config, filename="plan-e-v3.json", expected_hash=CONFIG_HASH)
get_state = partial(base.get_state, expected_hash=CONFIG_HASH)
resume = partial(base.resume, expected_hash=CONFIG_HASH)
connect = partial(
    base.connect,
    expected_hash=CONFIG_HASH,
    initial_fields={
        "margin_notional": 0.0,
        "maint_ratio": None,
        "total_accrued_interest": 0,
        "margin_unrealized_pnl": 0.0,
        "spot_market_value": 0.0,
    },
)
export_logs = partial(
    base.export_logs,
    expected_hash=CONFIG_HASH,
    files={
        **base.FILES,
        "fwd_daily_gate_log": base.GATE + ["d_margin_guard", "margin_screen", "d_excluded_margin"],
        "fwd_order_execution_log": base.ORDER
        + [
            "trade_type",
            "interest_yen",
            "entry_fee_yen",
            "deferred_entry_fee_yen",
            "cash_effect_yen",
            "realized_pnl_yen",
        ],
        "fwd_account_audit_log": base.ACCOUNT
        + [
            "margin_notional",
            "maint_ratio",
            "spot_market_value",
            "margin_unrealized_pnl",
            "total_accrued_interest",
            "collateral_value",
            "gross_leverage",
            "open_sell_cash_reserved",
            "margin_realized_pnl",
            "margin_interest_paid",
            "margin_fees_paid",
        ],
    },
)
encoded, symbol, validate_orders = base.encoded, base.symbol, base.validate_orders


def roots(project):
    return project / "data/plan-forward/accounts/E_v3", project / "logs/forward_e_v3"


__all__ = [
    "config",
    "connect",
    "get_state",
    "roots",
    "reconcile",
    "resume",
    "write_state",
    "export_logs",
    "encoded",
    "symbol",
    "validate_orders",
    "CONFIG_HASH",
    "interest",
    "metrics",
]
