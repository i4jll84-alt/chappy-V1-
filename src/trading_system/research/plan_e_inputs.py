"""Prospective P1_DV3_50_50 inputs; no target-session bars or broker calls.

Financial publication (signal 15:00 JST) and receipt (morning cutoff) are
independent constraints. Missing D credit never disables a complete V decision.
"""

import hashlib
import json
import math
import re
import sqlite3
from datetime import datetime, time
from pathlib import Path
from urllib.parse import urlsplit

import duckdb
import numpy as np
import pandas as pd

from . import shared_c_inputs as shared
from .a0_5_inputs import bulk, checked, market_pages, sha

JST = shared.JST
FIN_COLUMNS = (
    "DiscDate Code DiscTime DiscNo DocType CurPerType CurPerEn CurFYEn NxtFYEn "
    "BPS OP FEPS NxFEPS FDivAnn NxFDivAnn"
).split()
FIN_VALUES = "BPS OP FEPS NxFEPS FDivAnn NxFDivAnn".split()
CORPORATE_ROOT = "data/plan-forward/inputs/plan-e/corporate-actions"
ERRORS = (OSError, ValueError, KeyError, TypeError, IndexError, sqlite3.Error, duckdb.Error)


def _corporate(project, target, cutoff, refs):
    """Accumulate all timely event receipts, retaining explicit revision history.

    A later unrelated receipt cannot erase an event. Corrections/cancellations
    require a stable event_id, next revision, and supersedes_sha256 matching the
    previous event payload. Receipt absence never proves absence of events.
    """
    receipts = []
    for path in (project / CORPORATE_ROOT).glob("*/manifest.json"):
        meta = json.loads(path.read_bytes())
        completed = shared._stamp(meta["completed_at"])
        if meta["state"] == "complete" and completed <= cutoff:
            receipts.append((completed, str(path), meta))
    if not receipts:
        refs.append(
            dict(
                dataset="plan_e_corporate",
                state="no_timely_manifest",
                cutoff=cutoff.isoformat(),
                absence_proves_no_event=False,
            )
        )
        return [], set(), "no_timely_manifest"
    ledger, history = {}, {}
    for completed, name, meta in sorted(receipts):
        path = Path(name)
        if not meta.get("sources"):
            raise ValueError("corporate_original_evidence_missing")
        source_refs = []
        for index, source in enumerate(meta["sources"]):
            origin = urlsplit(source["source_url"])
            if origin.scheme != "https" or not origin.netloc or origin.username or origin.password:
                raise ValueError("corporate_original_source_url_missing_or_invalid")
            published = shared._stamp(source["source_published_at"])
            observed = shared._stamp(source["observed_at"])
            available = shared._stamp(source["available_at"])
            if not published <= observed <= available <= completed <= cutoff:
                raise ValueError("corporate_source_receipt_time_invalid")
            checked(path.parent, source["path"], source["sha256"])
            source_ref = dict(
                dataset="plan_e_corporate",
                manifest=path.relative_to(project).as_posix(),
                manifest_sha256=sha(path),
                source_index=index,
                **source,
            )
            source_refs.append(source_ref)
            refs.append(source_ref)
        seen = set()
        for container in ("actions", "unresolved", "cancellations"):
            for event in meta.get(container, []):
                code = str(event["code"])
                if not re.fullmatch(r"[0-9A-Z]{4}0", code):
                    raise ValueError("corporate_event_requires_jquants_code")
                date = str(event["effective_date"])
                if pd.Timestamp(date).date().isoformat() != date:
                    raise ValueError("corporate_effective_date_invalid")
                index = event["source_index"]
                if type(index) is not int or not 0 <= index < len(source_refs):
                    raise ValueError("corporate_source_index_invalid")
                source = source_refs[index]
                kind = event["type"] if container == "actions" else container
                action = dict(
                    event,
                    code=code,
                    effective_date=date,
                    known_at=completed.isoformat(),
                    source_ref=source,
                )
                if container == "actions":
                    if kind in {"split", "transfer"}:
                        ratio = float(event["ratio"])
                        if not math.isfinite(ratio) or ratio <= 0:
                            raise ValueError("corporate_ratio_invalid")
                        action["ratio"] = ratio
                        if kind == "transfer" and (
                            ratio != 1 or not re.fullmatch(r"[0-9A-Z]{4}0", str(event["new_code"]))
                        ):
                            raise ValueError("corporate_transfer_requires_confirmed_one_to_one")
                    elif kind == "exit":
                        if event.get("last_trading_date") != date or event.get("phase") != "close":
                            raise ValueError("corporate_exit_requires_last_trading_close")
                    else:
                        raise ValueError("corporate_action_type_unsupported")
                elif container == "unresolved" and not event.get("reason"):
                    raise ValueError("corporate_unresolved_reason_missing")
                event_id = event.get("event_id", f"{kind}:{code}:{date}")
                if not isinstance(event_id, str) or not event_id.strip():
                    raise ValueError("corporate_event_id_invalid")
                revision = event.get("revision", 1)
                if type(revision) is not int or revision < 1:
                    raise ValueError("corporate_revision_invalid")
                if (event_id, revision) in seen:
                    raise ValueError("corporate_event_duplicate_in_receipt")
                seen.add((event_id, revision))
                excluded = {
                    "source_index",
                    "source_ref",
                    "known_at",
                    "event_id",
                    "revision",
                    "supersedes_sha256",
                }
                payload = {k: v for k, v in action.items() if k not in excluded}
                payload["record_kind"] = kind
                digest = hashlib.sha256(
                    json.dumps(
                        payload,
                        sort_keys=True,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        allow_nan=False,
                    ).encode()
                ).hexdigest()
                previous = ledger.get(event_id)
                duplicate = history.get((event_id, revision))
                if duplicate is not None:
                    if duplicate != digest:
                        raise ValueError("corporate_same_revision_conflict:" + event_id)
                    refs.append(
                        dict(
                            dataset="plan_e_corporate_duplicate",
                            event_id=event_id,
                            revision=revision,
                            event_sha256=digest,
                            source_ref=source,
                        )
                    )
                    continue
                if previous is None:
                    if (
                        revision != 1
                        or container == "cancellations"
                        or event.get("supersedes_sha256")
                    ):
                        raise ValueError("corporate_revision_base_missing:" + event_id)
                else:
                    if (
                        revision != previous["revision"] + 1
                        or event.get("supersedes_sha256") != previous["digest"]
                        or "event_id" not in event
                    ):
                        raise ValueError(
                            "corporate_revision_requires_explicit_predecessor:" + event_id
                        )
                    if shared._stamp(source["source_published_at"]) < shared._stamp(
                        previous["action"]["source_ref"]["source_published_at"]
                    ):
                        raise ValueError("corporate_revision_publication_regressed:" + event_id)
                action.update(event_id=event_id, event_revision=revision, event_sha256=digest)
                ledger[event_id] = dict(
                    revision=revision, digest=digest, action=action, container=container
                )
                history[event_id, revision] = digest
                refs.append(
                    dict(
                        dataset="plan_e_corporate_event",
                        event_id=event_id,
                        revision=revision,
                        event_sha256=digest,
                        record_kind=kind,
                        supersedes_sha256=event.get("supersedes_sha256"),
                        source_ref=source,
                    )
                )
    actions, unresolved, active_keys = [], set(), set()
    for item in ledger.values():
        action, container = item["action"], item["container"]
        if container == "cancellations":
            continue
        code, date = action["code"], action["effective_date"]
        if container == "unresolved":
            if date <= target:
                unresolved.add(code)
            continue
        key = action["type"], code, date
        if key in active_keys:
            raise ValueError("corporate_active_event_collision:" + code)
        active_keys.add(key)
        if date >= target:
            actions.append(action)
    return actions, unresolved, "verified_receipt"


