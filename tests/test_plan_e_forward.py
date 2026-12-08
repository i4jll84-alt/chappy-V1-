"""Forward contract tests for Plan E's journal, risk latch and scheduled paths."""

import csv
import json
import shutil
from contextlib import closing
from pathlib import Path

import pytest

from trading_system.research import plan_e_forward as fwd
from trading_system.research import plan_e_inputs as inputs
from trading_system.research import plan_e_store as store

SEED = "2026-12-08"
DAY = "2026-12-09"
NEXT = "2026-12-10"


@pytest.fixture
def project(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    source = Path(__file__).resolve().parents[1] / "config/plan-e-v1.json"
    shutil.copyfile(source, config_dir / source.name)
    return tmp_path


def dt(day, hour, minute=0):
    return fwd.stamp(day, hour, minute)


def blank(*args):
    return dict(
        gate={"regime_headwind": False, "jsf_ready_at_0815": True},
        errors=[],
        refs=[],
        d_orders=[],
        v_orders=[],
        v_sell=[],
        v_audit=[],
        v_candidate_audit=[],
        v_capital=2500000,
        d_ready=True,
        v_ready=True,
    )


def read_csv(project, name):
    with (store.roots(project)[1] / (name + ".csv")).open(encoding="utf-8", newline="") as source:
        return list(csv.DictReader(source))


def test_hash_tamper_and_immutable_parameters(project):
    cfg = store.config(project)
    with pytest.raises(TypeError):
        cfg["risk"]["red_pct"] = -19
    p = project / "config/plan-e-v1.json"
    data = json.loads(p.read_bytes())
    data["risk"]["red_pct"] = -19
    p.write_text(json.dumps(data), encoding="utf8")
    with pytest.raises(ValueError, match="frozen_config_changed"):
        store.config(project)


def test_risk_boundaries_latch_persistence_manual_restart(project):
    cfg = store.config(project)
    book, _ = store.roots(project)
    with closing(store.connect(book, cfg)) as db:
        state = store.get_state(db)
        y, _, _ = store.risk(state, 4250000, cfg)
        assert y["risk_state"] == "YELLOW_INSPECT"
        above, _, _ = store.risk(state, 4000000.01, cfg)
        assert not above["halt_active"]
        red, _, _ = store.risk(state, 4000000, cfg)
        assert red["halt_active"]
        state.update(red, nav=4500000)
        with db:
            store.write_state(db, state)
    with closing(store.connect(book, cfg)) as db:
        old = store.get_state(db)
        assert store.risk(old, 5000000, cfg)[0]["halt_active"]
        with pytest.raises(ValueError, match="reason_required"):
            store.resume(db, cfg, dt(DAY, 8), "  ")
        with db:
            db.execute("INSERT INTO reviews VALUES(?,?)", (DAY, "{}"))
        with pytest.raises(ValueError, match="unreconciled_close"):
            store.resume(db, cfg, dt(DAY, 8), "点検完了")
        with db:
            db.execute("DELETE FROM reviews")
        result = store.resume(db, cfg, dt(DAY, 8), "板・データを点検")
        assert result["reason"] == "板・データを点検"
        resumed = store.get_state(db)
        assert resumed["peak"] == 5000000 and resumed["halt_ref_peak"] == 4500000
        assert not resumed["halt_active"]
        state, actual, stop = store.risk(resumed, 4000000, cfg)
        assert actual == -20 and stop == pytest.approx(-100 / 9) and not state["halt_active"]
        assert store.risk(resumed, 3600000, cfg)[0]["halt_active"]
        with pytest.raises(ValueError, match="not_halted"):
            store.resume(db, cfg, dt(DAY, 8), "再試行")
        store.export_logs(db, store.roots(project)[1])
        assert len(read_csv(project, "fwd_resume_audit_log")) == 1


def test_ledger_rejects_one_yen_errors(project):
    cfg = store.config(project)
    with closing(store.connect(store.roots(project)[0], cfg)) as db:
        state = store.get_state(db)
    flows = dict(
        open_cash_before_buy=state["cash"],
        d_buy_used_cash=0,
        v_buy_used_cash=0,
        intraday_close_sell_cash=0,
    )
    new = dict(state, cash=state["cash"] + 1)
    with pytest.raises(ValueError, match="reconciliation_cash"):
        store.reconcile(DAY, state, new, [], flows, cfg)
    with pytest.raises(ValueError, match="reconciliation_equity"):
        store.reconcile(DAY, state, dict(state, nav=state["nav"] + 1), [], flows, cfg)


def test_normal_entrypoint_idempotent_and_all_headers(project, monkeypatch):
    monkeypatch.setattr(fwd, "calendar", lambda *_: [SEED, DAY, NEXT])
    monkeypatch.setattr(inputs, "prepare", blank)
    assert fwd.run(project, now=dt(SEED, 22))["status"] == "waiting_first_gate"
    assert fwd.run(project, now=dt(DAY, 8, 14))["status"] == "waiting_0815"
    assert fwd.run(project, now=dt(DAY, 8, 15))["status"] == "waiting_close"
    assert fwd.run(project, now=dt(DAY, 22))["status"] == "settled"
    fwd.run(project, now=dt(DAY, 22))
    assert len(read_csv(project, "fwd_daily_gate_log")) == 1
    assert read_csv(project, "fwd_daily_gate_log")[0]["config_hash"] == store.CONFIG_HASH
    assert read_csv(project, "fwd_account_audit_log")[0]["cash_recon_diff_yen"] == "0.0"
    for name, cols in store.FILES.items():
        path = store.roots(project)[1] / (name + ".csv")
        assert path.read_text(encoding="utf-8").splitlines()[0].split(",") == cols
    assert not read_csv(project, "fwd_order_execution_log")


@pytest.mark.parametrize(
    "sealed,halt,late,expected_sell",
    [
        (False, False, False, []),
        (False, True, True, []),
        (True, True, False, ["12340"]),
        (True, False, True, ["12340"]),
    ],
)
def test_quarter_never_rebuilt_after_close_and_halted_exits_survive(
    project, monkeypatch, sealed, halt, late, expected_sell
):
    cfg = store.config(project)
    judge, target = "2027-02-26", "2027-03-01"

    def sample(*args):
        doc = blank()
        doc.update(v_sell=["99990"], v_orders=[{"code": "11110"}], d_orders=[{"code": "22220"}])
        doc["gate"]["regime_headwind"] = True
        return doc

    monkeypatch.setattr(inputs, "prepare", sample)
    with closing(store.connect(store.roots(project)[0], cfg)) as db:
        state = store.get_state(db)
        state.update(last_mark=judge, halt_active=halt)
        with db:
            store.write_state(db, state)
            if sealed:
                q = blank()
                q.update(
                    v_sell=["12340"],
                    v_orders=[{"code": "33330"}],
                    recorded_at=dt(judge, 22).isoformat(),
                )
                db.execute("INSERT INTO quarters VALUES(?,?)", (target, store.encoded(q)))
        decision = fwd.observe(
            project, db, judge, target, lambda: dt(target, 10 if late else 8, 15), cfg
        )
    assert decision["v_sell"] == expected_sell
    if not sealed or halt or late:
        assert decision["v_orders"] == []
    if halt or late:
        assert decision["d_orders"] == []
    assert decision["d_capital"] == 1250000


def test_unresolved_day_never_becomes_zero_equity(project, monkeypatch):
    monkeypatch.setattr(fwd, "calendar", lambda *_: [SEED, DAY, NEXT, "2026-12-11"])
    monkeypatch.setattr(inputs, "prepare", blank)
    from trading_system.research import shared_c_inputs

    def missing(*args):
        raise ValueError("quote_not_observed")

    monkeypatch.setattr(shared_c_inputs, "close_frame", missing)
    with closing(store.connect(store.roots(project)[0], store.config(project))) as db:
        s = store.get_state(db)
        s["positions"] = [dict(code="12340", strategy="V", shares=100, mark=1000)]
        s["cash"] -= 100000
        with db:
            store.write_state(db, s)
    for day in (DAY, NEXT):
        fwd.run(project, now=dt(day, 8, 15))
        assert fwd.run(project, now=dt(day, 22))["status"] == "needs_review"
    gates = read_csv(project, "fwd_daily_gate_log")
    assert len(gates) == 2 and gates[1]["jsf_ready_at_0815"] == "True"
    vals = read_csv(project, "fwd_account_audit_log")
    assert len(vals) == 2 and all(v["ending_equity"] == "" for v in vals)


def test_resume_rejects_stale_nav_without_prior_error_row(project, monkeypatch):
    monkeypatch.setattr(fwd, "calendar", lambda *_: [SEED, DAY, NEXT])
    with pytest.raises(ValueError, match="resume_requires_latest_close"):
        fwd.run(project, now=dt(NEXT, 8), resume_reason="点検")


def test_deferred_v_audit_one_originating_row(project):
    cfg = store.config(project)
    book, out = store.roots(project)
    with closing(store.connect(book, cfg)) as db:
        for day, qty in [(DAY, 0), (NEXT, 100)]:
            v = dict(code="123A0", judge_date=SEED, exec_date=day, exec_qty=qty, action="DROP_SELL")
            with db:
                db.execute(
                    "INSERT INTO decisions VALUES(?,?)",
                    (day, store.encoded(dict(config_hash=store.CONFIG_HASH, gate={}, v_audit=[]))),
                )
                db.execute(
                    "INSERT INTO closes VALUES(?,?)",
                    (day, store.encoded(dict(audit={}, orders=[], v_audit=[v]))),
                )
        store.export_logs(db, out)
        (r,) = read_csv(project, "fwd_v3_rebalance_log")
        assert (r["code"], r["exec_date"], r["actual_exec_date"], r["exec_qty"]) == (
            "123A",
            DAY,
            NEXT,
            "100",
        )


def test_manual_resume_cannot_use_prior_mark_for_open_intraday_positions(project, monkeypatch):
    monkeypatch.setattr(fwd, "calendar", lambda *_: [SEED, DAY, NEXT])
    with closing(store.connect(store.roots(project)[0], store.config(project))) as db:
        s = store.get_state(db)
        s.update(
            halt_active=True,
            risk_state="RED_HALT_NEW",
            positions=[dict(strategy="V", code="12340", mark=1000, shares=100)],
        )
        with db:
            store.write_state(db, s)
    with pytest.raises(ValueError, match="intraday_equity_unconfirmed"):
        fwd.run(project, now=dt(DAY, 11), resume_reason="再開")
    assert fwd.run(project, now=dt(DAY, 8, 10), resume_reason="再開")["last_mark"] == SEED
