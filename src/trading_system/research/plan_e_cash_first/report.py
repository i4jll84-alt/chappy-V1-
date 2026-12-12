"""Mixed financing is checked against the sealed instruction per entry lot."""

from functools import partial

from ..plan_e_sor import MODEL
from ..plan_e_v2 import report as common
from . import ADAPTER, CONFIG_FILE, DISPLAY_NAME, PLAN, store

account = partial(common.account, store=store, credit=True)
planned = partial(common.planned, store=store, credit=True)
holdings = common.holdings


def selection(reader, asof):
    path = reader.project / "config" / CONFIG_FILE
    if not path.is_file() or asof < reader.read(path)["seed_date"]:
        return None
    cfg = store.config(reader.project)
    return dict(
        id=PLAN,
        adapter=ADAPTER,
        stage="active",
        start=cfg["seed_date"],
        capital=cfg["capital"],
        version=cfg["version"],
        name="三菱UFJ・SOR模擬・V現物／D現物優先",
        display_name=DISPLAY_NAME,
        margin_account=True,
        execution_model=MODEL,
    )
