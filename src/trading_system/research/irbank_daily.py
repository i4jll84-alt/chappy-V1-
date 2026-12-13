"""Daily, authorization-bounded IRBANK archival in the configured research order."""

import argparse
import hashlib
import json
import os
import re
import sqlite3
from contextlib import closing, redirect_stdout
from datetime import date, datetime, timedelta
from math import ceil
from pathlib import Path

from trading_system.brokers.locking import single_writer

from . import irbank_jsf as jsf
from .irbank_first5 import safe_check

FIXED_JSF_PHASES = {"history", "first5_required", "history_required", "first5"}


def fixed_history_key(root, phases, policy_sha):
    """Identify the validated fixed inputs and on-disk archive without decoding pages."""
    digest = hashlib.sha256(policy_sha.encode())
    digest.update(json.dumps(phases).encode())
    for name in ("universe.json", "technical-candidates.json"):
        path = root / name
        if path.exists():
            digest.update(hashlib.sha256(path.read_bytes()).digest())
            digest.update(path.with_suffix(".sha256").read_bytes())
    for name in (
        "irbank_daily",
        "irbank_jsf",
        "irbank_priority",
        "irbank_required",
        "irbank_universe",
    ):
        digest.update(Path(__file__).with_name(name + ".py").read_bytes())

    def add_file(entry, name):
        info = entry.stat(follow_symlinks=False)
        digest.update(json.dumps((name, info.st_size, info.st_mtime_ns, info.st_ctime_ns)).encode())

    def add_tree(path, prefix):
        with os.scandir(path) as entries:
            for entry in sorted(entries, key=lambda item: item.name):
                name = prefix + "/" + entry.name
                if entry.is_dir(follow_symlinks=False):
                    add_tree(Path(entry.path), name)
                elif entry.name.endswith(".json"):
                    add_file(entry, name)

    with os.scandir(root) as entries:
        for entry in sorted(entries, key=lambda item: item.name):
            if re.fullmatch(r"[0-9A-Z]{4}\.json", entry.name):
                add_file(entry, entry.name)
    for tree in [
        root / "raw",
        *(root / "state" / p.replace("_required", "-required") for p in phases),
    ]:
        if tree.is_dir():
            add_tree(tree, tree.relative_to(root).as_posix())
    return digest.hexdigest()


def verified_history_batches(root, path, phases, policy_sha):
    try:
        checkpoint = json.loads(path.read_bytes())
        batches = checkpoint["batches"]
        if (
            [row["phase"] for row in batches] == phases
            and all(row["state"] == "complete" and row["remaining"] == 0 for row in batches)
            and checkpoint["key"] == fixed_history_key(root, phases, policy_sha)
        ):
            return [dict(row, requests_this_run=0, reused_completion=True) for row in batches]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return []


def activate_pending_policy(root):
    """Switch a staged policy between runs while both archival writers are idle."""
    pending = root / "acquisition-policy.pending.json"
    if not pending.is_file():
        return True
    try:
        with single_writer(root / "daily-dispatch"), single_writer(root / "dispatch"):
            if not pending.is_file():
                return True
            change = json.loads(pending.read_bytes())
            path = root / "acquisition-policy.json"
            current = path.read_bytes()
            policy = change["policy"]
            if json.loads(current) != policy:
                if hashlib.sha256(current).hexdigest() != change["replaces_sha256"]:
                    raise jsf.Halt("pending_policy_source_changed")
                from .irbank_budget import data_totals, total_ceiling

                total_ceiling(policy)
                with closing(
                    sqlite3.connect(
                        (root / "requests.sqlite").resolve().as_uri() + "?mode=ro",
                        uri=True,
                    )
                ) as db:
                    data_totals(policy, db)
                jsf.save(path, policy)
            pending.unlink()
    except ValueError as exc:
        if str(exc) == "broker_state_already_open":
            return False
        raise
    return True


