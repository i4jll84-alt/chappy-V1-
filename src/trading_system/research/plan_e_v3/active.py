"""Operational routes and current confirmed balance of the additional E_v3 account."""

from ..plan_e_v2 import active as shared
from . import forward, store

present, scheduled = forward.present, forward.scheduled


def pending(project, day):
    return (
        present(project)
        and not (store.roots(project)[0] / "sessions" / day / "decision.json").is_file()
    )


def fills(project, day, now):
    return shared.fills(project, day, now, store=store, forward=forward)


def status(project):
    row = shared.status(
        project,
        store=store,
        identity={
            "adapter": "plan_e_v3",
            "name": "楽天RSS・現物／制度信用ペーパー",
            "version": "v1-plan-e-v3-credit",
            "display_name": "プランE（信用買いあり）",
            "capital": 5_000_000,
            "execution_model": "rakuten_rss_paper",
        },
    )
    return row
