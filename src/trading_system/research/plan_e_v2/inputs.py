"""Plan E v2 inputs, isolated from the frozen Plan E v1 decision layer.

Market, disclosure, corporate and JSF receipt validation reuse v1 readers.
v2 also separates JPX's other ex-rights events from confirmed actions.
"""

import math
from datetime import datetime, time
from pathlib import Path

import numpy as np
import pandas as pd

from .. import plan_e_inputs as frozen
from .. import plan_e_sor as sor
from .rights import disclosure_hints

shared = frozen.shared
JST = frozen.JST
ERRORS = frozen.ERRORS
_topix = frozen._topix
_corporate = frozen._corporate
_d_raw = frozen._d_raw
_d_screen = frozen._d_screen
_v_universe = frozen._v_universe
_financials = frozen._financials
_splits = frozen._splits
_value_features = frozen._value_features
_number = frozen._number
value_empty = frozen.value_empty

# Existing V21 LiveStrategyConfig, hash-verified daily_runner.py:
# 31fbe4828e078dd90b3c28d3a0f59f4ee9fb7421950af5ad961213cc41e73115.
# This is the pre-existing finite-balance/positive-close coverage requirement,
# not a threshold calibrated to Plan E v2 results or its D candidate count.
MIN_VALID_JSF_SYMBOLS = 500


def _credit_sufficiency(bars, today, previous, signal, previous_day, refs):
    """Require the existing coverage floor independently on both dated balances."""
    counts, eligible = {}, {}
    for day, balances in ((signal, today), (previous_day, previous)):
        prices = bars.loc[bars.Date.eq(day), ["Code", "C"]]
        if prices.Code.duplicated().any() or balances.Code.duplicated().any():
            raise ValueError("d_duplicate_jsf_or_dated_prices:" + day)
        close = pd.to_numeric(prices.C, errors="raise")
        valid_prices = set(prices.loc[np.isfinite(close) & close.gt(0), "Code"])
        values = balances[["MarginLoan", "StockLoan"]].apply(pd.to_numeric, errors="raise")
        finite = np.isfinite(values).all(axis=1) & values.ge(0).all(axis=1)
        eligible[day] = valid_prices & set(balances.loc[finite, "Code"])
        counts[day] = len(eligible[day])
    refs.append(
        dict(
            dataset="plan_e_v2_jsf_sufficiency",
            definition="each_balance_date_finite_balance_intersect_own_positive_close",
            joined_counts=counts,
            paired_matched_count=len(eligible[signal] & eligible[previous_day]),
            minimum=MIN_VALID_JSF_SYMBOLS,
            criterion_source="frozen_v21_daily_runner.LiveStrategyConfig.min_valid_jsf_symbols",
        )
    )
    for day, count in counts.items():
        if count < MIN_VALID_JSF_SYMBOLS:
            raise ValueError(f"insufficient_jsf_join:{day}:{count}<{MIN_VALID_JSF_SYMBOLS}")
    paired = len(eligible[signal] & eligible[previous_day])
    if paired < MIN_VALID_JSF_SYMBOLS:
        raise ValueError(f"insufficient_jsf_pair_join:{paired}<{MIN_VALID_JSF_SYMBOLS}")


