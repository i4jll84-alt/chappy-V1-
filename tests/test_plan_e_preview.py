"""Evening price candidates are published separately from prospective orders."""

import json
from datetime import datetime
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace

import pandas as pd
import pytest

from trading_system import plan_e_preview as preview
from trading_system.research import plan_e_inputs, shared_c_inputs
from trading_system.research.plan_e_v2 import forward


def at(value):
    return datetime.fromisoformat(value + "+09:00")


@pytest.mark.parametrize("codes", [[], ["72030", "132A0"]])
def test_evening_receipt_waiting_ready_and_expiry(tmp_path, monkeypatch, codes):
    friday, monday = "2026-12-18", "2026-12-21"
    now = at(friday + "T22:00")
    cfg = tmp_path / "config/plan-e-v2.json"
    cfg.parent.mkdir()
    copyfile(Path(__file__).resolve().parents[1] / "config" / cfg.name, cfg)
    monkeypatch.setattr(forward, "calendar", lambda *_: [friday, monday])
    receipt = tmp_path / "data/jquants/daily-snapshots" / friday / "last_collection.json"
    result = preview.collect(tmp_path, now=now)
    assert result["state"] == "waiting" and "candidates" not in result
    receipt.parent.mkdir(parents=True)
    receipt.write_text("first-receipt")
    calls = []

    def market(project, day, cutoff):
        assert day == friday and cutoff == now
        calls.append(day)
        return (
            SimpleNamespace(
                daily=lambda _: {
                    "master": [{"Code": code, "CoName": f"銘柄{code}"} for code in codes]
                }
            ),
            [day],
            None,
            None,
        )

    monkeypatch.setattr(shared_c_inputs, "_market", market)
    monkeypatch.setattr(shared_c_inputs, "_features", lambda *_: object())
    monkeypatch.setattr(plan_e_inputs, "_d_raw", lambda *_: pd.DataFrame({"Code": codes}))
    assert preview.collect(tmp_path, now=now)["state"] == "ready"
    assert preview.collect(tmp_path, now=now)["state"] == "ready"
    assert calls == [friday]
    result = preview.current_preview(tmp_path, at("2026-12-19T21:00"))
    assert result["target"] == monday
    assert [row["code"] for row in result["candidates"]] == sorted(codes)
    assert preview.current_preview(tmp_path, at(monday + "T16:30")) is None
    assert not (tmp_path / "data/plan-forward/accounts").exists()
    assert json.loads(preview.preview_path(tmp_path).read_bytes())["signal"] == friday
