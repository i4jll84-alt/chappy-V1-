"""Expose only confirmed cash-first holdings to the shared dashboard."""

from functools import partial

from ..plan_e_sor import MODEL
from ..plan_e_v2 import active as shared
from . import ADAPTER, DISPLAY_NAME, VERSION, forward, store

present, scheduled = forward.present, forward.scheduled
fills = partial(shared.fills, store=store, forward=forward)


def pending(project, day):
    root, _ = store.roots(project)
    return (
        present(project)
        and not (root / "STOP").exists()
        and not (root / "sessions" / day / "decision.json").is_file()
    )


def status(project):
    return shared.status(
        project,
        store=store,
        identity=dict(
            adapter=ADAPTER,
            name="三菱UFJ・SOR模擬・V現物／D現物優先",
            display_name=DISPLAY_NAME,
            version=VERSION,
            capital=5_000_000,
            execution_model=MODEL,
        ),
    )
