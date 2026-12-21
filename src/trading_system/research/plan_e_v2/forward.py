"""Scheduled frozen Plan E cash-only paper account and its explicit risk-resume command."""

import argparse
import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path
from time import monotonic, sleep
from zoneinfo import ZoneInfo

import httpx

from trading_system.brokers.locking import single_writer
from trading_system.research.daytrade_universe import calendar_days
from trading_system.storage.store import atomic_write

from . import store as journal

JST = ZoneInfo("Asia/Tokyo")


def present(project):
    return (project / "config/plan-e-v2.json").is_file()


def stamp(d, h, m):
    return datetime.combine(date.fromisoformat(d), time(h, m), JST)


def calendar(project, day, now):
    rows, _ = calendar_days(project / "data/jquants", date.fromisoformat(day), now)
    if day not in rows:
        raise ValueError("plan_e_calendar_missing")
    return sorted(d for d, status in rows.items() if status in ("1", "2"))


def event(db, table, day):
    if table not in {"decisions", "closes", "quarters"}:
        raise ValueError("invalid journal")
    r = db.execute("SELECT body FROM " + table + " WHERE day=?", (day,)).fetchone()
    return json.loads(r[0]) if r else None


def err(exc):
    return {
        "type": type(exc).__name__,
        "reason": str(exc),
        "evidence": getattr(exc, "evidence", getattr(exc, "refs", [])),
    }


def dump(path, value):
    atomic_write(path, journal.encoded(value).encode("utf-8"), sharing_retries=3)


def observe(project, db, signal, day, clock, cfg, *, journal=journal, input_reader=None):
    if input_reader is None:
        from . import inputs as input_reader

    previous = event(db, "decisions", day)
    state = journal.get_state(db)
    snap = stamp(day, 8, 15)
    before_open = clock() < stamp(day, 9, 0)
    if previous and not (
        before_open
        and state["last_mark"] == signal
        and previous.get("prospective") is False
        and any(e.get("reason") == "prior_account_unreconciled" for e in previous["errors"])
    ):
        return previous
    try:
        doc = input_reader.prepare(project, signal, day, snap, state, cfg)
    except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
        doc = dict(
            gate={},
            errors=[dict(err(exc), strategy="market")],
            d_orders=[],
            v_orders=[],
            v_audit=[],
            v_sell=[],
            d_ready=False,
            v_ready=False,
            refs=[],
            v_capital=state["nav"] * cfg["v_weight"],
        )
    rebalance = signal[:7] != day[:7] and int(signal[5:7]) in cfg["v"]["months"]
    doc["gate"]["v_rebalance_day"] = rebalance
    quarter = event(db, "quarters", day)
    if rebalance:
        if quarter and quarter["v_ready"]:
            for k in (
                "v_orders",
                "v_sell",
                "v_audit",
                "v_capital",
                "v_ready",
                "v_candidate_audit",
                "withdrawal_plan",
            ):
                if k in quarter:
                    doc[k] = quarter[k]
            doc["quarter_recorded_at"] = quarter["recorded_at"]
            doc["quarter_refs"] = quarter["refs"]
            excluded = (
                set(doc.get("ex_codes", []))
                | set(doc.get("blocked_codes", []))
                | set(doc.get("corporate_excluded_codes", []))
            )
            doc["v_orders"] = [o for o in doc["v_orders"] if o["code"] not in excluded]
            if any(
                e.get("strategy") in {"corporate", "corporate_receipt", "corporate_held", "market"}
                for e in doc["errors"]
            ):
                doc["v_orders"] = []
        else:
            doc.update(v_ready=False, v_orders=[], v_sell=[], v_audit=[])
            doc["errors"].append({"reason": "quarter_decision_not_sealed"})
    if cfg.get("funding_policy") == "reserve_v_then_cash_first":
        input_reader.freeze_funding(doc, state, cfg)
    fresh_state = state["last_mark"] == signal
    ready_at = clock()
    prospective = before_open and ready_at < stamp(day, 9, 0) and fresh_state
    if not prospective:
        doc["errors"].append(
            {"reason": "prior_account_unreconciled" if not fresh_state else "missed_preopen"}
        )
        # A retry that crossed the open cannot replace the earlier saved decision.
        if previous:
            return previous
        doc["d_orders"] = []
        doc["v_orders"] = []
        # A target sealed before the open remains an exit instruction.
        if not quarter or not quarter["v_ready"]:
            doc["v_sell"] = []
    if state["halt_active"]:
        doc["d_orders"] = []
        doc["v_orders"] = []
    gate = doc["gate"]
    sizing = state["effective_equity"] if "capital_management" in cfg else state["nav"]
    doc["d_capital"] = (
        sizing
        * cfg["d_weight"]
        * (cfg["d"]["headwind_factor"] if gate.get("regime_headwind") else 1.0)
    )
    if gate.get("d_margin_guard"):
        doc["d_capital"] = 0.0
    gate.setdefault("jsf_ready_at_0815", None)
    gate["batch_error_count"] = len(doc["errors"])
    gate["d_preopen_candidate_count"] = len(doc["d_orders"])
    # Actual post-sale cash is available only at the open; unknown is distinct from zero.
    gate["d_final_order_count"] = None if doc["d_orders"] else 0
    gate["observation_status"] = (
        "PREOPEN" if before_open and ready_at < stamp(day, 9, 0) else "MISSED_PREOPEN"
    )
    from .. import plan_e_sor as sor

    if sor.active(day):
        gate.update(requested_exchange=9, routing_model=sor.MODEL)
        if cfg.get("funding_policy") != "reserve_v_then_cash_first":
            caps = sor.preopen_caps(doc, state, cfg)
            for strategy, field in (("D", "d_orders"), ("V", "v_orders")):
                for order in doc[field]:
                    order["sor_preopen_max_qty"] = caps[strategy, order["code"]]
    doc.update(
        target=day,
        signal=signal,
        config_hash=journal.CONFIG_HASH,
        cutoff=snap.isoformat(),
        recorded_at=ready_at.isoformat(),
        halt_at_decision=state["halt_active"],
        prospective=prospective,
    )
    doc["watch_codes"] = sorted(
        {p["code"] for p in state["positions"]}
        | {o["code"] for o in doc["d_orders"] + doc["v_orders"]}
        | set(doc["v_sell"])
        | {
            a["new_code"]
            for a in doc.get("corporate_actions", [])
            if a.get("new_code")
            and a["effective_date"] == day
            and a["code"] in {p["code"] for p in state["positions"]}
        }
    )
    record_d_candidate_outcomes(doc, cfg)
    with db:
        if previous:
            doc["pre_recovery_decision"] = previous
            db.execute("UPDATE decisions SET body=? WHERE day=?", (journal.encoded(doc), day))
        else:
            db.execute("INSERT INTO decisions VALUES(?,?)", (day, journal.encoded(doc)))
    return doc


