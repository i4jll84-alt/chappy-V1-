"""Prepare today, decide before the auction, and settle from retained evidence only."""

import sqlite3
from datetime import time, timedelta
from pathlib import Path

from trading_system.brokers.locking import single_writer
from trading_system.rss_stop import stop_day

from .. import shared_c_inputs as public
from . import account, boards, journal, refresh, risk, sources
from .base import (
    SPEC,
    START,
    VERSION,
    entry_stop,
    now,
    present,
    read,
    remember_stop,
    root,
    save,
    seal,
    settings,
    stamp,
    stopped,
)


def calendar(project, moment):
    source = public.MarketSources(project, moment)
    through = (moment.date() + timedelta(days=16)).isoformat()
    days = source.calendar(START, through)
    if not days or days[0] != START:
        raise ValueError("plan_a_calendar_unconfirmed")
    return days


def disabled(project, state):
    return (
        stopped(project)
        or state["halt_active"]
        or bool(state["reviews"])
        or (root(project) / "HALT.json").exists()
    )


def inactive_panel(project, day):
    folder = project / "data/mufg-panel"
    prior = stop_day(folder)
    return (
        (folder / "STOP.resuming").exists()
        or (folder / "STOP").exists()
        and (prior is None or prior.isoformat() >= day)
    )


def label_error(exc):
    text = str(exc)
    if isinstance(exc, sources.files.MissingInput):
        return text
    if isinstance(exc, ValueError) and text.startswith(("plan_a_", "jpx_", "no_timely_jpx_")):
        return text.split(":")[0][:80]
    return type(exc).__name__


def preview(project, db, day, cfg, clock, *, selector=sources.select):
    state = journal.state(db)
    checked = clock()
    book = root(project)
    stage = (
        "early"
        if checked.time() < time(22) and checked.date().isoformat() == state["last_mark"]
        else "night"
    )
    doc = dict(
        version=VERSION,
        target=day,
        previous=seal(state),
        stage=stage,
        prospective=False,
        checked_at=checked.isoformat(),
        paper_only=True,
    )
    try:
        data = selector(project, day, checked, cfg, state["positions"], provisional=True)
        if state["last_mark"] and data["signal"] != state["last_mark"]:
            raise ValueError("plan_a_preview_prior_mark_missing")
        proposal = risk.decide(data, state, cfg, allow=not disabled(project, state))
        doc.update(data, **proposal, complete=True)
    except Exception as exc:
        doc.update(complete=False, error=label_error(exc), orders=[])
    path = book / "previews" / day
    save(path / (stage + "-" + checked.strftime("%Y%m%d-%H%M%S-%f") + ".json"), doc)
    save(path / (stage + ".json"), doc)
    return doc


def decision(project, db, day, previous_day, cfg, clock, *, selector=sources.select):
    state = journal.state(db)
    checked = clock()
    allow = not disabled(project, state)
    data = dict(
        target=day,
        signal=previous_day,
        signals=[],
        company={},
        following=None,
        checked_at=checked.isoformat(),
    )
    reason = None
    if checked < stamp(day, 8, 45) and allow:
        try:
            data = selector(project, day, checked, cfg, state["positions"])
            if data["signal"] != previous_day or data["target"] != day or data.get("early_summary"):
                raise ValueError("plan_a_input_date_mismatch")
        except Exception as exc:
            reason = label_error(exc)
            allow = False
            if clock() < stamp(day, 8, 30):
                return None, reason
            data = dict(
                target=day,
                signal=previous_day,
                signals=[],
                company={},
                following=None,
                checked_at=checked.isoformat(),
            )
    else:
        reason = "operator_or_risk_stop" if not allow else "selection_window_missed"
        allow = False
    at = clock()
    prospect = stamp(day, 8, 15) <= at < stamp(day, 9)
    allow = allow and not disabled(project, state) and prospect and at < stamp(day, 8, 45)
    if not allow:
        reason = reason or "preopen_window_or_stop"
        if prospect:
            try:
                refs = []
                data["company"] = sources.company_guards(
                    project, previous_day, day, at, refs, set(state["positions"])
                )
                data["input_refs"] = refs
                data["following"] = calendar(project, at)[calendar(project, at).index(day) + 1]
            except Exception:
                data["company"] = {}
    plan = risk.decide(data, state, cfg, allow=allow)
    at = clock()
    if at >= stamp(day, 9):
        prospect = False
    if not prospect or at >= stamp(day, 8, 45) or disabled(project, state):
        if plan["orders"]:
            plan = risk.decide(data, state, cfg, allow=False)
        allow = False
        reason = reason or "preopen_window_or_stop"
    doc = dict(
        data,
        **plan,
        status="ready" if allow else "exits_only" if prospect else "missed_preopen",
        reason=reason,
        prospective=prospect,
        recorded_at=at.isoformat(),
        version=VERSION,
        previous=seal(state),
        paper_only=True,
    )
    journal.record(root(project), db, day, "decision", doc)
    return doc, reason


