"""Shared entry points for independently journaled Plan E paper accounts."""

SPECS = (
    ("E", "plan_e_v2", "plan-e-v2.json", "プランE"),
    ("E_v3", "plan_e_v3", "plan-e-v3.json", "プランE（信用買いあり）"),
    (
        "E_v3_cap980",
        "plan_e_v3_cap980",
        "plan-e-v3-cap980.json",
        "プランE（信用買い７５％再投資cap980)",
    ),
    ("E_cash_first", "plan_e_cash_first", "plan-e-cash-first.json", "プランE（現物優先）"),
)
IDS = frozenset(key for key, _, _, _ in SPECS)
ADAPTERS = frozenset(package for _, package, _, _ in SPECS)
MARGIN_IDS = IDS - {"E"}
MARGIN_ADAPTERS = ADAPTERS - {"plan_e_v2"}
LABELS = {key: label for key, _, _, label in SPECS}
CAP_ADAPTER = "plan_e_v3_cap980"
CAP_FIELDS = (
    "equity_cap",
    "hwm_equity",
    "locked_withdrawal_cash",
    "usable_cash",
    "cumulative_withdrawn",
    "total_wealth",
    "effective_equity",
    "dd_peak_equity",
)


def present_specs(project):
    return [spec for spec in SPECS if (project / "config" / spec[2]).is_file()]


def adapters(project):
    from importlib import import_module

    result = {}
    for key, package, _, _ in present_specs(project):
        active = import_module("trading_system.research." + package + ".active")
        if active.present(project):
            result[key] = active
    return result


def performance_value(plan):
    # Withdrawals transfer wealth; they must not appear as investment losses.
    return plan.get("total_wealth") if plan.get("adapter") == CAP_ADAPTER else plan.get("nav")


def scheduled(project, *, now=None):
    from trading_system.research.plan_e_v2 import active

    # active.scheduled also retains the original E v1 fallback when v2 is absent.
    selected = {"E": active, **adapters(project)}
    results = {}
    for key, adapter in selected.items():
        try:
            results[key] = adapter.scheduled(project, now=now)
        except Exception as exc:
            # A failed account export must not suppress the other paper account.
            results[key] = dict(status="error", error_type=type(exc).__name__, reason=str(exc))
    return results


def pending(project, day):
    from trading_system.research.plan_e_v2 import active

    return active.pending(project, day) or any(
        adapter.pending(project, day) for key, adapter in adapters(project).items() if key != "E"
    )


def snapshots(project):
    from trading_system.research import plan_f_report

    results = {}
    for key, adapter in adapters(project).items():
        try:
            results[key] = adapter.status(project)
        except Exception as exc:
            results[key] = dict(
                adapter=next(package for account, package, _, _ in SPECS if account == key),
                display_name=LABELS[key],
                status="needs_review",
                issue="口座表示を確認できません (" + type(exc).__name__ + ")",
            )
    if plan_f_report.present(project):
        results["F"] = plan_f_report.snapshot(project)
    from trading_system.research import plan_a_r4

    if plan_a_r4.present(project):
        results[plan_a_r4.KEY] = plan_a_r4.status(project)
    return results
