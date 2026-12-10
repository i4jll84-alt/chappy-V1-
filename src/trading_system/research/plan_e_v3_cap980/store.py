"""Durable, independent cap980 journal and rebuildable capital-movement reports."""

import csv
import io
import json
import math
from datetime import date, datetime, timedelta
from functools import partial

import pyarrow.parquet as pq

from trading_system.research.daytrade_universe import calendar_days
from trading_system.storage.store import atomic_write

from ..plan_e_v2 import store as base
from ..plan_e_v3 import store as hybrid
from ..plan_e_v3.accounting import interest, metrics
from . import CONFIG_FILE, PLAN, capital
from .accounting import reconcile

CONFIG_HASH = "33cdbfdbe5faa9fe3ec60f1ea51fb96638f2f2b671bb619cbd1afb23ccfc14a7"
config = partial(base.config, filename=CONFIG_FILE, expected_hash=CONFIG_HASH)
get_state = partial(base.get_state, expected_hash=CONFIG_HASH)
resume = partial(base.resume, expected_hash=CONFIG_HASH)
encoded, symbol, validate_orders, write_state = (
    base.encoded,
    base.symbol,
    base.validate_orders,
    base.write_state,
)

CAPITAL_FIELDS = """equity_cap hwm_equity locked_withdrawal_cash dd_peak_equity cumulative_withdrawn
effective_equity usable_cash total_wealth new_withdrawal actual_withdraw entry_maint_ratio
unsettled_sell_cash settled_cash_available forced_withdrawal_sale_count
forced_withdrawal_quarter_count""".split()
COLUMNS = dict(hybrid.LOG_COLUMNS)
COLUMNS["fwd_account_audit_log"] = [*COLUMNS["fwd_account_audit_log"], *CAPITAL_FIELDS]
COLUMNS["fwd_daily_gate_log"] = [
    *COLUMNS["fwd_daily_gate_log"],
    "effective_equity",
    "locked_withdrawal_cash",
]
COLUMNS["fwd_v3_rebalance_log"] = [*COLUMNS["fwd_v3_rebalance_log"], "cash_management_reason"]


def roots(project):
    return project / "data/plan-forward/accounts" / PLAN, project / "logs/forward_e_v3_cap980"


def initial_fields(cfg):
    return dict(
        margin_notional=0.0,
        maint_ratio=None,
        total_accrued_interest=0,
        margin_unrealized_pnl=0.0,
        spot_market_value=0.0,
        **capital.initial_fields(cfg),
    )


def connect(book, cfg):
    return base.connect(book, cfg, expected_hash=CONFIG_HASH, initial_fields=initial_fields(cfg))


def close_flows(project, day, now, decision, flows):
    # Funding on an execution open needs the next three confirmed sessions from the signal close.
    start = date.fromisoformat(day)
    flags, refs = calendar_days(project / "data/jquants", start, now)
    sessions = _sessions(day, flags)
    if not refs:
        raise ValueError("cap980_calendar_reference_missing")
    flows.update(trading_calendar=sessions, withdrawal_plan=decision.get("withdrawal_plan"))
    return [dict(ref, purpose="cap980_settlement") for ref in refs]


def _sessions(day, flags):
    start = date.fromisoformat(day)
    sessions = sorted(d for d, flag in flags.items() if flag in ("1", "2"))
    future = [d for d in sessions if d > day]
    if day not in sessions or len(future) < 3:
        raise ValueError("cap980_incomplete_settlement_calendar")
    end = date.fromisoformat(future[2])
    if any(
        (start + timedelta(days=i)).isoformat() not in flags for i in range((end - start).days + 1)
    ):
        raise ValueError("cap980_gap_in_settlement_calendar")
    return sessions


def verified_calendar(reader, day, asof, refs, cache):
    root = (reader.project / "data/jquants/history").resolve()
    dates = {}
    start = date.fromisoformat(day)
    lo = (start - timedelta(days=30)).isoformat()
    hi = (start + timedelta(days=20)).isoformat()
    for ref in refs:
        if ref.get("purpose") != "cap980_settlement":
            continue
        path = (root / ref["path"]).resolve()
        available = datetime.fromisoformat(ref["available_at"])
        if (
            not path.is_relative_to(root)
            or ref["endpoint"] != "/markets/calendar"
            or available.tzinfo is None
            or available > asof
        ):
            raise ValueError("cap980_calendar_proof_invalid")
        key = (path, ref["sha256"])
        if key not in cache:
            reader.track(path)
            if reader.manifest[path.relative_to(reader.project).as_posix()] != ref["sha256"]:
                raise ValueError("cap980_calendar_digest_mismatch")
            cache[key] = pq.read_table(path, columns=["Date", "HolDiv"]).to_pylist()
        for item in cache[key]:
            d, flag = item["Date"], item["HolDiv"]
            if lo <= d <= hi and (
                flag not in ("0", "1", "2", "3") or dates.setdefault(d, flag) != flag
            ):
                raise ValueError("cap980_calendar_proof_conflict")
    return _sessions(day, dates)


def _csv(path, fields, rows):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    atomic_write(path, stream.getvalue().encode("utf-8-sig"), sharing_retries=3)


