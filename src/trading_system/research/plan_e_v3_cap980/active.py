"""Read the independent cap980 paper journal for the operational account views."""

from functools import partial

from ..plan_e_v2 import active as shared
from . import ADAPTER, DISPLAY_NAME, VERSION, forward, store

present, scheduled = forward.present, forward.scheduled
fills = partial(shared.fills, store=store, forward=forward)


def pending(project, day):
    return (
        present(project)
        and not (store.roots(project)[0] / "sessions" / day / "decision.json").is_file()
    )


def status(project):
    return shared.status(
        project,
        store=store,
        identity=dict(
            adapter=ADAPTER,
            name="楽天RSS・V現物／D制度信用・四半期出金",
            display_name=DISPLAY_NAME,
            version=VERSION,
            capital_managed=True,
            capital=5_000_000,
            execution_model="rakuten_rss_paper",
        ),
    )