def _topix(source, sessions, signal):
    frame = source.table("index", sessions[0], signal)
    if frame.Date.duplicated().any():
        raise ValueError("topix_duplicate_session")
    closes = pd.to_numeric(frame.set_index("Date").reindex(sessions).C, errors="raise")
    if len(closes) != 200 or not np.isfinite(closes).all() or closes.le(0).any():
        raise ValueError("topix_actual_200_sessions_missing")
    close, sma = float(closes.iloc[-1]), float(closes.mean())
    return close, sma, close < sma


def _financials(project, source, signal, cutoff, refs):
    """Hash-verified archived financials with complete trailing daily jobs."""
    root = project / "data/jquants"
    # All existing history, never a rolling financial age cutoff that changes
    # which still-current annual statement is selected.
    frames = bulk(
        root / "history", "/fins/summary", FIN_COLUMNS, "1900-01-01", signal, cutoff, refs
    )
    for ref in refs:
        if ref.get("endpoint") == "/fins/summary":
            if not ref.get("observed_at") or not ref.get("available_at"):
                raise ValueError("v_financial_receipt_time_missing")
            observed = shared._stamp(ref["observed_at"])
            available = shared._stamp(ref["available_at"])
            if not observed <= available <= cutoff:
                raise ValueError("v_financial_receipt_time_invalid")
    partitions = [r for r in source.parts if r[0] == "/fins/summary"]
    ranges = []
    for row in partitions:
        match = re.search(r"fins_summary_(\d{6}|\d{8})\.csv\.gz$", row[3] if len(row) > 3 else "")
        if match:
            value = match[1]
            if len(value) == 6:
                first = pd.Timestamp(value[:4] + "-" + value[4:] + "-01")
                last = first + pd.offsets.MonthEnd(0)
                ranges.append((first.date().isoformat(), last.date().isoformat()))
            else:
                day = datetime.strptime(value, "%Y%m%d").date().isoformat()
                ranges.append((day, day))
        elif row[1] is not None and row[2] is not None:
            ranges.append((row[1], row[2]))
    if not ranges or not frames:
        raise ValueError("v_financial_baseline_missing")
    extra = []
    replaced = set()
    for day in sorted(source.receipts):
        if day > signal:
            continue
        receipt = source.receipts[day]
        if "financials" not in receipt["jobs"]:
            continue
        rows = market_pages(root, receipt, "financials", "DiscDate", cutoff, refs)
        for row in rows:
            if set(FIN_COLUMNS) - set(row):
                raise ValueError("v_financial_daily_schema_missing:" + day)
        extra.extend(rows)
        replaced.add(day)
        receipt_path = root / "daily-snapshots" / day / "last_collection.json"
        refs.append(
            dict(
                dataset="v_financial_receipt",
                date=day,
                sha256=sha(receipt_path),
                completed_at=receipt["completed_at"],
            )
        )
    first_covered = min(first for first, _ in ranges)
    sessions = source.calendar(first_covered, signal)
    missing = sorted(
        day
        for day in sessions
        if day not in replaced and not any(first <= day <= last for first, last in ranges)
    )
    if missing:
        raise ValueError("v_financial_receipt_gaps:" + ",".join(missing))
    refs.append(
        dict(
            dataset="v_financial_scope",
            state="complete",
            first=first_covered,
            last=signal,
            scope="all_codes",
            sessions=len(sessions),
            partition_ranges=[list(r) for r in ranges],
            daily_replacement_dates=sorted(replaced),
        )
    )
    old = pd.concat(frames, ignore_index=True)
    df = (
        pd.concat(
            [
                old.loc[~old.DiscDate.isin(replaced)],
                *([pd.DataFrame(extra, columns=FIN_COLUMNS)] if extra else []),
            ],
            ignore_index=True,
        )[FIN_COLUMNS]
        .fillna("")
        .drop_duplicates()
    )
    if df.duplicated(["Code", "DiscNo"]).any():
        raise ValueError("v_conflicting_financial_versions")
    if not df.DiscTime.astype(str).str.fullmatch(r"\d{1,2}:\d{2}(:\d{2})?").all():
        raise ValueError("v_publication_time_missing")
    df["published"] = pd.to_datetime(
        df.DiscDate + " " + df.DiscTime, format="mixed", errors="raise"
    )
    df["published"] = df.published.dt.tz_localize(JST)
    public_cutoff = datetime.combine(pd.Timestamp(signal).date(), time(15), JST)
    df = df.loc[df.published.le(public_cutoff)].copy()
    for col in FIN_VALUES:
        df[col] = pd.to_numeric(df[col].replace("", None), errors="raise")
        if np.isinf(df[col]).any():
            raise ValueError("v_nonfinite_financial:" + col)
    return df.sort_values(["published", "DiscNo"])


