"""Prospective, paper-only shared margin account with an immutable 08:15 decision."""

from datetime import date, datetime, time, timedelta
from time import monotonic

from trading_system.plan_forward import read, save
from trading_system.research.daytrade_universe import calendar_days
from trading_system.research.forward_report_data import logical_hash
from trading_system.research.shared_c_orders import ACCOUNT, CAPITAL, VERSION, screen


def _next(project, signal, now):
    days, _ = calendar_days(project / "data/jquants", date.fromisoformat(signal), now)
    if days.get(signal) not in ("1", "2"):
        raise ValueError("shared_c_invalid_signal_session")
    return min(d for d, v in days.items() if d > signal and v in ("1", "2"))


def current(project, book, start, now):
    base = book / "initial.json"
    initial = {
        "strategy": VERSION,
        "initial_capital": CAPITAL,
        "account": {
            "last_mark": start,
            "cash": float(CAPITAL),
            "nav": float(CAPITAL),
            "positions": [],
        },
    }
    if not base.is_file():
        if list((book / "sessions").glob("*/close.json")):
            raise ValueError("shared_c_missing_initial")
        save(base, initial)
    if read(base) != initial:
        raise ValueError("shared_c_initial_changed")
    latest = initial
    for path in sorted((book / "sessions").glob("*/close.json")):
        close = read(path)
        d = read(path.with_name("decision.json"))
        if (
            close["strategy"] != VERSION
            or d["strategy"] != VERSION
            or d["signal"] != latest["account"]["last_mark"]
            or close["target"] != path.parent.name
            or d["target"] != close["account"]["last_mark"]
            or close["target"] != d["target"]
            or close["previous_sha256"] != logical_hash(latest)
            or d["previous_sha256"] != close["previous_sha256"]
            or close["decision_sha256"] != logical_hash(d)
        ):
            raise ValueError("shared_c_invalid_journal_chain")
        latest = close
    return latest


def _stopped(project, book):
    return any(
        p.is_file()
        for p in (
            book / "STOP",
            project / "data/plan-forward/STOP",
            project / "data/swing-forward/STOP",
        )
    )


def _decision(project, book, previous, target, now, clock):
    from trading_system.research import shared_c_inputs as inputs

    state = previous["account"]
    signal = state["last_mark"]
    folder = book / "sessions" / target
    path = folder / "decision.json"
    sig = logical_hash(previous)
    if path.is_file():
        doc = read(path)
        if (
            doc["previous_sha256"] != sig
            or doc["target"] != target
            or doc["strategy"] != VERSION
            or doc["signal"] != signal
        ):
            raise ValueError("shared_c_decision_chain_changed")
        return doc, None
    deadline = datetime.fromisoformat(target + "T08:15:00+09:00")
    if now.date().isoformat() < target or (
        now.date().isoformat() == target and now.time() < time(7, 45)
    ):
        return None, "朝の入力確定待ち"
    d_orders, b_orders, refs, excluded = [], [], [], set()
    topix_ok = False
    reason = None
    status = "ready"
    asof = min(now, deadline)
    if _stopped(project, book):
        status, reason = "stopped", "口座停止記録"
    elif now > deadline:
        status, reason = "missed_preopen", "08:15までに売買候補を確定できず、新規買付を見送り"
    else:
        try:
            frame, jsf_t, jsf_p, topix_ok, excluded, refs = inputs.prepare(
                project, signal, target, asof
            )
            d_orders, b_orders = screen(frame, jsf_t, jsf_p, state)
        except inputs.InputUnavailable as exc:
            reason = str(exc)
            save(
                folder / "input-status.json",
                {
                    "target": target,
                    "checked_at": clock().isoformat(),
                    "reason": reason,
                    "refs": getattr(exc, "refs", []),
                },
            )
            if clock() < deadline:
                return None, reason
            status = "exits_only"
    recorded = clock()
    if recorded > deadline and status == "ready":
        status, reason = "missed_preopen", "入力検証の完了が08:15を過ぎたため新規買付を見送り"
    if status != "ready":
        d_orders, b_orders = [], []
    picks = [
        dict(o, strategy=k)
        for k, orders in (("D5-2", d_orders), ("B1-A", b_orders if topix_ok else []))
        for o in orders
        if o["code"] not in excluded
    ]
    doc = {
        "strategy": VERSION,
        "signal": signal,
        "signal_date": signal,
        "target": target,
        "status": status,
        "recorded_at": recorded.isoformat(),
        "cutoff": asof.isoformat(),
        "deadline": deadline.isoformat(),
        "decision_origin": "08:15_paper",
        "previous_sha256": sig,
        "refs": refs,
        "topix_ok": bool(topix_ok),
        "ex_codes": sorted(excluded),
        "d_orders": d_orders,
        "b_orders": b_orders,
        "picks": picks,
        "watch_codes": sorted({p["code"] for p in state["positions"]} | {o["code"] for o in picks}),
        "reason": reason,
        "same_timestamp": "assume_opening_sales_first",
    }
    jsf_refs = [r for r in refs if r.get("dataset") == "jsf"]
    verified = len(jsf_refs) == 2
    doc.update(
        credit_ready=verified,
        jsf_sources=jsf_refs,
        jsf_evidence={
            "verified": verified,
            "received_at": max((r["available_at"] for r in jsf_refs), default=None),
        },
    )
    save(path, doc)
    return doc, None