def record_d_candidate_outcomes(doc, cfg):
    audit = doc.get("d_candidate_audit", [])
    if not audit:
        return
    orders = {o["code"]: o for o in doc["d_orders"]}
    margin = {row["code"]: row["reasons"] for row in doc.get("margin_exclusions", [])}
    errors = {e.get("reason") for e in doc["errors"]}
    gate = doc["gate"]
    guard = gate.get("d_margin_guard")
    if gate.get("regime_headwind") and cfg["d"]["headwind_factor"] == 0:
        guard = "headwind"
    for row in audit:
        code = row["code"]
        if guard == "headwind":
            # A zero D allocation trivially produces zero lots in the base filter.
            row["reasons"] = [
                reason
                for reason in row["reasons"]
                if reason not in {"below_position_lot", "below_risk_lot"}
            ]
        if guard:
            row["reasons"].append(guard)
        if row["reasons"]:
            continue
        if "prior_account_unreconciled" in errors:
            reason = "prior_account_unreconciled"
        elif "missed_preopen" in errors:
            reason = "missed_preopen"
        elif doc["halt_at_decision"]:
            reason = "drawdown_halt"
        elif code in margin:
            row["reasons"] = margin[code]
            continue
        elif gate.get("margin_screen") == "unconfirmed" and code not in orders:
            reason = "margin_evidence_unavailable"
        elif code not in orders:
            reason = "funding_not_available"
        elif orders[code].get("sor_preopen_max_qty", 1) == 0:
            reason = "opening_buying_power"
        else:
            continue
        row["reasons"] = [reason]


def quarter_close(
    project, db, state, day, next_day, clock, cfg, *, journal=journal, input_reader=None
):
    now = clock()
    if day[:7] == next_day[:7] or int(day[5:7]) not in cfg["v"]["months"]:
        return
    if now.date().isoformat() != day or state["last_mark"] != day:
        return
    if event(db, "quarters", next_day):
        return
    if input_reader is None:
        from . import inputs as input_reader

    q = input_reader.prepare_quarter(project, day, next_day, now, state, cfg)
    if any(e.get("strategy") == "corporate" for e in q["errors"]):
        # The morning JPX archive may precede the signal day's ex-rights file.
        from trading_system.research.shared_c_inputs import capture_public

        try:
            manifest = capture_public(project)
            available = datetime.fromisoformat(json.loads(manifest.read_bytes())["completed_at"])
            delay = (available - clock()).total_seconds()
            if 0 < delay <= 2:
                sleep(delay)
            now = clock()
            q = input_reader.prepare_quarter(project, day, next_day, now, state, cfg)
        except (ValueError, OSError, httpx.HTTPError) as exc:
            q["errors"].append(err(exc))
    q.update(
        signal=day, target=next_day, recorded_at=now.isoformat(), config_hash=journal.CONFIG_HASH
    )
    if q["v_ready"]:
        with db:
            db.execute("INSERT INTO quarters VALUES(?,?)", (next_day, journal.encoded(q)))
    else:
        dump(journal.roots(project)[0] / "sessions" / next_day / "quarter-input-review.json", q)