def _value_features(universe, disclosures, splits, signal):
    """Latest statement plus later revisions for the same forecast fiscal year."""
    records = []
    groups = {code: group for code, group in disclosures.groupby("Code", sort=False)}
    for row in universe.to_dict("records"):
        code = row["Code"]
        docs = groups.get(code, pd.DataFrame())
        stmt = None
        revisions = {}
        for rec in docs.to_dict("records"):
            if "FinancialStatements" in rec["DocType"]:
                if not rec["CurPerEn"] or not rec["CurFYEn"]:
                    raise ValueError("v_statement_period_missing:" + code)
                if stmt is None or rec["CurPerEn"] >= stmt["CurPerEn"]:
                    stmt = rec
            elif "ForecastRevision" in rec["DocType"] and rec["CurFYEn"]:
                for col, nxt, kind in [
                    ("FEPS", "NxFEPS", "Earn"),
                    ("FDivAnn", "NxFDivAnn", "Dividend"),
                ]:
                    if pd.notna(rec[col]) or (rec["CurPerType"] == "FY" and kind in rec["DocType"]):
                        revisions[(rec["CurFYEn"], col)] = (rec, rec[col])
                    if rec["NxtFYEn"] and pd.notna(rec[nxt]):
                        revisions[(rec["NxtFYEn"], col)] = (rec, rec[nxt])
        base = dict(
            row,
            bps=None,
            eps=None,
            div=None,
            op=None,
            pbr=None,
            div_yield=None,
            disclosure_cutoff_ok=False,
        )
        if stmt is not None:

            def scale(rec):
                selected = splits.loc[
                    splits.Code.eq(code) & splits.Date.gt(rec["DiscDate"]) & splits.Date.le(signal),
                    "AdjFactor",
                ]
                return float(selected.prod())

            base.update(
                bps=stmt["BPS"] * scale(stmt),
                op=stmt["OP"],
                statement_no=stmt["DiscNo"],
                statement_at=stmt["published"].isoformat(),
                disclosure_cutoff_ok=True,
            )
            for key, col, nxt in [("eps", "FEPS", "NxFEPS"), ("div", "FDivAnn", "NxFDivAnn")]:
                next_year = pd.isna(stmt[col]) and (col == "FEPS" or stmt["CurPerType"] == "FY")
                field = nxt if next_year else col
                period = stmt["NxtFYEn"] if next_year else stmt["CurFYEn"]
                if not period and stmt["CurPerType"] != "FY":
                    period = stmt["CurFYEn"]
                doc, value = stmt, stmt[field]
                revision = revisions.get((period, col))
                if revision and (revision[0]["published"], revision[0]["DiscNo"]) > (
                    stmt["published"],
                    stmt["DiscNo"],
                ):
                    doc, value = revision
                base[key] = value * scale(doc)
                base[key + "_doc"] = doc["DiscNo"]
                base[key + "_at"] = doc["published"].isoformat()
                base[key + "_period"] = period
            if pd.notna(base["bps"]) and base["bps"] > 0:
                base["pbr"] = base["Close"] / base["bps"]
            base["div_yield"] = base["div"] / base["Close"]
        records.append(base)
    return pd.DataFrame(records)


