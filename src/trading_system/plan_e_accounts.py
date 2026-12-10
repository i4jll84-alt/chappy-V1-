"""Shared entry points for independently journaled Plan E paper accounts."""


def adapters(project):
    from trading_system.research.plan_e_v2 import active

    result = {"E": active} if active.present(project) else {}
    if (project / "config/plan-e-v3.json").is_file():
        from trading_system.research.plan_e_v3 import active as margin

        if margin.present(project):
            result["E_v3"] = margin
    return result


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

    margin = adapters(project).get("E_v3")
    return active.pending(project, day) or (margin is not None and margin.pending(project, day))


def snapshots(project):
    results = {}
    for key, adapter in adapters(project).items():
        try:
            results[key] = adapter.status(project)
        except Exception as exc:
            results[key] = dict(
                adapter="plan_e_v3" if key == "E_v3" else "plan_e_v2",
                display_name="プランE（信用買いあり）" if key == "E_v3" else "プランE",
                status="needs_review",
                issue="口座表示を確認できません (" + type(exc).__name__ + ")",
            )
    return results