def gate(project, db, doc, cfg, clock):
    day = doc["target"]
    if (
        not doc["prospective"]
        or doc["status"] != "ready"
        or not doc["orders"]
        or not stamp(day, 8, 55) <= clock() < stamp(day, 9)
    ):
        return None
    approved, denied = {}, {}
    if (
        not disabled(project, journal.state(db))
        and not inactive_panel(project, day)
        and not entry_stop(project, day)
    ):
        approved, denied = boards.authorize(project, doc, cfg)
    if (
        disabled(project, journal.state(db))
        or inactive_panel(project, day)
        or entry_stop(project, day)
    ):
        approved = {}
        denied = {r["code"]: "operator_stop" for r in doc["orders"]}
    at = clock()
    if at >= stamp(day, 9):
        return None
    result = dict(
        target=day,
        recorded_at=at.isoformat(),
        decision=seal(doc),
        approved=approved,
        denied=denied,
        paper_only=True,
    )
    journal.record(root(project), db, day, "gate", result)
    return result


def settle(project, db, doc, permit, cfg, clock):
    day = doc["target"]
    cutoff = clock()
    try:
        raw, refs = account.bars_for(project, day, doc["watch_codes"], cutoff)
    except Exception as exc:
        return None, label_error(exc)
    cancel = entry_stop(project, day) if permit and permit["approved"] else None
    close = account.replay(project, journal.state(db), doc, permit, raw, cfg, cancel=cancel)
    close["state"]["last_session"] = dict(
        day=day,
        candidates=len(doc["orders"]) if doc["status"] == "ready" else None,
        decision_at=doc["recorded_at"],
        gate_at=permit["recorded_at"] if permit else None,
        rejected=len(permit["denied"]) if permit else None,
        buys=sum(o["side"] == "BUY" and o["filled_qty"] > 0 for o in close["orders"]),
        sales=sum(o["side"] == "SELL" and o["filled_qty"] > 0 for o in close["orders"]),
    )
    close.update(
        recorded_at=clock().isoformat(),
        sources=refs,
        checked_at=cutoff.isoformat(),
        paper_only=True,
        decision_state=doc["status"],
    )
    journal.record(root(project), db, day, "close", close)
    return close, None