def _v_universe(frame, bars, sessions, cfg, blocked, ex_codes):
    """Va is the provider's actual traded value, distinct from D's Close*Vo."""
    if bars.duplicated(["Date", "Code"]).any():
        raise ValueError("v_duplicate_bars")
    values = bars.pivot(index="Date", columns="Code", values="Va").reindex(sessions[-20:])
    values = values.apply(pd.to_numeric, errors="raise")
    if np.isinf(values).any().any() or values.lt(0).any().any():
        raise ValueError("v_invalid_traded_value")
    result = frame.copy()
    result["Turnover"] = result.Code.map(values.iloc[-1])
    result["Avg_Turnover20"] = result.Code.map(values.mean().where(values.notna().sum().eq(20)))
    eligible = (
        result.IsEligible
        & result.Close.ge(cfg["min_close"])
        & result.Turnover.ge(cfg["min_turnover"])
        & result.Avg_Turnover20.ge(cfg["min_avg20"])
        & result.ATR14.gt(0)
        & ~result.Code.isin(blocked | ex_codes)
    )
    return result.loc[eligible].copy()


def _splits(source, disclosures, signal):
    if disclosures.empty:
        return pd.DataFrame(columns=["Date", "Code", "AdjFactor"])
    # Only a current statement and newer revisions can contribute. Reading
    # every ten-year historical stock row would add no adjustment information.
    contributing = []
    for _, docs in disclosures.groupby("Code", sort=False):
        stmts = docs.loc[docs.DocType.str.contains("FinancialStatements")]
        if stmts.empty:
            continue
        stmt = stmts.sort_values(["CurPerEn", "published", "DiscNo"]).iloc[-1]
        contributing.append(stmt.DiscDate)
    if not contributing:
        return pd.DataFrame(columns=["Date", "Code", "AdjFactor"])
    first = min(contributing)
    bars = source.table("bars", first, signal)
    # Calendar coverage establishes that absence is not silently treated as no split.
    sessions = source.calendar(first, signal)
    if set(sessions) - set(bars.Date):
        raise ValueError("v_split_history_sessions_missing")
    if bars.duplicated(["Date", "Code"]).any():
        raise ValueError("v_split_history_duplicate")
    factors = pd.to_numeric(bars.AdjFactor, errors="raise")
    invalid = factors.isna() & bars.C.notna()
    if invalid.any() or np.isinf(factors).any() or factors.le(0).any():
        raise ValueError("v_split_history_invalid_factor")
    result = bars.loc[factors.notna() & factors.ne(1)].copy()
    if not result.ExRT.astype(str).isin(["1", "2"]).all():
        raise ValueError("v_unsupported_per_share_adjustment")
    result["AdjFactor"] = factors.loc[result.index]
    return result[["Date", "Code", "AdjFactor"]]