def advance(project, book, *, start, capital, now):
    from trading_system.research import shared_c_execution as market
    from trading_system.research import shared_c_inputs as inputs

    if capital != CAPITAL:
        raise ValueError("shared_c_capital_changed")
    started = monotonic()

    def clock():
        return now + timedelta(seconds=monotonic() - started)

    latest = current(project, book, start, now)
    while True:
        state = latest["account"]
        signal = state["last_mark"]
        row = {
            "last_mark": signal,
            "initial_capital": capital,
            "cash": state["cash"],
            "nav": state["nav"],
            "positions": state["positions"],
            "next_signal": signal,
            "valuation_complete": True,
        }
        target = _next(project, signal, now)
        row["next_entry"] = target
        doc, issue = _decision(project, book, latest, target, clock(), clock)
        if doc is None:
            return dict(row, status="waiting_inputs", issue=issue)
        row.update(
            decision_status=doc["status"],
            decision_recorded_at=doc["recorded_at"],
            decision_cutoff=doc["cutoff"],
            decision_origin=doc["decision_origin"],
            picks=doc["picks"],
            candidate_count=len(doc["picks"]),
            order_count=len(doc["picks"]),
            reason=doc["reason"],
        )
        folder = book / "sessions" / target
        preopen_end = datetime.fromisoformat(target + "T09:00:00+09:00")
        stop_path = folder / "preopen_stop.json"
        if clock() < preopen_end and _stopped(project, book) and not stop_path.exists():
            save(
                stop_path,
                dict(
                    target=target,
                    observed_at=clock().isoformat(),
                    decision_sha256=logical_hash(doc),
                ),
            )
        if now < datetime.fromisoformat(target + "T16:30:00+09:00"):
            return dict(row, status="waiting_close")
        stop = read(stop_path) if stop_path.exists() else None
        effective = doc
        if stop:
            if (
                stop["decision_sha256"] != logical_hash(doc)
                or not datetime.fromisoformat(stop["observed_at"]) < preopen_end
            ):
                raise ValueError("shared_c_stop_changed")
            effective = dict(doc, d_orders=[], b_orders=[], picks=[])
        tracked = {p["code"] for p in state["positions"]} | {o["code"] for o in effective["picks"]}
        if tracked:
            try:
                bars = inputs.close_frame(project, target, clock(), tracked)
                account, trades, evidence = market.settle(project, effective, state, bars)
            except inputs.InputUnavailable as exc:
                return dict(
                    row, status="waiting_close_inputs", issue=str(exc), valuation_complete=False
                )
            except market.SharedCReview as exc:
                save(
                    folder / "board-review.json",
                    dict(
                        target=target,
                        reason=str(exc),
                        recorded_at=clock().isoformat(),
                        decision_sha256=logical_hash(doc),
                        evidence=exc.evidence,
                    ),
                )
                return dict(row, status="needs_review", issue=str(exc), valuation_complete=False)
            sources = bars.attrs.get("refs", [])
        else:
            account, trades, evidence, sources = dict(state, last_mark=target), [], [], []
        carrying = sum(p["entry_price"] * p["shares"] for p in account["positions"])
        close = {
            "strategy": VERSION,
            "target": target,
            "previous_sha256": logical_hash(latest),
            "decision_sha256": logical_hash(doc),
            "preopen_stop_sha256": logical_hash(stop) if stop else None,
            "account": account,
            "trades": trades,
            "recorded_at": clock().isoformat(),
            "evidence": evidence,
            "refs": sources,
            "cost_exposure": carrying,
            "maintenance_pct": 100 * account["nav"] / carrying if carrying else None,
        }
        save(folder / "close.json", close)
        latest = close


def watch_codes(project, day):
    book = project / "data/plan-forward/accounts" / ACCOUNT
    path = book / "sessions" / day / "decision.json"
    if not path.is_file():
        return []
    doc = read(path)
    if doc["strategy"] != VERSION or doc["target"] != day:
        raise ValueError("shared_c_invalid_board_targets")
    return doc["watch_codes"]