def report(
    project, state, at, target, *, doc=None, permit=None, early=None, issue=None, status=None
):
    book = root(project)
    row = dict(
        SPEC,
        **{k: v for k, v in state.items() if k not in SPEC},
        checked_at=at.isoformat(),
        next_entry=target,
        valuation_complete=not state["reviews"],
        holdings_date=state["last_mark"],
        issue=issue,
    )
    if doc:
        count = len(doc["orders"]) if doc["status"] == "ready" else None
        row.update(
            last_decision=doc["signal"],
            decision_status=doc["status"],
            decision_recorded_at=doc["recorded_at"],
            candidate_count=count,
            order_count=len(permit["approved"]) if permit else 0 if count == 0 else None,
            picks=doc["orders"],
            exits=doc["exits"],
            broker_symbols_requested=len(doc["watch_codes"]),
            gate_errors=len(permit["denied"]) if permit else None,
            gate_at=permit["recorded_at"] if permit else None,
        )
        if count == 0:
            row.update(no_buy_reason="条件を満たす新規買い候補なし")
        if count and at >= stamp(target, 9) and not permit:
            row["issue"] = "寄付前の板確認なし・買付なし"
            status = "needs_review"
        if permit and permit["denied"]:
            row["issue"] = "寄付前の板または規制を確認できず除外"
        if count and entry_stop(project, doc["target"]):
            row.update(order_count=0, issue="寄付前に停止を確認・本日の新規買いなし")
            status = "exits_only"
        if doc["status"] != "ready":
            row["issue"] = doc["reason"]
            status = "missed_preopen" if not doc["prospective"] else "exits_only"
    elif state.get("last_issue"):
        row["issue"] = state["last_issue"]
        status = status or "missed_preopen"
    if early is None:
        # Keep the latest matching estimate visible across morning invocations.
        # A preview is never an authorization or a substitute for the decision.
        for phase in ("night", "early"):
            try:
                prior = read(book / "previews" / target / (phase + ".json"))
                if (
                    prior["version"] == VERSION
                    and prior["target"] == target
                    and prior["previous"] == seal(state)
                    and prior["prospective"] is False
                    and prior["paper_only"] is True
                    and type(prior["complete"]) is bool
                    and isinstance(prior["orders"], list)
                    and at.isoformat() >= prior["checked_at"]
                ):
                    early = prior
                    break
            except (KeyError, ValueError, OSError, TypeError):
                continue
    if early:
        row.update(
            preview_target=early["target"],
            preview_at=early["checked_at"],
            preview_count=len(early["orders"]) if early["complete"] else None,
            preview_complete=early["complete"],
            preview_issue=early.get("error"),
        )
    if state["reviews"] or (book / "HALT.json").exists() or state["halt_active"]:
        status = "needs_review"
        row.update(
            halt_active=True, issue=row["issue"] or "新規買い停止・口座の検算と保有状況を確認"
        )
    elif stopped(project):
        status = "operator_stop"
    row["status"] = status or (
        "waiting_first_gate"
        if at.date().isoformat() < START
        else "waiting_close"
        if doc
        else "settled"
        if state["last_mark"]
        else "waiting_0815"
    )
    row["allow_entries"] = bool(
        doc
        and doc["status"] == "ready"
        and not disabled(project, state)
        and not entry_stop(project, doc["target"])
        and bool(doc["orders"])
        and (not permit or bool(permit["approved"]))
        and not (at >= stamp(target, 9) and not permit)
    )
    row["review_count"] = len(state["reviews"])
    save(book / "status.json", row)
    return row


def prepare(project, *, clock=now, selector=sources.select):
    project = Path(project).resolve()
    cfg = settings(project)
    at = clock()
    if at.date().isoformat() >= START and not (root(project) / "journal.sqlite").exists():
        if at >= stamp(START, 8, 15):
            raise ValueError("plan_a_preparation_deadline_passed")
    with journal.writer(project, cfg, at) as db:
        if journal.event(db, START, "decision") or journal.state(db)["sessions"]:
            raise ValueError("plan_a_already_running")
        early = preview(project, db, START, cfg, clock, selector=selector)
        return report(
            project,
            journal.state(db),
            clock(),
            START,
            early=early,
            status="waiting_first_gate" if early["complete"] else "waiting_for_inputs",
            issue=early.get("error"),
        )


