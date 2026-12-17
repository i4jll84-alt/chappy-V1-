"""Select the independently frozen account used by the shared V1 entry points."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime

from .. import plan_e_sor as sor
from . import forward, store
from .monitor import before_evening


def present(project):
    return forward.present(project)


def engine(project):
    if present(project):
        return forward
    from .. import plan_e_forward

    return plan_e_forward


def scheduled(project, *, now=None):
    return engine(project).scheduled(project, now=now)


def pending(project, day):
    selected = engine(project)
    return (
        selected.present(project)
        and not (selected.journal.roots(project)[0] / "sessions" / day / "decision.json").is_file()
    )


def fills(project, day, now, *, store=store, forward=forward):
    book, _ = store.roots(project)
    uri = (book / "ledger.sqlite").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        store.get_state(db)
        close = forward.event(db, "closes", day)
        if not close or datetime.fromisoformat(close["recorded_at"]) > now:
            return None
        if close["config_hash"] != store.CONFIG_HASH:
            raise ValueError("plan_e_close_config_mismatch")
        return [
            (
                row["code"][:4],
                "買い約定" if row["side"] == "BUY" else "売り約定",
                row["filled_qty"],
                row["exec_price"],
            )
            for row in close["orders"]
            if row["filled_qty"] and row["paper_only"]
        ]


def status(project, *, store=store, identity=None):
    book, out = store.roots(project)
    row = (
        dict(identity)
        if identity
        else dict(
            adapter="plan_e_v2",
            name="楽天RSS・現物ペーパー",
            version="v1-plan-e-v2-frozen",
            display_name="E（D改40%＋V3 60%・逆風時半減）",
            capital=5_000_000,
            execution_model="rakuten_rss_paper",
        )
    )
    now = datetime.now(forward.JST)
    if sor.active(now.date().isoformat()):
        row.update(
            name=row["name"].replace("楽天RSS", "三菱UFJ・SOR模擬"), execution_model=sor.MODEL
        )
    try:
        state = json.loads((book / "state.json").read_bytes())
        batch = json.loads((book / "batch-status.json").read_bytes())
        if state["config_hash"] != store.CONFIG_HASH:
            raise ValueError("plan_e_ledger_config_mismatch")
        row.update(batch)
        row.update(
            {
                key: state[key]
                for key in ("cash", "nav", "positions", "last_mark", "risk_state", "halt_active")
            }
        )
        if identity:
            row.update(
                {
                    k: state.get(k)
                    for k in (
                        "maint_ratio",
                        "margin_notional",
                        "total_accrued_interest",
                        "spot_market_value",
                        "margin_unrealized_pnl",
                    )
                }
            )
        row["drawdown_pct"] = 100 * (state["nav"] / state["peak"] - 1)
        row["invested_pct"] = 100 * (1 - state["cash"] / state["nav"]) if state["nav"] else None
        if identity and identity.get("capital_managed"):
            row.update(
                {
                    key: state[key]
                    for key in (
                        "equity_cap",
                        "hwm_equity",
                        "locked_withdrawal_cash",
                        "dd_peak_equity",
                        "cumulative_withdrawn",
                        "effective_equity",
                        "usable_cash",
                        "total_wealth",
                    )
                }
            )
            row["drawdown_pct"] = (
                100 * (state["nav"] / state["dd_peak_equity"] - 1)
                if state["dd_peak_equity"]
                else None
            )
        if identity and state["nav"]:
            gross = state["spot_market_value"] + state["margin_notional"]
            row["invested_pct"] = 100 * gross / state["nav"]
        row["holdings_date"] = state["last_mark"]
        if (out / "monitor_status.json").is_file():
            monitor = json.loads((out / "monitor_status.json").read_bytes())
            row["monitor"] = monitor.get("latest")
            row["alerts"] = monitor.get("messages", [])
            # A window can stay open past the deadline without another export.
            if wait := monitor.get("close_wait"):
                latest = row["monitor"] or {}
                if (
                    wait["code"] == "VALUATION_PENDING"
                    and latest.get("valuation_status") == "AWAITING_CLOSE"
                    and row.get("status") == "waiting_close"
                    and row.get("next_entry") == latest.get("trade_date") == wait["trade_date"]
                    and not row.get("first_unresolved")
                    and row.get("gate_errors") == 0
                    and row.get("jsf_ready_at_0815") is True
                    and before_evening(wait["trade_date"], now)
                ):
                    row["close_wait"] = wait["message"]
                else:
                    row["alerts"].append(wait["message"])
        if row.get("first_unresolved"):
            row["issue"] = "照合待ち " + row["first_unresolved"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        row.update(
            status="needs_review",
            issue="プランE改の台帳を確認できません (" + type(exc).__name__ + ")",
        )
    return row