def _v_decision(
    frame, state, cfg, signal, target, capital, off, candidate_audit=None, new_exclusions=()
):
    held = {p["code"] for p in state["positions"] if p["strategy"] == "V"}
    vc = cfg["v"]
    alloc = capital / vc["slots"]
    f = frame.copy()
    ok = (
        f.bps.gt(0)
        & f.op.gt(0)
        & f.eps.gt(0)
        & f.pbr.between(vc["pbr_min"], vc["pbr_max"])
        & f.div_yield.between(vc["div_min"], vc["div_max"])
    )
    ranked = f.loc[ok].sort_values(
        ["div_yield", "Turnover", "Code"], ascending=[False, False, True]
    )
    orders, selected, actions = [], set(), {}
    for row in ranked.to_dict("records"):
        code = row["Code"]
        limit = math.floor(row["Close"] * vc["limit_mult"])
        cost = limit * cfg["lot"] * (1 + cfg["fee_rate"]) + cfg["fee_fixed"]
        continuing = code in held
        if off:
            action = "risk_off"
        elif not continuing and code in new_exclusions:
            action = "corporate_action_new_entry_excluded"
        elif len(selected) >= vc["slots"]:
            action = "rank_reject"
        elif not continuing and cost > alloc:
            action = "SKIPPED_UNIT"
        else:
            selected.add(code)
            action = "KEEP" if continuing else "NEW_BUY"
            if not continuing:
                orders.append(dict(code=code, limit_price=limit))
        actions[code] = action
    audit = []
    for row in f.to_dict("records"):
        audit.append(
            dict(
                judge_date=signal,
                exec_date=target,
                code=row["Code"],
                action=actions.get(
                    row["Code"],
                    "financial_reject"
                    if row["disclosure_cutoff_ok"]
                    else "no_eligible_statement_in_complete_archive",
                ),
                disclosure_cutoff_ok=bool(row["disclosure_cutoff_ok"]),
                pbr=_number(row["pbr"]),
                expected_div_yield=_number(row["div_yield"]),
                target_alloc_yen=alloc,
                recalc_alloc_yen=None,
                exec_qty=None,
            )
        )
    for code in sorted(held - set(f.Code)):
        audit.append(
            dict(
                judge_date=signal,
                exec_date=target,
                code=code,
                action="SELL",
                disclosure_cutoff_ok=None,
                pbr=None,
                expected_div_yield=None,
                target_alloc_yen=alloc,
                recalc_alloc_yen=None,
                exec_qty=None,
            )
        )
    sells = sorted(held - selected)
    for record in audit:
        if record["code"] in sells:
            record["action"] = "HEADWIND_SELL" if off else "DROP_SELL"
    if candidate_audit is not None:
        candidate_audit.extend(dict(record) for record in audit)
    audit = [
        r
        for r in audit
        if r["action"] in {"KEEP", "NEW_BUY", "DROP_SELL", "HEADWIND_SELL", "SKIPPED_UNIT"}
    ]
    return orders, audit, sells, ranked.Code.tolist()