def run(project, clock=now, *, selector=sources.select):
    at = clock()
    if at.utcoffset() != timedelta(hours=9):
        raise ValueError("plan_a_jst_required")
    today = at.date().isoformat()
    if today < START:
        return snapshot(project)
    cfg = settings(project)
    days = calendar(project, at)
    with journal.writer(project, cfg) as db:
        state = journal.state(db)
        idx = days.index(state["last_mark"]) + 1 if state["last_mark"] else 0
        while days[idx] <= today:
            day = days[idx]
            previous = state["last_mark"]
            if previous is None:
                previous = sources.sessions(project, day, at)[1][-1]
            dec = journal.event(db, day, "decision")
            if not dec and clock() < stamp(day, 8, 15):
                return report(project, state, clock(), day, status="waiting_0815")
            if not dec:
                dec, why = decision(project, db, day, previous, cfg, clock, selector=selector)
                if dec is None:
                    return report(
                        project, state, clock(), day, status="waiting_for_inputs", issue=why
                    )
            remember_stop(project, day, clock())
            permit = journal.event(db, day, "gate") or gate(project, db, dec, cfg, clock)
            if clock() < stamp(day, 16, 30):
                return report(project, state, clock(), day, doc=dec, permit=permit)
            close, why = settle(project, db, dec, permit, cfg, clock)
            if not close:
                return report(
                    project,
                    state,
                    clock(),
                    day,
                    doc=dec,
                    permit=permit,
                    status="waiting_close_inputs",
                    issue=why,
                )
            state = close["state"]
            idx += 1
        early = None
        target = days[idx]
        if today == state["last_mark"] and at.time() >= time(18, 45):
            early = preview(project, db, target, cfg, clock, selector=selector)
        return report(project, state, clock(), target, early=early)


def snapshot(project):
    try:
        settings(project)
        book = root(project)
        row = read(book / "status.json")
        if (
            any(row.get(k) != v for k, v in SPEC.items())
            or not isinstance(row["positions"], dict)
            or not (book / "journal.sqlite").is_file()
        ):
            raise ValueError("plan_a_identity")
        head = read(book / "head.json")
        state = read(book / "state.json")
        if seal(state) != head["state"] or any(row.get(k) != v for k, v in state.items()):
            raise ValueError("plan_a_stale_projection")
        journal.confirm_head(book, head, state)
        if (book / "HALT.json").exists():
            row.update(
                status="needs_review",
                allow_entries=False,
                halt_active=True,
                issue="口座照合を確認・新規停止",
            )
        elif stopped(project):
            row.update(status="operator_stop", allow_entries=False, issue="新規停止中")
        return row
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return dict(
            SPEC, status="needs_review", issue="プランAの台帳と登録を確認", allow_entries=False
        )


def scheduled(project, *, clock=now, collect=False):
    project = Path(project).resolve()
    if not present(project):
        return None
    try:
        if collect:
            at = clock()
            day = at.date().isoformat()
            if day < START or stopped(project) or not (root(project) / "journal.sqlite").is_file():
                return None
            settings(project)
            days = calendar(project, at)
            if day not in days:
                return None
            target = day if at.time() < time(9) else days[days.index(day) + 1]
            with single_writer(root(project) / "inputs"):
                return refresh.collect(project, target, clock)
        return run(project, clock)
    except Exception as exc:
        if str(exc) == "broker_state_already_open":
            return dict(status="busy")
        # An independent data issue must never suppress another plan's update.
        reason = label_error(exc)
        status = dict(
            SPEC,
            status="needs_review",
            issue=reason,
            allow_entries=False,
            checked_at=clock().isoformat(),
        )
        try:
            book = root(project)
            if not collect:
                if reason.startswith(
                    (
                        "plan_a_audit",
                        "plan_a_journal",
                        "plan_a_ledger",
                        "plan_a_double",
                        "plan_a_configuration",
                        "plan_a_frozen",
                        "plan_a_orphan",
                        "plan_a_terms",
                    )
                ) or isinstance(exc, sqlite3.DatabaseError):
                    save(book / "HALT.json", status)
                save(book / "status.json", status)
            save(book / "errors" / clock().strftime("%Y%m%d-%H%M%S-%f.json"), status)
        except (OSError, ValueError):
            pass
        return status
