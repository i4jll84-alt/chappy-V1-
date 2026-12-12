"""Independent state and fee evidence for the cash-first Plan E paper account."""

from functools import partial

from ..plan_e_store import write_state
from ..plan_e_v2 import store as base
from ..plan_e_v3.accounting import interest
from ..plan_e_v3.store import LOG_COLUMNS
from . import CONFIG_FILE, PLAN
from .execution import metrics, reconcile

CONFIG_HASH = "af55df120ff82b49e70746708478b477554f9bd6cf565b3a96e709343726fb2c"
config = partial(base.config, filename=CONFIG_FILE, expected_hash=CONFIG_HASH)
get_state = partial(base.get_state, expected_hash=CONFIG_HASH)
resume = partial(base.resume, expected_hash=CONFIG_HASH)
connect = partial(
    base.connect,
    expected_hash=CONFIG_HASH,
    initial_fields={
        "margin_notional": 0.0,
        "spot_market_value": 0.0,
        "margin_unrealized_pnl": 0.0,
        "total_accrued_interest": 0,
        "maint_ratio": None,
    },
)
export_logs = partial(base.export_logs, expected_hash=CONFIG_HASH, files=LOG_COLUMNS)
symbol, encoded, validate_orders = base.symbol, base.encoded, base.validate_orders


def roots(project):
    return project / "data/plan-forward/accounts" / PLAN, project / "logs/forward_e_cash_first"


__all__ = [
    "write_state",
    "interest",
    "metrics",
    "reconcile",
    "config",
    "get_state",
    "resume",
    "connect",
    "export_logs",
    "symbol",
    "encoded",
    "validate_orders",
    "roots",
    "CONFIG_HASH",
]