def _number(value):
    return float(value) if value is not None and pd.notna(value) and math.isfinite(value) else None


def _d_screen(frame, today, previous, state, cfg, off, blocked, ex_codes, *, audit=None):
    raw = _d_raw(frame, cfg)
    orders, counts = _d_orders(
        raw, today, previous, state, cfg, off, blocked, ex_codes, audit=audit
    )
    valid = frame.loc[frame.Close.gt(0) & np.isfinite(frame.Close), "Code"]
    counts["jsf_matched_count"] = len(set(valid) & set(today.Code) & set(previous.Code))
    return orders, counts


def _d_raw(frame, cfg):
    d = cfg["d"]
    return frame.loc[
        frame.IsEligible
        & frame.Close.ge(cfg["min_close"])
        & frame.ATR14.gt(0)
        & frame.Turnover.ge(cfg["min_turnover"])
        & frame.Avg_Turnover20.ge(cfg["min_avg20"])
        & frame.Close.gt(frame.SMA200)
        & frame.RSI5.le(d["rsi_max"])
        & frame.Prev_Close.lt(frame.Prev_BB_Lower2)
        & (frame.Close.gt(frame.Open) | frame.Volume.gt(frame.Prev_Avg_Vol5 * d["volume_mult"]))
        & (frame.ATR14 / frame.Close).ge(d["atr_ratio_min"])
    ].copy()