def _v_decision(
    frame, state, cfg, signal, target, capital, off, candidate_audit=None, new_exclusions=()
):
    """Use effective V capital; retain whole holdings that fit in ranked order.

    The caller halves capital for a headwind quarter before this function.
    Retention uses signal-close prices and actual shares, never stale marks or
    next-session prices. Non-fitting holdings are sold at the next open by the
    ordinary execution path. New purchases keep the ordinary capital/15 rule.
    """
    excluded = set()
    managed = "capital_management" in cfg
    if off or managed:
        vc = cfg["v"]
        ok = (
            frame.bps.gt(0)
            & frame.op.gt(0)
            & frame.eps.gt(0)
            & frame.pbr.between(vc["pbr_min"], vc["pbr_max"])
            & frame.div_yield.between(vc["div_min"], vc["div_max"])
        )
        ranked = frame.loc[ok].sort_values(
            ["div_yield", "Turnover", "Code"], ascending=[False, False, True]
        )
        positions = {p["code"]: p for p in state["positions"] if p["strategy"] == "V"}
        remaining = capital
        for row in ranked.to_dict("records"):
            pos = positions.get(row["Code"])
            if pos is None:
                continue
            if managed and pos.get("sell_next_open"):
                excluded.add(row["Code"])
                continue
            shares, close = pos["shares"], row["Close"]
            if (
                not math.isfinite(shares)
                or shares <= 0
                or int(shares) != shares
                or not math.isfinite(close)
                or close <= 0
            ):
                raise ValueError("v_headwind_signal_holding_value_invalid:" + row["Code"])
            value = shares * close
            if value <= remaining:
                remaining -= value
            else:
                excluded.add(row["Code"])
    full = []
    orders, audit, sells, ranks = frozen._v_decision(
        frame.loc[~frame.Code.isin(excluded)],
        state,
        cfg,
        signal,
        target,
        capital,
        False,
        full,
        new_exclusions=new_exclusions,
    )
    source = {row["Code"]: row for row in frame.to_dict("records")}
    for record in full:
        if record["code"] in excluded:
            row = source[record["code"]]
            record.update(
                action="HEADWIND_SELL" if off else "DROP_SELL",
                disclosure_cutoff_ok=bool(row["disclosure_cutoff_ok"]),
                pbr=_number(row["pbr"]),
                expected_div_yield=_number(row["div_yield"]),
            )
    if candidate_audit is not None:
        candidate_audit.extend(dict(record) for record in full)
    actions = {"KEEP", "NEW_BUY", "DROP_SELL", "HEADWIND_SELL", "SKIPPED_UNIT"}
    audit = [dict(record) for record in full if record["action"] in actions]
    return orders, audit, sells, ranks


def prepare(project, signal, target, cutoff, state, cfg):
    """Return independent D/V readiness and all evidence; failures never become zeros."""
    return _prepare(project, signal, target, cutoff, state, cfg, morning=True)


def prepare_quarter(project, signal, target, asof, state, cfg):
    """Freeze quarter decisions after the signal close using only receipts by asof.

    Publication still stops at signal 15:00 JST. An incomplete evening remains
    unconfirmed; morning is a separate preparation with its own receipt cutoff.
    """
    asof = shared._stamp(asof)
    start = datetime.combine(pd.Timestamp(signal).date(), time(15, 30), JST)
    if asof.astimezone(JST).date().isoformat() != signal or asof < start:
        raise ValueError("quarter_asof_must_be_after_signal_close_before_target_day")
    result = _prepare(project, signal, target, asof, state, cfg, morning=False)
    result["prepared_at"] = asof.isoformat()
    result["publication_cutoff"] = signal + "T15:00:00+09:00"
    result["confirmation"] = (
        "confirmed" if result["v_ready"] else "unconfirmed_at_evening_receipt_cutoff"
    )
    return result


