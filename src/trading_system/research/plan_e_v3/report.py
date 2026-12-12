"""Read confirmed E_v3 trades from its own accounting journal for the standard reports."""

from functools import partial

from .. import plan_e_sor as sor
from ..plan_e_v2 import report as common
from . import store

account = partial(common.account, store=store, credit=True)
planned = partial(common.planned, store=store, credit=True)
holdings = common.holdings


def selection(reader, asof):
    path = reader.project / "config/plan-e-v3.json"
    if not path.is_file() or asof < reader.read(path)["seed_date"]:
        return None
    cfg = store.config(reader.project)
    return dict(
        id="E_v3",
        adapter="plan_e_v3",
        stage="active",
        start=cfg["seed_date"],
        capital=cfg["capital"],
        version=cfg["version"],
        name=("三菱UFJ・SOR模擬" if sor.active(asof) else "楽天RSS") + "・V現物／D制度信用",
        display_name="プランE（信用買いあり）",
        margin_account=True,
        execution_model=sor.MODEL if sor.active(asof) else "rakuten_rss_paper",
    )