def _d_orders(raw, today, previous, state, cfg, off, blocked, ex_codes, *, audit=None):
    d = cfg["d"]
    cols = ["Code", "MarginLoan", "StockLoan"]
    if today.Code.duplicated().any() or previous.Code.duplicated().any():
        raise ValueError("d_duplicate_jsf")
    pair = today.merge(previous[cols], on="Code", suffixes=("", "Prev"), validate="one_to_one")
    restrict = set(pair.loc[pair.Restriction.fillna("").astype(str).str.strip().ne(""), "Code"])
    good = pair.loc[
        ~pair.Code.isin(restrict)
        & (pair.MarginLoan - pair.StockLoan).le(pair.MarginLoanPrev - pair.StockLoanPrev),
        "Code",
    ]
    candidate = raw.loc[raw.Code.isin(good) & ~raw.Code.isin(blocked | ex_codes)]
    excluded = {}
    if audit is not None:
        paired, allowed, public_block = set(pair.Code), set(good), blocked | ex_codes
        for code in raw.Code:
            if code in public_block:
                excluded[code] = ["corporate_restriction"]
            elif code not in paired:
                excluded[code] = ["missing_jsf_pair"]
            elif code in restrict:
                excluded[code] = ["jsf_restriction"]
            elif code not in allowed:
                excluded[code] = ["jsf_net_loan_increased"]
    candidate = candidate.sort_values(["RSI5", "Turnover", "Code"], ascending=[True, False, True])
    factor = d["headwind_factor"] if off else 1
    held = {p["code"] for p in state["positions"] if p["strategy"] == "D"}
    orders = []
    for row in candidate.itertuples():
        if row.Code in held:
            excluded[row.Code] = ["already_held"]
            continue
        limit = math.floor(row.Close * d["limit_mult"])
        unit = limit * cfg["lot"]
        position_lots = math.floor(d["position_cap"] * factor / unit)
        risk_lots = math.floor(d["risk_cap"] * factor / (row.ATR14 * d["stop_atr"] * cfg["lot"]))
        lots = min(position_lots, risk_lots)
        if lots <= 0 and audit is not None:
            excluded[row.Code] = [
                reason
                for cap, reason in (
                    (position_lots, "below_position_lot"),
                    (risk_lots, "below_risk_lot"),
                )
                if cap <= 0
            ]
        if lots > 0:
            shares = lots * cfg["lot"]
            orders.append(
                dict(
                    code=row.Code,
                    limit_price=limit,
                    shares=shares,
                    atr14=float(row.ATR14),
                    reserve=limit * shares * (1 + cfg["fee_rate"]) + cfg["fee_fixed"],
                )
            )
    if audit is not None:
        audit.extend(dict(code=code, reasons=excluded.get(code, [])) for code in sorted(raw.Code))
    return orders, dict(
        d_raw_signal_count=len(raw),
        jsf_matched_count=len(set(raw.Code) & set(pair.Code)),
        d_excluded_by_jsf_restrict=int(raw.Code.isin(restrict).sum()),
        d_excluded_by_corp_action=int(raw.Code.isin(blocked | ex_codes).sum()),
    )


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
        gate["d_raw_signal_count"] = len(_d_raw(frame, cfg))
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
        blocked, ex_codes = shared._public(
            project, signal, target, cutoff, refs, set(frame.loc[frame.IsEligible, "Code"])
        )
        gate["d_excluded_by_corp_action"] = int(
            _d_raw(frame, cfg).Code.isin(blocked | ex_codes | manifest_exclusions).sum()
        )
        out.update(ex_codes=sorted(ex_codes), blocked_codes=sorted(blocked))
        held = {p["code"] for p in state["positions"]}
        sourced = {a["code"] for a in out["corporate_actions"] if a["effective_date"] == target}
        unresolved = (held & ex_codes - sourced) | (held - set(master.Code) - sourced)
        unresolved |= set(out["corporate_unresolved"])
        out["corporate_unresolved"] = sorted(unresolved)
        if unresolved:
            failed(
                "corporate_held",
                ValueError("unresolved_held_corporate_action:" + ",".join(sorted(unresolved))),
            )
        public_ok = corporate_receipt_ok
    except ERRORS + (ImportError,) as exc:
        failed("corporate", exc)
    try:
        close, sma, off = _topix(source, sessions, signal)
        gate.update(topix_prev_close=close, topix_sma200=sma, regime_headwind=off)
    except ERRORS as exc:
        failed("topix", exc)
    if morning:
        try:
            today, previous = shared._credit(project, signal, target, sessions[-2], cutoff, refs)
            gate["jsf_ready_at_0815"] = True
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
            if gate["regime_headwind"]:
                orders, audit, sell, ranks = _v_decision(
                    value_empty(),
                    state,
                    cfg,
                    signal,
                    target,
                    out["v_capital"],
                    True,
                    out["v_candidate_audit"],
                    new_exclusions=manifest_exclusions,
                )
                out.update(v_orders=orders, v_audit=audit, v_sell=sell, v_ready=True)
            else:
                universe = _v_universe(frame, bars, sessions, cfg, blocked, ex_codes)
                disclosures = _financials(project, source, signal, cutoff, refs)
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
                    False,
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


def value_empty():
    """Known-empty eligible universe; distinct from an input read failure."""
    return pd.DataFrame(
        columns=[
            "Code",
            "Close",
            "Turnover",
            "bps",
            "op",
            "eps",
            "pbr",
            "div_yield",
            "disclosure_cutoff_ok",
        ]
    )