def export_logs(db, out, cfg):
    result = base.export_logs(db, out, cfg, expected_hash=CONFIG_HASH, files=COLUMNS)
    quarters, years, transfers = {}, {}, []
    for day, body in db.execute("SELECT day,body FROM closes ORDER BY day"):
        close = json.loads(body)
        audit, state = close["audit"], close["state"]
        year = years.setdefault(
            day[:4], dict(year=day[:4], withdrawn=0.0, adjusted_max_drawdown_pct=0.0)
        )
        year.update(
            withdrawn=year["withdrawn"] + audit["actual_withdraw"],
            cumulative_withdrawn=state["cumulative_withdrawn"],
            ending_equity=state["nav"],
            total_wealth=state["total_wealth"],
            adjusted_max_drawdown_pct=min(year["adjusted_max_drawdown_pct"], audit["drawdown_pct"]),
        )
        if audit.get("withdrawal_reservation_id"):
            request = next((r for r in state["withdrawal_reservations"] if r["id"] == day), {})
            quarters[day] = dict(
                signal=day,
                eligible_date=request.get("eligible_date"),
                reserved=audit["new_withdrawal"],
                withdrawn=0.0,
                hwm_equity=state["hwm_equity"],
                locked_at_signal=state["locked_withdrawal_cash"],
                latest_payment=None,
                forced_instructions=0,
            )
        for transfer in audit["withdrawal_events"]:
            q = quarters[transfer["reservation_id"]]
            q.update(withdrawn=q["withdrawn"] + transfer["amount"], latest_payment=day)
            transfers.append(transfer)
        year["forced_instructions_to_date"] = state["forced_withdrawal_sale_count"]
    counts = {}
    if years:
        for key in state.get("counted_forced_sales", []):
            signal = key.split(":", 1)[0]
            counts[signal] = counts.get(signal, 0) + 1
    for signal, count in counts.items():
        if signal in quarters:
            quarters[signal]["forced_instructions"] = count
    for target, body in db.execute("SELECT day,body FROM quarters ORDER BY day"):
        qdoc = json.loads(body)
        plan = qdoc.get("withdrawal_plan")
        if plan and plan["signal"] in quarters:
            q = quarters[plan["signal"]]
            q.update(
                target=target,
                normal_sells=",".join(plan["normal_sell"]),
                forced_sells=",".join(plan["forced_sell"]),
                forced_instructions=max(q["forced_instructions"], len(plan["forced_sell"])),
                projected_cash=plan["projected_cash"],
                suppress_v_buys=plan["suppress_v_buys"],
            )
    previous_count = 0
    for year in years.values():
        year["forced_instructions"] = year["forced_instructions_to_date"] - previous_count
        previous_count = year["forced_instructions_to_date"]
    for q in quarters.values():
        pending = q["reserved"] - q["withdrawn"]
        q["remaining"] = pending
        q["status"] = (
            "no_reservation"
            if not q["reserved"]
            else "paid"
            if pending <= 1e-6
            else "overdue"
            if q["eligible_date"] and q["eligible_date"] <= day
            else "pending"
        )
    _csv(
        out / "capital_quarters.csv",
        (
            "signal target eligible_date reserved withdrawn remaining status latest_payment "
            "hwm_equity locked_at_signal normal_sells forced_sells forced_instructions "
            "projected_cash suppress_v_buys"
        ).split(),
        quarters.values(),
    )
    _csv(
        out / "capital_transfers.csv",
        "reservation_id eligible_date executed_date amount".split(),
        transfers,
    )
    _csv(
        out / "capital_annual.csv",
        (
            "year withdrawn cumulative_withdrawn ending_equity total_wealth "
            "adjusted_max_drawdown_pct forced_instructions"
        ).split(),
        years.values(),
    )
    return result


def _matching(left, right):
    if type(left) in (int, float) and type(right) in (int, float):
        return math.isclose(left, right, rel_tol=0, abs_tol=1e-5)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _matching(x, y) for x, y in zip(left, right, strict=True)
        )
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _matching(value, right[key]) for key, value in left.items()
        )
    return left == right


def replay_capital(day, old, positions, cash, nav, orders, decision, audit, new, cfg, sessions):
    prior = dict(old, positions=positions, cash=cash, nav=nav)
    expected, checks = capital.apply_close(
        day, old, prior, orders, cfg, sessions, decision.get("withdrawal_plan")
    )
    for key in (
        "actual_withdraw",
        "new_withdrawal",
        "prewithdraw_cash",
        "prewithdraw_equity",
        "settlement_calendar",
        "settlement_events",
        "withdrawal_events",
    ):
        if not _matching(checks[key], audit[key]):
            raise ValueError("cap980_report_audit_mismatch:" + key)
    for key in (
        "hwm_equity",
        "equity_cap",
        "dd_peak_equity",
        "locked_withdrawal_cash",
        "cumulative_withdrawn",
        "total_wealth",
        "effective_equity",
        "usable_cash",
    ):
        if not _matching(expected[key], new[key]) or not _matching(expected[key], audit[key]):
            raise ValueError("cap980_report_state_mismatch:" + key)
    for key in ("withdrawal_reservations", "unsettled_sales", "counted_forced_sales"):
        if not _matching(expected[key], new[key]):
            raise ValueError("cap980_report_settlement_journal_mismatch:" + key)
    return expected["cash"]


__all__ = [
    "config",
    "connect",
    "get_state",
    "resume",
    "reconcile",
    "export_logs",
    "write_state",
    "encoded",
    "symbol",
    "validate_orders",
    "metrics",
    "interest",
    "roots",
    "CONFIG_HASH",
    "initial_fields",
    "replay_capital",
    "close_flows",
]
