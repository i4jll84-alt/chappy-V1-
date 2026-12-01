"""Regression coverage for existing board accounts migrating with frozen decisions."""

from datetime import datetime
from types import SimpleNamespace

from trading_system import plan_forward as forward
from trading_system.research import c500_mufg, c500_rakuten, plan_b_v21, plan_c500
from trading_system.research.swing_forward import read, signature, write


def test_registered_stop_account_carries_old_close_and_frozen_instructions(tmp_path, monkeypatch):
    key = "C500M_SL10"
    start, prior, target = "2026-11-30", "2026-12-01", "2026-12-02"
    plan = dict(
        id=key,
        name=key,
        stage="active",
        adapter="plan_c500",
        version=plan_c500.VERSION,
        capital=5000000,
        start=start,
        hard_stop_loss_pct=0.1,
        execution_model=c500_rakuten.MODEL,
        rakuten_from=target,
    )
    write(
        tmp_path / "config/forward-plans.json",
        {"plans": [plan], "rakuten_board": {"ordinary_quote_policy": "observed_non_special"}},
    )
    book = tmp_path / "data/plan-forward/accounts" / key
    enrollment = book / "enrollment.json"
    write(enrollment, {"spec": dict(forward.account_spec(plan), execution_model=c500_mufg.MODEL)})
    account = dict(
        initial_capital=5000000, nav=5000000, cash=5000000, positions={}, last_mark=start
    )
    initial = dict(account=account, strategy=plan_c500.VERSION, hard_stop_loss_pct=0.1)
    write(book / "initial.json", initial)
    prev_folder = book / "sessions" / prior
    write(prev_folder / "decision.json", {"target": prior})
    prev = dict(
        account=dict(account, last_mark=prior),
        target=prior,
        execution_model=c500_mufg.MODEL,
        previous_sha256=signature(initial),
        decision_sha256=signature(read(prev_folder / "decision.json")),
    )
    write(prev_folder / "close.json", prev)
    folder = book / "sessions" / target
    decision = dict(
        target=target,
        previous_sha256=signature(prev),
        strategy=plan_c500.VERSION,
        cutoff=prior + "T22:00:00+09:00",
        recorded_at=prior + "T22:00:01+09:00",
        status="ready",
        picks=[],
        orders=[],
        hard_stop_loss_pct=0.1,
    )
    write(folder / "decision.json", decision)
    old = {f: f.read_bytes() for f in book.rglob("*.json")}

    def window(project, signal, when):
        if signal == prior:
            return [prior], target
        raise ValueError("next calendar missing in fixture")

    monkeypatch.setattr(plan_b_v21.runtime, "session_window", window)
    monkeypatch.setattr(plan_b_v21, "dated_inputs", lambda *args: ({}, {}, []))
    issues = [
        dict(code="10000", instruction="買い#1", issue="missing"),
        dict(code="20000", instruction="買い#2", issue="stale"),
    ]

    def held(*args, broker):
        assert broker is c500_rakuten
        raise plan_b_v21.BoardOrderReview(issues)

    monkeypatch.setattr(plan_b_v21, "simulate", held)

    def run(hour):
        return forward.run_due(
            tmp_path, account_ids=[key], now=datetime(2026, 12, 2, hour, tzinfo=forward.JST)
        )["plans"][key]

    assert run(8)["status"] == "waiting_close"
    assert run(16)["unresolved_board_orders"] == 2
    audit = read(folder / "board-review.json")["review"]
    assert audit["orders"] == issues and audit["decision_sha256"] == signature(decision)
    assert not (folder / "close.json").exists()
    assert {f: f.read_bytes() for f in old} == old


def test_missing_rakuten_orders_are_all_recorded_before_bookkeeping(tmp_path, monkeypatch):
    runner = SimpleNamespace(cfg=SimpleNamespace(atr_mult=2))
    monkeypatch.setattr(plan_b_v21.runtime, "native_runner", lambda *_: runner)

    def absent(*args, **kwargs):
        raise ValueError("missing_quote")

    broker = SimpleNamespace(MODEL=c500_rakuten.MODEL, order=absent)
    codes = ["10000", "20000"]
    decision = dict(
        target="2026-12-02",
        native=dict(positions=[], pending_orders=[]),
        orders=[{"区分": "売り(成行・寄付)", "コード5桁": code} for code in codes],
    )
    import pytest

    with pytest.raises(plan_b_v21.BoardOrderReview) as result:
        plan_b_v21.simulate(
            tmp_path,
            tmp_path,
            decision,
            5000000,
            {code: {"AdjFactor": 1} for code in codes},
            {},
            False,
            broker=broker,
        )
    assert [row["code"] for row in result.value.orders] == codes