def close_day(project, db, dec, state, now, cfg, *, journal=journal, executor=None):
    from trading_system.research import shared_c_inputs as inputs

    if executor is None:
        from . import execution as executor

    day = dec["target"]
    if state["last_mark"] != dec["signal"]:
        raise ValueError("plan_e_nonconsecutive_close")
    dec = dict(dec)
    if state["halt_active"]:
        dec.update(d_orders=[], v_orders=[])
    positions = state["positions"]
    tracked = {p["code"] for p in positions} | {
        o["code"] for o in dec["d_orders"] + dec["v_orders"]
    }
    tracked.update(
        a["new_code"]
        for a in dec.get("corporate_actions", [])
        if a.get("new_code")
        and a["effective_date"] == day
        and a["code"] in {p["code"] for p in positions}
    )
    try:
        if tracked:
            bars = inputs.close_frame(project, day, now, tracked)
            new, orders, v_audit, flows, evidence = executor.settle(project, dec, state, bars, cfg)
            refs = bars.attrs.get("refs", [])
        else:
            new = dict(state, last_mark=day)
            orders, v_audit, evidence, refs = [], dec["v_audit"], [], []
            flows = dict(
                open_cash_before_buy=state["cash"],
                d_buy_used_cash=0.0,
                v_buy_used_cash=0.0,
                intraday_close_sell_cash=0.0,
            )
        for row in v_audit:
            if row.get("exec_qty") is None:
                row["exec_qty"] = 0
        if "capital_management" in cfg:
            calendar_proof = journal.close_flows(project, day, now, dec, flows)
            refs = [*refs, *calendar_proof]
        audit = journal.reconcile(day, state, new, orders, flows, cfg)
        value = dict(
            orders=orders,
            v_audit=v_audit,
            audit=audit,
            refs=refs,
            evidence=evidence,
            state=new,
            recorded_at=now.isoformat(),
            config_hash=journal.CONFIG_HASH,
        )
        with db:
            db.execute("INSERT INTO closes VALUES(?,?)", (day, journal.encoded(value)))
            db.execute("DELETE FROM reviews WHERE day=?", (day,))
            journal.write_state(db, new)
        return True
    except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
        with db:
            db.execute(
                "INSERT OR REPLACE INTO reviews VALUES(?,?)",
                (
                    day,
                    journal.encoded(
                        dict(
                            **err(exc),
                            orders=getattr(exc, "orders", []),
                            checked_at=now.isoformat(),
                        )
                    ),
                ),
            )
        return False