def _prepare(project, signal, target, cutoff, state, cfg, *, morning):
    cfg = sor.order_config(target, cfg)
    project = Path(project)
    cutoff = shared._stamp(cutoff)
    if morning:
        cutoff = min(cutoff, datetime.combine(pd.Timestamp(target).date(), time(8, 15), JST))
    gate = dict.fromkeys(
        (
            "jsf_ready_at_0815",
            "jsf_matched_count",
            "topix_prev_close",
            "topix_sma200",
            "regime_headwind",
            "d_raw_signal_count",
            "d_excluded_by_jsf_restrict",
            "d_excluded_by_corp_action",
            "v_rebalance_day",
        )
    )
    refs, errors = [], []
    out = dict(
        gate=gate,
        d_orders=[],
        v_orders=[],
        v_audit=[],
        v_sell=[],
        v_capital=float(state["nav"] * cfg["v_weight"]),
        refs=refs,
        errors=errors,
        d_ready=False,
        v_ready=False,
        ex_codes=[],
        blocked_codes=[],
        corporate_actions=[],
        corporate_unresolved=[],
        v_candidate_audit=[],
    )

    def failed(strategy, exc):
        errors.append(dict(strategy=strategy, reason=str(exc)))
        refs.extend(getattr(exc, "refs", []))

    try:
        source, sessions, bars, master = shared._market(project, signal, cutoff)
        if source.calendar(signal, target) != [signal, target]:
            raise ValueError("signal_target_not_adjacent_sessions")
        frame = shared._features(bars, sessions, master)
        raw = _d_raw(frame, cfg)
        gate["d_raw_signal_count"] = len(raw)
        gate["v_rebalance_day"] = (
            int(signal[5:7]) in cfg["v"]["months"] and signal[:7] != target[:7]
        )
    except ERRORS as exc:
        failed("market", exc)
        gate["batch_error_count"] = len(errors)
        return out
    held_codes = {p["code"] for p in state["positions"]}
    corporate_receipt_ok = True
    manifest_exclusions = set()
    try:
        actions, unresolved, corp_state = _corporate(project, target, cutoff, refs)
        manifest_exclusions = {
            a["code"] for a in actions if a["effective_date"] == target
        } | unresolved
        out["corporate_excluded_codes"] = sorted(manifest_exclusions)
        out.update(
            corporate_actions=actions,
            corporate_unresolved=sorted(held_codes & unresolved),
            corporate_schedule_state=corp_state,
        )
    except ERRORS as exc:
        corporate_receipt_ok = False
        out["corporate_unresolved"] = sorted(held_codes)
        failed("corporate_receipt", exc)
    public_ok = False
    blocked, ex_codes = set(), set()
    try:
        # D's first screen is independent of rights and credit. Include all holdings,
        # even those outside today's universe. V ranks the full universe on rebalance.
        relevant = held_codes | set(raw.Code)
        transfers = {
            action["new_code"]: action["code"]
            for action in out["corporate_actions"]
            if action.get("new_code")
            and action["code"] in held_codes
            and action["effective_date"] == target
        }
        relevant.update(transfers)
        if gate["v_rebalance_day"]:
            relevant.update(frame.loc[frame.IsEligible, "Code"])
        out["unrelated_rights_notes"] = []
        other_rights = {}
        try:
            blocked, ex_codes = shared._public(
                project,
                signal,
                target,
                cutoff,
                refs,
                relevant,
                out["unrelated_rights_notes"],
                other_rights,
            )
        except shared.UnknownRights as exc:
            # Keep the entry gate closed but do not strand unrelated existing exits.
            ex_codes = exc.actions
            unknown = {code for code, _ in exc.notes}
            affected = held_codes & unknown
            affected.update(transfers[c] for c in unknown if c in transfers)
            out["corporate_unresolved"] = sorted(set(out["corporate_unresolved"]) | affected)
            failed("corporate", exc)
        other_held = held_codes.intersection(other_rights)
        other_held.update(transfers[c] for c in other_rights if c in transfers)
        if other_rights:
            manifest_exclusions.update(other_rights)
            out["corporate_excluded_codes"] = sorted(manifest_exclusions)
            # A same-day split or transfer cannot explain a separate その他 event.
            out["corporate_unresolved"] = sorted(set(out["corporate_unresolved"]) | other_held)
            out["jpx_other_rights"] = [
                dict(
                    code=code,
                    notes=sorted(notes),
                    ex_date=target,
                    publication=signal,
                    disclosure_review=disclosure_hints(project, code, cutoff),
                    action="held_review"
                    if code in held_codes or code in transfers
                    else "exclude_new_entry",
                )
                for code, notes in sorted(other_rights.items())
            ]
        gate["d_excluded_by_corp_action"] = int(
            raw.Code.isin(blocked | ex_codes | manifest_exclusions).sum()
        )
        out.update(ex_codes=sorted(ex_codes), blocked_codes=sorted(blocked))
        sourced = {a["code"] for a in out["corporate_actions"] if a["effective_date"] == target}
        unresolved = (held_codes & ex_codes - sourced) | (held_codes - set(master.Code) - sourced)
        unresolved |= set(out["corporate_unresolved"])
        out["corporate_unresolved"] = sorted(unresolved)
        if unresolved:
            failed(
                "corporate_held",
                ValueError("unresolved_held_corporate_action:" + ",".join(sorted(unresolved))),
            )
        public_ok = (
            corporate_receipt_ok
            and not other_held
            and not any(e["strategy"] == "corporate" for e in errors)
        )
    except ERRORS + (ImportError,) as exc:
        failed("corporate", exc)
    try:
        close, sma, off = _topix(source, sessions, signal)
        gate.update(topix_prev_close=close, topix_sma200=sma, regime_headwind=off)
        if off and gate["v_rebalance_day"]:
            out["v_capital"] *= cfg["v"]["headwind_factor"]
    except ERRORS as exc:
        failed("topix", exc)
    if morning:
        try:
            today, previous = shared._credit(project, signal, target, sessions[-2], cutoff, refs)
            paired = set(today.Code) & set(previous.Code)
            valid_market = frame.loc[frame.Close.gt(0) & np.isfinite(frame.Close), "Code"]
            matched = len(set(valid_market) & paired)
            gate["jsf_matched_count"] = matched
            refs.append(
                dict(
                    dataset="jsf_match_population",
                    definition="positive_signal_close_intersect_two_consecutive_jsf_dates",
                    balance_dates=[signal, sessions[-2]],
                    count=matched,
                )
            )
            _credit_sufficiency(bars, today, previous, signal, sessions[-2], refs)
            gate["jsf_ready_at_0815"] = True
            if public_ok and gate["regime_headwind"] is not None:
                orders, counts = _d_screen(
                    frame,
                    today,
                    previous,
                    state,
                    cfg,
                    gate["regime_headwind"],
                    blocked | manifest_exclusions,
                    ex_codes,
                )
                counts.pop("jsf_matched_count", None)
                gate.update(counts)
                out.update(d_orders=orders, d_ready=True)
        except ERRORS as exc:
            gate["jsf_ready_at_0815"] = False
            failed("D", exc)
    if not gate["v_rebalance_day"]:
        out["v_ready"] = True  # No rebalance requested; D failures cannot force one.
    elif public_ok and gate["regime_headwind"] is not None:
        try:
            universe = _v_universe(frame, bars, sessions, cfg, blocked, ex_codes)
            disclosures = _financials(project, source, signal, cutoff, refs, True)
            held_v = [p for p in state["positions"] if p["strategy"] == "V"]
            statement_codes = set(
                disclosures.loc[disclosures.DocType.str.contains("FinancialStatements"), "Code"]
            )
            missing_held = {p["code"] for p in held_v if p["code"] not in statement_codes}
            for position in held_v:
                number = position.get("statement_no", position.get("financial_statement_no"))
                if (
                    number
                    and not (
                        (disclosures.Code == position["code"]) & (disclosures.DiscNo == number)
                    ).any()
                ):
                    missing_held.add(position["code"])
            if missing_held:
                raise ValueError(
                    "v_held_financial_snapshot_missing:" + ",".join(sorted(missing_held))
                )
            disclosures = disclosures.loc[disclosures.Code.isin(universe.Code)]
            splits = _splits(source, disclosures, signal)
            features = _value_features(universe, disclosures, splits, signal)
            if features.empty:
                features = value_empty()
            orders, audit, sell, ranks = _v_decision(
                features,
                state,
                cfg,
                signal,
                target,
                out["v_capital"],
                bool(gate["regime_headwind"]),
                out["v_candidate_audit"],
                new_exclusions=manifest_exclusions,
            )
            out.update(
                v_orders=orders, v_audit=audit, v_sell=sell, v_ranked_codes=ranks, v_ready=True
            )
            out["v_features"] = [
                {
                    k: (_number(v) if isinstance(v, (float, np.floating)) else v)
                    for k, v in record.items()
                }
                for record in features.to_dict("records")
            ]
        except ERRORS as exc:
            failed("V", exc)
    refs.extend(x for x in source.evidence() if x not in refs)
    gate["batch_error_count"] = len(errors)
    return out
