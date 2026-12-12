"""Confirmed capital-managed account in V1's standard reports."""

from functools import partial

from .. import plan_e_sor as sor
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
        name=("三菱UFJ・SOR模擬" if sor.active(asof) else "楽天RSS")
        + "・V現物／D制度信用・四半期出金",
        display_name=DISPLAY_NAME,
        margin_account=True,
        capital_managed=True,
        execution_model=sor.MODEL if sor.active(asof) else "rakuten_rss_paper",
    )