def run(
    project, *, now=None, resume_reason=None, journal=journal, input_reader=None, executor=None
):
    project = Path(project).resolve()
    cfg = journal.config(project)
    book, out = journal.roots(project)
    if any(
        p.is_file()
        for p in (
            book / "STOP",
            project / "data/plan-forward/STOP",
            project / "data/swing-forward/STOP",
        )
    ):
        return {"status": "operator_stop"}
    t = now or datetime.now(JST)
    if t.tzinfo is None:
        raise ValueError("plan_e_timezone_required")
    started = monotonic()

    def clock():
        return t.astimezone(JST) + timedelta(seconds=monotonic() - started)

    day = clock().date().isoformat()
    with single_writer(book), closing(journal.connect(book, cfg)) as db:
        if resume_reason is not None:
            sessions = calendar(project, day, clock())
            due_marks = [
                d for d in sessions if d < day or (d == day and clock() >= stamp(day, 15, 30))
            ]
            if not due_marks or journal.get_state(db)["last_mark"] != max(due_marks):
                raise ValueError("plan_e_resume_requires_latest_close")
            if (
                day in sessions
                and stamp(day, 9, 0) <= clock() < stamp(day, 15, 30)
                and journal.get_state(db)["positions"]
            ):
                raise ValueError("plan_e_resume_intraday_equity_unconfirmed")
            info = journal.resume(db, cfg, clock(), resume_reason)
        else:
            info = None

        # Export committed state before processing. A crash during publication can
        # therefore be recovered without replaying trades or the manual operation.
        def publish():
            state = journal.get_state(db)
            dump(book / "state.json", dict(state, config_hash=journal.CONFIG_HASH))
            journal.export_logs(db, out, cfg)
            return state

        state = publish()
        if info:
            return info
        if day <= cfg["seed_date"]:
            try:
                next_entry = min(d for d in calendar(project, day, clock()) if d > cfg["seed_date"])
            except (OSError, ValueError, sqlite3.Error):
                next_entry = None
            return {
                "next_entry": next_entry,
                "status": "waiting_first_gate",
                "halt_active": state["halt_active"],
                "state": state["risk_state"],
                "last_mark": state["last_mark"],
            }
        try:
            sessions = calendar(project, day, clock())
        except (ValueError, OSError, sqlite3.Error) as exc:
            problem = {
                "status": "calendar_unconfirmed",
                "date": day,
                "reason": str(exc),
                "last_mark": state["last_mark"],
            }
            dump(book / "sessions" / day / "calendar-review.json", problem)
            return problem
        signal = max(d for d in sessions if d < day)
        # Recover completed sessions before freezing today's decision, including on holidays.
        while state["last_mark"] < signal:
            seq = calendar(project, state["last_mark"], clock())
            nxt = min((d for d in seq if d > state["last_mark"]), default=None)
            if nxt is None or nxt > signal:
                raise ValueError("plan_e_recovery_calendar_gap")
            doc = observe(
                project,
                db,
                state["last_mark"],
                nxt,
                clock,
                cfg,
                journal=journal,
                input_reader=input_reader,
            )
            dump(book / "sessions" / nxt / "decision.json", doc)
            if not close_day(
                project, db, doc, state, clock(), cfg, journal=journal, executor=executor
            ):
                break
            state = publish()
        if day not in sessions or clock() < stamp(day, 8, 15):
            return dict(
                status="needs_review"
                if state["last_mark"] < signal
                else ("holiday" if day not in sessions else "waiting_0815"),
                last_mark=state["last_mark"],
            )
        today = observe(
            project, db, signal, day, clock, cfg, journal=journal, input_reader=input_reader
        )
        dump(book / "sessions" / day / "decision.json", today)
        if clock() >= stamp(day, 16, 30):
            if state["last_mark"] == signal and close_day(
                project, db, today, state, clock(), cfg, journal=journal, executor=executor
            ):
                state = journal.get_state(db)
            if state["last_mark"] == day:
                following = min(d for d in sessions if d > day)
                quarter_close(
                    project,
                    db,
                    state,
                    day,
                    following,
                    clock,
                    cfg,
                    journal=journal,
                    input_reader=input_reader,
                )
        state = publish()
        pending = db.execute("SELECT day FROM reviews ORDER BY day LIMIT 1").fetchone()
        return dict(
            status="needs_review"
            if pending
            else "settled"
            if state["last_mark"] == day
            else "waiting_close",
            last_mark=state["last_mark"],
            risk_state=state["risk_state"],
            halt_active=state["halt_active"],
            first_unresolved=pending[0] if pending else None,
            next_entry=min((d for d in sessions if d > day), default=None)
            if state["last_mark"] == day
            else day,
            last_decision=today["signal"],
            decision_recorded_at=today["recorded_at"],
            jsf_ready_at_0815=today["gate"].get("jsf_ready_at_0815"),
            d_candidates=len(today["d_orders"]),
            v_candidates=len(today["v_orders"]),
            gate_errors=today["gate"]["batch_error_count"],
        )


def scheduled(project, *, now=None):
    project = Path(project)
    if not present(project):
        return
    try:
        result = run(project, now=now)
    except Exception as exc:
        if isinstance(exc, ValueError) and str(exc) == "broker_state_already_open":
            return {"status": "busy"}
        # Keep this paper account's input or filesystem issue isolated from the other accounts.
        result = {"status": "error", "error_type": type(exc).__name__, "reason": str(exc)}
    dump(
        journal.roots(project)[0] / "batch-status.json",
        dict(result, checked_at=datetime.now(JST).isoformat()),
    )
    return result


def watch_codes(project, day, *, journal=journal):
    book, _ = journal.roots(project)
    path = book / "sessions" / day / "decision.json"
    if not path.exists():
        saved = book / "state.json"
        if not saved.is_file():
            return []
        account = json.loads(saved.read_bytes())
        if account.get("config_hash") != journal.CONFIG_HASH:
            raise ValueError("plan_e_board_holdings")
        return sorted({journal.symbol(p["code"]) for p in account["positions"]})
    d = json.loads(path.read_bytes())
    if d["config_hash"] != journal.CONFIG_HASH or d["target"] != day:
        raise ValueError("plan_e_board_targets")
    return [journal.symbol(c) for c in d["watch_codes"]]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--project", type=Path, default=Path(__file__).resolve().parents[4])
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--due", action="store_true")
    group.add_argument("--resume", metavar="REASON")
    args = p.parse_args()
    if args.due:
        result = scheduled(args.project)
    else:
        result = run(args.project, resume_reason=args.resume)
        scheduled(args.project)
    print(journal.encoded(result))


if __name__ == "__main__":
    main()
