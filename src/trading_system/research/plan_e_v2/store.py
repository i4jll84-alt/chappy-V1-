"""Frozen Plan E parameters, durable decisions and rebuildable forward CSVs."""

import csv
import hashlib
import io
import json
import math
import sqlite3
from types import MappingProxyType

from trading_system.storage.store import atomic_write

from .. import plan_e_sor as sor
from .. import sor_exits
from ..plan_e_store import check, risk, symbol, write_state
from . import monitor

CONFIG_HASH = "820a68a6fa7453ec26f550f344927c3ed97aa004bd8f48e524c8c030ea5d03e2"
GATE = (
    "trade_date config_hash jsf_ready_at_0815 jsf_matched_count topix_prev_close "
    "topix_sma200 regime_headwind d_raw_signal_count d_excluded_by_jsf_restrict "
    "d_excluded_by_corp_action d_final_order_count v_rebalance_day batch_error_count "
    "d_preopen_candidate_count observation_status v_quarter_sealed v_audit_row_count"
).split()
ORDER = (
    "trade_date order_id strategy side session_type code limit_price ref_price "
    "board_quote_price board_quote_qty order_qty filled_qty fill_status exec_price "
    "slip_bp commission_yen valuation_status reason routing_model requested_exchange "
    "board_exchange front_order_type cash_margin margin_trade_type stop_trigger_price "
    "broker_checked_at"
).split()
V_AUDIT = (
    "judge_date exec_date code action disclosure_cutoff_ok pbr expected_div_yield "
    "target_alloc_yen recalc_alloc_yen exec_qty actual_exec_date execution_skip_reason"
).split()
ACCOUNT = (
    "trade_date prev_equity open_cash_before_buy d_buy_used_cash v_buy_used_cash "
    "intraday_close_sell_cash ending_cash cash_recon_diff_yen d_market_value "
    "v_market_value ending_equity equity_peak drawdown_pct risk_state halt_active "
    "halt_ref_peak halt_ref_drawdown_pct valuation_status review_reason"
).split()
RESUME = (
    "executed_at reason equity equity_peak previous_halt_ref_peak halt_ref_peak last_mark".split()
)
FILES = {
    "fwd_daily_gate_log": GATE,
    "fwd_order_execution_log": ORDER,
    "fwd_v3_rebalance_log": V_AUDIT,
    "fwd_account_audit_log": ACCOUNT,
    "fwd_resume_audit_log": RESUME,
}
STATUSES = {
    "FILLED",
    "PARTIAL",
    "PENDING_BOARD",
    "PAPER_EXPIRED",
    "PAPER_NOT_SENT",
    "MISSED_LIMIT",
    "MISSED_LIQUIDITY",
    "DEFERRED_STOP_LOW",
    "SKIPPED_CASH",
}


def encoded(value):
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    )


def config(project, *, filename="plan-e-v2.json", expected_hash=CONFIG_HASH):
    def unique(pairs):
        obj = dict(pairs)
        if len(pairs) != len(obj):
            raise ValueError("plan_e_duplicate_parameter")
        return obj

    data = json.loads((project / "config" / filename).read_bytes(), object_pairs_hook=unique)
    if hashlib.sha256(encoded(data).encode()).hexdigest() != expected_hash:
        raise ValueError("plan_e_frozen_config_changed")

    def freeze(v):
        if isinstance(v, dict):
            return MappingProxyType({k: freeze(x) for k, x in v.items()})
        if isinstance(v, list):
            return tuple(map(freeze, v))
        return v

    return freeze(data)


def roots(project):
    return project / "data/plan-forward/accounts/E_v2", project / "logs/forward_e_v2"


