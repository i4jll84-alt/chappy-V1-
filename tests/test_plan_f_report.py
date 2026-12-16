import json
from datetime import datetime

import pytest

from trading_system import plan_e_accounts, plan_holdings
from trading_system.research import plan_f_report as f
from trading_system.research.forward_report_data import _Reader


def test_f_is_separate(tmp_path):
    root = f.root(tmp_path)
    root.mkdir(parents=True)
    day = f.SPEC["start"]
    state = dict(cash=5000000, positions={}, version=f.VERSION, last_mark=day)
    status = dict(state, capital=5000000, adapter="plan_f", status="waiting_inputs")
    (root / "status.json").write_text(json.dumps(status))
    assert plan_e_accounts.snapshots(tmp_path)["F"] == status
    assert "F" not in plan_e_accounts.IDS
    assert plan_holdings.ordered_accounts({"E": {}, "F": status}) == ["E", "F"]
    (root / "STOP").touch()
    assert f.snapshot(tmp_path)["status"] == "stopped"


def test_f_report_chain(tmp_path):
    day = f.SPEC["start"]
    target = "2026-12-17"
    folder = f.root(tmp_path) / "sessions"
    (folder / day).mkdir(parents=True)
    (folder / target).mkdir()
    reader = _Reader(tmp_path, datetime.fromisoformat(target + "T19:00:00+09:00"))
    state = dict(last_mark=day, version=f.VERSION, positions={}, cash=5000000)
    base = dict(state=state)
    (folder / day / "close.json").write_text(json.dumps(dict(base, digest=f.seal(base))))
    decision = dict(
        target=target,
        signal=day,
        status="ready",
        orders=[],
        exits=[],
        version=f.VERSION,
        previous=f.seal(state),
        recorded_at=target + "T08:18:00+09:00",
    )
    path = folder / target / "decision.json"
    path.write_text(json.dumps(decision))
    doc = dict(
        state=dict(state, last_mark=target), trades=[], fees=[], decision_sha256=f.seal(decision)
    )
    (folder / target / "close.json").write_text(json.dumps(dict(doc, digest=f.seal(doc))))
    assert f.account(reader, f.SPEC, target, [target])[0]["last_mark"] == target
    assert f.planned(reader, state, target, {})[0] == []
    path.write_text(json.dumps(dict(decision, recorded_at=target + "T08:31:00+09:00")))
    with pytest.raises(ValueError):
        f.decision_for(_Reader(tmp_path), state, target)