def inspect(root, stamp=None):
    root = Path(root)
    stamp = (stamp or jsf.now()).astimezone(jsf.JST)
    raw_policy = (root / "acquisition-policy.json").read_bytes()
    policy = json.loads(raw_policy)
    if policy.get("quota_accounting") != "data_only":
        raise jsf.Halt("daily_requires_data_only_accounting")
    from .irbank_budget import scheduled_daily_cap, total_ceiling

    ceiling = total_ceiling(policy)
    schedule = policy["daily_schedule"]
    start = date.fromisoformat(schedule["from"])
    through = date.fromisoformat(schedule["through"])
    begins = datetime.fromisoformat(policy["starts_at"])
    ends = datetime.fromisoformat(policy["ends_before"])
    if (
        begins.utcoffset() is None
        or ends.utcoffset() is None
        or not begins.date() <= start <= through <= ends.date()
        or type(policy["max_total_requests"]) is not int
        or not 1 <= policy["max_total_requests"] <= ceiling
        or type(policy.get("initial_data_requests")) is not int
        or not 0 <= policy["initial_data_requests"] <= policy["initial_requests"]
    ):
        raise jsf.Halt("invalid_daily_policy")
    try:
        cap = scheduled_daily_cap(policy, stamp.date(), start, through)
    except (TypeError, ValueError) as exc:
        raise jsf.Halt("invalid_daily_policy") from exc
    day = stamp.date().isoformat()
    # Read-only: a missing request ledger must never reset the allowance.
    with closing(
        sqlite3.connect((root / "requests.sqlite").resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        daily = db.execute(
            "SELECT count(*) FROM requests WHERE day=? AND kind='data'", (day,)
        ).fetchone()[0]
        from .irbank_budget import data_totals

        totals = data_totals(policy, db)
    daily += policy["initial_data_requests"] if stamp.date() == begins.date() else 0
    total = totals["lifetime"]
    state = "due"
    if stamp >= ends or stamp.date() > through:
        state = "expired"
    elif stamp < begins or stamp.date() < start:
        state = "not_started"
    elif totals["budget"] >= policy["max_total_requests"]:
        state = "trial_budget_exhausted"
    elif daily >= cap:
        state = "daily_quota_reached"
    return {
        "state": state,
        "date": day,
        "checked_at": stamp.isoformat(),
        "policy_sha256": hashlib.sha256(raw_policy).hexdigest(),
        "policy_update_pending": (root / "acquisition-policy.pending.json").is_file(),
        "first_date": start.isoformat(),
        "last_date": through.isoformat(),
        "ends_before": ends.isoformat(),
        "daily_data_attempts": daily,
        "total_data_attempts": total,
        "daily_data_limit": cap,
        "total_data_limit": policy["max_total_requests"],
        "remaining_daily_data": max(0, cap - daily),
        "trial_data_attempts": totals["budget"],
        "preserved_prior_data_attempts": totals["prior"],
        "trial_budget_start": totals["start"],
        "remaining_trial_data": max(0, policy["max_total_requests"] - totals["budget"]),
        "budget_mode": "paid_extension" if policy.get("paid_extension") else "trial",
        "authorized_period_data_attempts": totals["budget"],
        "remaining_authorized_data": max(0, policy["max_total_requests"] - totals["budget"]),
    }


def disclosure_outlook(root, policy, inventory):
    """Estimate document capacity when all issuer-list cursors have been processed."""
    from .irbank_budget import scheduled_daily_cap

    status = inspect(root)
    day = date.fromisoformat(status["date"])
    start = date.fromisoformat(status["first_date"])
    through = date.fromisoformat(status["last_date"])
    cap = status["remaining_daily_data"] if day <= through else 0
    for delta in range(1, (through - day).days + 1):
        cap += scheduled_daily_cap(policy, day + timedelta(days=delta), start, through)
    cap = min(cap, status["remaining_authorized_data"])
    pending = inventory["pending_documents_by_phase"]
    return {
        "checked_at": status["checked_at"],
        "last_date": through.isoformat(),
        "list_pages": inventory["pages"],
        "unavailable_codes": inventory["unavailable"],
        "quarantined_codes": inventory["quarantined"],
        "pending_pdfs_by_phase": pending,
        "pending_unique_pdfs": sum(pending.values()),
        "max_remaining_data_requests": cap,
        "headroom_after_one_attempt_per_pending_pdf": cap - sum(pending.values()),
        "other_requirements": "Share gaps, legacy supplements, retries and shared provider usage.",
        "full_coverage_verified": False,
    }


def run(project):
    project = Path(project).resolve()
    root = project / "data/irbank_jsf"
    if not activate_pending_policy(root):
        return {"state": "already_running", "reason": "policy_update_waiting_for_idle"}
    first = inspect(root)
    if first["state"] != "due":
        return {**first, "comparison": safe_check(project)}
    with single_writer(root / "daily-dispatch"):
        first = inspect(root)
        if first["state"] != "due":
            return {**first, "comparison": safe_check(project)}
        day = first["date"]
        folder = root / "daily" / day
        folder.mkdir(parents=True, exist_ok=True)
        report = {
            "state": "running",
            "started_at": jsf.now().isoformat(),
            "before": first,
            "batches": [],
        }
        stamp = jsf.now().strftime("%H%M%S-%f")
        from .irbank_priority import enabled

        phases = (
            ["first5_required", "history_required", "first5", "history"]
            if enabled(root)
            else ["first5", "history"]
        )
        policy = json.loads((root / "acquisition-policy.json").read_bytes())
        supplement = policy.get("supplementary_acquisition", {})
        if supplement.get("enabled"):
            from . import irbank_supplement

            if not enabled(root) or not supplement.get("authorized_at"):
                raise jsf.Halt("supplement_requires_fixed_priority_authorization")
            phases = [
                "first5_required",
                "history_required",
                *irbank_supplement.PHASES,
                "first5",
                "history",
            ]
        if policy.get("prioritize_full_jsf_history") is True:
            phases.remove("history")
            phases.insert(0, "history")
        disclosures = policy.get("disclosures_acquisition", {})
        if disclosures.get("enabled"):
            from . import irbank_disclosures, irbank_layers

            if (
                policy.get("prioritize_full_jsf_history") is not True
                or not supplement.get("enabled")
                or not disclosures.get("authorized_at")
            ):
                raise jsf.Halt("disclosure_priority_authorization_required")
            phases = [
                "history",
                "first5_required",
                "history_required",
                "first5",
                *irbank_disclosures.PHASES[:-1],
                "supply_inventory",
                "masters",
                "financials",
                "layer_share_gaps",
                irbank_disclosures.PHASES[-1],
                "weekly",
                "shareholders",
            ]
        fixed_start = 0
        fixed_end = fixed_start
        while fixed_end < len(phases) and phases[fixed_end] in FIXED_JSF_PHASES:
            fixed_end += 1
        fixed_phases = phases[fixed_start:fixed_end]
        checkpoint = root / "fixed-jsf-completion.json"
        policy_sha = first["policy_sha256"]
        phase_index = 0
        phase = phases[phase_index]
        # Each data attempt can need its own usage read, plus a final usage read.
        batch_limit = max(6, ceil((2 * first["daily_data_limit"] + 1) / jsf.HTTP_BATCH_LIMIT))
        for _ in range(len(phases) + batch_limit):
            current = inspect(root)
            if current["state"] != "due":
                report["state"] = current["state"]
                break
            if current["date"] != day:
                report.update(state="day_changed", reason="resume_on_next_scheduled_run")
                break
            if phase_index == fixed_start and fixed_phases:
                with single_writer(root / "dispatch"):
                    saved = verified_history_batches(root, checkpoint, fixed_phases, policy_sha)
                if saved:
                    report["batches"].extend(saved)
                    phase_index = fixed_end
                    if phase_index == len(phases):
                        report["state"] = "archive_complete"
                        break
                    phase = phases[phase_index]
                    continue
            with (folder / (stamp + ".stdout.log")).open("a", encoding="utf-8") as log:
                with redirect_stdout(log):
                    if phase in ("supply_inventory", "layer_share_gaps"):
                        batch = irbank_layers.run(project, root, jsf.HTTP_BATCH_LIMIT, phase)
                    elif disclosures.get("enabled") and phase in irbank_disclosures.PHASES:
                        batch = irbank_disclosures.run(project, root, jsf.HTTP_BATCH_LIMIT, phase)
                    elif supplement.get("enabled") and phase in irbank_supplement.PHASES:
                        batch = irbank_supplement.run(project, root, jsf.HTTP_BATCH_LIMIT, phase)
                    else:
                        batch = jsf.run(project, root, jsf.HTTP_BATCH_LIMIT, phase)
            report["batches"].append({"phase": phase, **batch})
            if phase == "disclosure_list" and batch.get("pending_documents_by_phase") is not None:
                outlook = disclosure_outlook(root, policy, batch)
                report["disclosure_outlook"] = outlook
                jsf.save(root / "disclosures/quota-outlook.json", outlook)
            reason = batch.get("reason")
            if batch["state"] == "complete":
                if phase_index == fixed_end - 1 and fixed_phases:
                    fixed_batches = [
                        row
                        for row in report["batches"]
                        if row["phase"] in fixed_phases and row["state"] == "complete"
                    ]
                    if all(row.get("remaining") == 0 for row in fixed_batches):
                        with single_writer(root / "dispatch"):
                            jsf.save(
                                checkpoint,
                                {
                                    "key": fixed_history_key(root, fixed_phases, policy_sha),
                                    "batches": fixed_batches,
                                },
                            )
                if phase_index + 1 < len(phases):
                    phase_index += 1
                    phase = phases[phase_index]
                    continue
                report["state"] = "archive_complete"
                break
            if reason == "run_request_limit" and batch["requests_this_run"] > 0:
                continue
            if reason in ("remote_daily_headroom", "authorized_daily_data_limit"):
                report["state"] = "daily_quota_reached"
            elif reason == "trial_total_request_limit":
                report["state"] = "trial_budget_exhausted"
            elif reason == "outside_free_trial_window":
                report["state"] = "expired"
            elif reason == "day_changed_resume":
                report["state"] = "day_changed"
            else:
                report["state"] = "needs_attention"
            report["reason"] = reason
            break
        else:
            report.update(state="needs_attention", reason="daily_batch_limit")
        report["comparison"] = safe_check(project)
        report["after"] = inspect(root)
        report["finished_at"] = jsf.now().isoformat()
        report["data_attempts_this_execution"] = (
            report["after"]["total_data_attempts"] - first["total_data_attempts"]
        )
        report["http_attempts_this_execution"] = sum(
            b["requests_this_run"] for b in report["batches"]
        )
        usage = root / "last-usage.json"
        if usage.exists():
            report["last_remote_usage"] = json.loads(usage.read_bytes())
        jsf.save(folder / (stamp + ".json"), report)
        jsf.save(folder / "latest.json", report)
        return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=Path(__file__).resolve().parents[3])
    parser.add_argument("--inspect", action="store_true", help="Read local readiness; no API calls")
    args = parser.parse_args(argv)
    try:
        result = inspect(args.project / "data/irbank_jsf") if args.inspect else run(args.project)
    except ValueError as exc:
        result = (
            {"state": "already_running"}
            if str(exc) == "broker_state_already_open"
            else {"state": "needs_attention", "reason": type(exc).__name__}
        )
    except (jsf.Halt, KeyError, TypeError, OSError, sqlite3.Error) as exc:
        reason = str(exc) if isinstance(exc, jsf.Halt) else type(exc).__name__
        result = {"state": "needs_attention", "reason": reason}
    print(json.dumps(result, ensure_ascii=False))
    return 2 if result["state"] == "needs_attention" else 0


if __name__ == "__main__":
    raise SystemExit(main())