def connect(book, cfg, *, expected_hash=CONFIG_HASH, initial_fields=None):
    book.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(book / "ledger.sqlite")
    try:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id=1),
            config_hash TEXT NOT NULL, body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS decisions(day TEXT PRIMARY KEY,body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS quarters(day TEXT PRIMARY KEY,body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS closes(day TEXT PRIMARY KEY,body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS reviews(day TEXT PRIMARY KEY,body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS resumes(id INTEGER PRIMARY KEY,body TEXT NOT NULL);
        """)
        initial = dict(
            last_mark=cfg["seed_date"],
            cash=cfg["capital"],
            nav=cfg["capital"],
            positions=[],
            peak=cfg["capital"],
            halt_ref_peak=cfg["capital"],
            halt_active=False,
            risk_state="NORMAL",
            **(initial_fields or {}),
        )
        with db:
            db.execute(
                "INSERT OR IGNORE INTO state VALUES(1,?,?)", (expected_hash, encoded(initial))
            )
        get_state(db, expected_hash=expected_hash)
        return db
    except BaseException:
        db.close()
        raise


def get_state(db, *, expected_hash=CONFIG_HASH):
    h, body = db.execute("SELECT config_hash,body FROM state WHERE id=1").fetchone()
    if h != expected_hash:
        raise ValueError("plan_e_ledger_config_mismatch")
    return json.loads(body)


def validate_orders(day, rows):
    ids = set()
    for row in rows:
        if row["trade_date"] != day or not row["order_id"] or row["order_id"] in ids:
            raise ValueError("plan_e_order_id")
        ids.add(row["order_id"])
        if (
            row["strategy"] not in ("D", "V")
            or row["side"] not in ("BUY", "SELL")
            or row["fill_status"] not in STATUSES
        ):
            raise ValueError("plan_e_order_class")
        if row["session_type"] not in ("OPEN", "INTRADAY_STOP", "CLOSE"):
            raise ValueError("plan_e_order_session")
        symbol(row["code"])
        qty = row["filled_qty"]
        status = row["fill_status"]
        requested = row["order_qty"]
        if status == "PENDING_BOARD":
            if (
                qty != 0
                or row["exec_price"] is not None
                or row["slip_bp"] is not None
                or row["commission_yen"] not in (None, 0)
                or (requested is not None and (type(requested) is not int or requested < 1))
                or not row.get("reason")
            ):
                raise ValueError("plan_e_invalid_pending_order")
            continue
        if type(qty) is not int or type(requested) is not int or not 0 <= qty <= requested:
            raise ValueError("plan_e_fill_qty")
        if requested == 0 and status != "SKIPPED_CASH":
            raise ValueError("plan_e_fill_qty")
        if (status == "FILLED") != (qty > 0 and qty == row["order_qty"]) or (
            status == "PARTIAL"
        ) != (0 < qty < row["order_qty"]):
            raise ValueError("plan_e_fill_status")
        if qty:
            factor = 1 if row["side"] == "BUY" else -1
            slip = factor * (row["exec_price"] - row["ref_price"]) / row["ref_price"] * 10000
            check(row["slip_bp"], slip, "slip")
        elif (
            row["exec_price"] is not None
            or row["slip_bp"] is not None
            or row["commission_yen"] not in (None, 0)
        ):
            raise ValueError("plan_e_unfilled_price_or_cost")

    sor_exits.validate_sequence(day, rows)


def reconcile(day, old, new, orders, flows, cfg):
    validate_orders(day, orders)
    d_buy = v_buy = s_open = s_later = 0.0
    for r in orders:
        if not r["filled_qty"]:
            continue
        gross = r["filled_qty"] * r["exec_price"]
        fee = r["commission_yen"]
        check(fee, sor.expected_commission(day, r, cfg), "fee")
        if r["side"] == "BUY":
            if old["halt_active"] or r["session_type"] != "OPEN":
                raise ValueError("plan_e_prohibited_buy")
            if r["strategy"] == "D":
                d_buy += gross + fee
            else:
                v_buy += gross + fee
        elif r["session_type"] == "OPEN":
            s_open += gross - fee
        else:
            s_later += gross - fee
    expected = dict(
        open_cash_before_buy=old["cash"] + s_open,
        d_buy_used_cash=d_buy,
        v_buy_used_cash=v_buy,
        intraday_close_sell_cash=s_later,
    )
    for k, v in expected.items():
        check(flows[k], v, k)
    projected = expected["open_cash_before_buy"] - d_buy - v_buy + s_later
    check(new["cash"], projected, "cash")
    if min(new["cash"], expected["open_cash_before_buy"] - d_buy - v_buy) < -1e-6:
        raise ValueError("plan_e_cash_overdraft")
    marks = {"D": 0.0, "V": 0.0}
    active = set()
    for p in new["positions"]:
        key = (p["strategy"], p["code"])
        if key in active or p["shares"] <= 0 or p["mark"] <= 0 or not math.isfinite(p["mark"]):
            raise ValueError("plan_e_position")
        active.add(key)
        marks[p["strategy"]] += p["shares"] * p["mark"]
    check(new["nav"], new["cash"] + sum(marks.values()), "equity")
    state, dd, halt_dd = risk(old, new["nav"], cfg)
    new.update(state, last_mark=day)
    return dict(
        trade_date=day,
        prev_equity=old["nav"],
        **expected,
        ending_cash=new["cash"],
        cash_recon_diff_yen=0.0,
        d_market_value=marks["D"],
        v_market_value=marks["V"],
        ending_equity=new["nav"],
        equity_peak=new["peak"],
        drawdown_pct=dd,
        risk_state=new["risk_state"],
        halt_active=new["halt_active"],
        halt_ref_peak=new["halt_ref_peak"],
        halt_ref_drawdown_pct=halt_dd,
        valuation_status="CONFIRMED",
    )


def resume(db, cfg, now, reason, *, expected_hash=CONFIG_HASH):
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("plan_e_resume_reason_required")
    with db:
        current = get_state(db, expected_hash=expected_hash)
        if not current["halt_active"]:
            raise ValueError("plan_e_not_halted")
        if db.execute("SELECT 1 FROM reviews LIMIT 1").fetchone():
            raise ValueError("plan_e_unreconciled_close")
        amount = current["nav"]
        if amount <= 0:
            raise ValueError("plan_e_no_positive_equity")
        event = dict(
            executed_at=now.isoformat(),
            reason=reason.strip(),
            equity=amount,
            equity_peak=current["peak"],
            previous_halt_ref_peak=current["halt_ref_peak"],
            halt_ref_peak=amount,
            last_mark=current["last_mark"],
        )
        current.update(halt_ref_peak=amount, halt_active=False)
        state, _, _ = risk(current, amount, cfg)
        current.update(state)
        db.execute("INSERT INTO resumes(body) VALUES(?)", (encoded(event),))
        write_state(db, current)
    return event


def export_logs(db, out, cfg, *, expected_hash=CONFIG_HASH, files=FILES):
    closes = {d: json.loads(b) for d, b in db.execute("SELECT day,body FROM closes ORDER BY day")}
    reviews = {d: json.loads(b) for d, b in db.execute("SELECT day,body FROM reviews ORDER BY day")}
    rows = {name: [] for name in files}
    for day, body in db.execute("SELECT day,body FROM decisions ORDER BY day"):
        dec = json.loads(body)
        close = closes.get(day)
        gate = dict(dec["gate"])
        if gate.get("v_rebalance_day"):
            saved = db.execute("SELECT body FROM quarters WHERE day=?", (day,)).fetchone()
            quarter = json.loads(saved[0]) if saved else {}
            sealed = bool(
                quarter.get("v_ready")
                and quarter.get("recorded_at")
                and quarter["recorded_at"] == dec.get("quarter_recorded_at")
                and quarter.get("target") == day
                and quarter.get("signal") == dec.get("signal")
                and quarter.get("config_hash") == dec["config_hash"] == expected_hash
            )
            gate["v_quarter_sealed"] = sealed
            gate["v_audit_row_count"] = len(quarter["v_audit"]) if sealed else None
        if close:
            gate["d_final_order_count"] = sum(
                r["strategy"] == "D" and r["side"] == "BUY" and r["fill_status"] != "SKIPPED_CASH"
                for r in close["orders"]
            )
        rows["fwd_daily_gate_log"].append(
            dict(gate, trade_date=day, config_hash=dec["config_hash"])
        )
        confirmed_skips = {}
        if close:
            for item in close.get("evidence", []):
                if item.get("strategy") == "V" and item.get("outcome") == "limit_up_skip":
                    confirmed_skips[symbol(item["code"])] = "ONE_PRICE_LIMIT_UP"
            if (
                gate.get("v_quarter_sealed")
                and dec.get("prospective")
                and not dec.get("halt_at_decision")
                and not any(
                    item.get("strategy")
                    in {"market", "corporate", "corporate_held", "corporate_receipt"}
                    for item in dec.get("errors", [])
                )
            ):
                # These specific names were removed from the sealed new-buy list
                # by the next morning's point-in-time corporate checks.
                for key in ("blocked_codes", "ex_codes", "corporate_excluded_codes"):
                    for code in dec.get(key, []):
                        confirmed_skips[symbol(code)] = "CORPORATE_EXCLUSION"
        for r in close["v_audit"] if close else dec["v_audit"]:
            code = symbol(r["code"])
            published = dict(r, code=code)
            if r.get("action") == "NEW_BUY" and r.get("exec_qty") == 0 and code in confirmed_skips:
                published["execution_skip_reason"] = confirmed_skips[code]
            rows["fwd_v3_rebalance_log"].append(published)
        if close:
            rows["fwd_account_audit_log"].append(close["audit"])
            rows["fwd_order_execution_log"].extend(
                dict(r, code=symbol(r["code"]), valuation_status="CONFIRMED")
                for r in close["orders"]
            )
        elif day in reviews:
            rows["fwd_order_execution_log"].extend(
                dict(r, code=symbol(r["code"]), valuation_status="PENDING_REVIEW")
                for r in reviews[day].get("orders", [])
            )
            rows["fwd_account_audit_log"].append(
                dict(
                    trade_date=day,
                    valuation_status="PENDING_REVIEW",
                    review_reason=reviews[day]["reason"],
                )
            )
    for day, body in db.execute(
        "SELECT day,body FROM quarters WHERE day NOT IN (SELECT day FROM decisions) ORDER BY day"
    ):
        rows["fwd_v3_rebalance_log"].extend(
            dict(r, code=symbol(r["code"])) for r in json.loads(body)["v_audit"]
        )
    # Deferred V exits may be confirmed later. Keep one entry per originating
    # quarter and security, retaining both scheduled and actual trade dates.
    quarters = {}
    for r in rows["fwd_v3_rebalance_log"]:
        key = r["judge_date"], r["code"]
        r = dict(r)
        if r.get("exec_qty"):
            r["actual_exec_date"] = r["exec_date"]
        if key in quarters:
            r["exec_date"] = quarters[key]["exec_date"]
        quarters[key] = r
    rows["fwd_v3_rebalance_log"] = [quarters[k] for k in sorted(quarters)]
    rows["fwd_resume_audit_log"] = [
        json.loads(r[0]) for r in db.execute("SELECT body FROM resumes ORDER BY id")
    ]
    for key, cols in files.items():
        buf = io.StringIO(newline="")
        writer = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows[key])
        atomic_write(out / (key + ".csv"), buf.getvalue().encode("utf-8"), sharing_retries=3)
    return monitor.export(db, out, cfg)
