"""Offline tests for display snapshots, no broker or paper writers."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from trading_system import candidate_inputs as ci
from trading_system import candidate_preview as cp
from trading_system.candidate_panel import current, format_order
from trading_system.research import plan_f_report
from trading_system.research.plan_e_v2 import forward, store

DAY = "2026-12-30"
NEXT = "2027-01-04"


def at(day=DAY, hm="18:45"):
    return datetime.fromisoformat(f"{day}T{hm}:00+09:00")


def item(code="12340", qty=200, kind="D"):
    return dict(code=code, kind=kind, price=1002, qty=qty, note="")


def e_doc(**extras):
    doc = dict(
        recorded_at=at(NEXT, "08:16").isoformat(),
        signal=DAY,
        target=NEXT,
        gate=dict(jsf_ready_at_0815=True),
        errors=[],
        d_ready=True,
        v_ready=True,
        prospective=True,
        config_hash=store.CONFIG_HASH,
        d_orders=[],
        v_orders=[],
    )
    return dict(doc, **extras)


def f_doc(**extras):
    doc = dict(
        recorded_at=at(NEXT, "08:18").isoformat(),
        signal=DAY,
        target=NEXT,
        orders=[],
        status="ready",
        version=plan_f_report.VERSION,
    )
    return dict(doc, **extras)


@pytest.fixture
def base(tmp_path, monkeypatch):
    cp.save(tmp_path / "config/plan-e-v2.json", {})
    cp.save(plan_f_report.root(tmp_path) / "status.json", {})
    monkeypatch.setattr(forward, "calendar", lambda *_: ["2026-12-29", DAY, NEXT, "2027-01-05"])
    return tmp_path


def test_calendar_and_logon_guards(base):
    for day in ("2026-12-31", "2027-01-01", "2027-01-02", "2027-01-03"):
        assert cp.window(base, at(day)) is None
    assert not cp.window(base, at(DAY, "18:44"))
    assert cp.window(base, at()) == (DAY, NEXT, "early")
    assert cp.window(base, at(DAY, "22:00")) == (DAY, NEXT, "night")
    assert not cp.window(base, at(NEXT, "08:14"))
    assert cp.window(base, at(NEXT, "08:16")) == (DAY, NEXT, "morning")


def build(*args):
    return {"E_v2": ci.view([item()], ["一次"]), "F": ci.view([], ["確報待ち"])}, {
        "12340": "架空企業"
    }


def test_preserve_both_and_diff_from_actual(base):
    saved = cp.run(base, clock=at, builder=build)
    assert saved["accounts"]["E_v2"]["early"] == "暫定1件"
    assert saved["accounts"]["F"]["early"] == "暫定0件"
    early = cp.root(base) / NEXT / "early.json"
    prior = early.read_bytes()
    assert (
        cp.run(base, clock=at, builder=Mock(side_effect=AssertionError))["state"]
        == "already_checked"
    )
    cp.run(base, clock=lambda: at(DAY, "22:01"), builder=build)
    book = base / "data/plan-forward/accounts/E_v2/sessions" / NEXT
    assert not (book / "decision.json").exists()
    cp.save(
        book / "decision.json",
        e_doc(d_candidate_audit=[dict(code="12340", reasons=["jsf_restriction"])]),
    )
    cp.save(
        plan_f_report.root(base) / "sessions" / NEXT / "decision.json",
        f_doc(orders=[dict(code="12340", tag="ME_AF", limit_open_price=1010, shares=100)]),
    )
    sources = {p: p.read_bytes() for p in (base / "data/plan-forward/accounts").rglob("*.json")}
    builder = Mock()
    result = cp.run(base, clock=lambda: at(NEXT, "08:25"), builder=builder)
    builder.assert_not_called()
    assert result["stage"] == "morning"
    report = cp.read(cp.root(base) / "latest.json")
    assert report["accounts"]["E_v2"]["formal"] == "判定済 0件"
    assert report["rows"][0]["note"] == "見送り　日証金規制"
    assert report["rows"][1]["note"] == "朝に追加"
    assert report["rows"][1]["name"] == "架空企業"
    assert report["rows"][1]["morning"]["qty"] == 100
    assert len(list((early.parent / "history").glob("*.json"))) == 3
    assert prior == early.read_bytes()
    assert all(k.read_bytes() == v for k, v in sources.items())


def test_new_night_run_never_backdates_early(base):
    t = at(DAY, "23:05")
    x = cp.run(base, clock=lambda: t, builder=build)
    assert x["accounts"]["E_v2"]["early"] == "記録なし"
    assert not (cp.root(base) / NEXT / "early.json").exists()
    row = cp.read(cp.root(base) / "latest.json")
    assert current(row, at("2027-01-01"))
    assert not current(row, at(DAY, "22:45"))
    assert not current(row, at(NEXT, "16:30"))


def test_failure_is_not_zero_and_no_secret(base):
    cp.run(base, clock=at, builder=Mock(side_effect=ValueError("sensitive detail")))
    obj = cp.read(cp.root(base) / "latest.json")
    assert obj["accounts"]["F"]["early"] == "確認待ち"
    assert "sensitive" not in str(obj)
    assert cp.count(ci.pending("入力待ち")) == "確認待ち"


@pytest.mark.parametrize(
    "extras",
    [
        dict(d_ready=False),
        dict(prospective=False),
        dict(target=DAY),
        dict(config_hash="changed"),
        dict(recorded_at=at(NEXT, "09:00").isoformat()),
        dict(errors=[{}]),
        dict(recorded_at=at(NEXT, "08:28").isoformat()),
    ],
)
def test_no_false_exclusion(tmp_path, extras):
    decision = cp.official(
        tmp_path, "E_v2", e_doc(**extras), DAY, NEXT, at(NEXT, "08:25"), store.CONFIG_HASH
    )
    rows = cp.compare("E_v2", ci.view([item()], []), {}, decision, {})
    assert decision[0] != "判定済" and "見送り" not in rows[0]["note"]


def test_f_exact_deadline_and_audit(tmp_path):
    path = tmp_path / "audit/p3_preopen_OLD_ME_ONLY_FROZEN.jsonl"
    path.parent.mkdir()
    path.write_text(
        json.dumps(
            dict(
                sha256="ok",
                candidates_audit=[dict(code="12340", tag="ME_E1", skip_reason="DAILY_LIMIT")],
            )
        )
        + "\n"
    )
    for us, want in [(0, True), (1, False)]:
        doc = f_doc(
            audit_sha256="ok",
            recorded_at=(at(NEXT, "08:30") + timedelta(microseconds=us)).isoformat(),
        )
        d = cp.official(tmp_path, "F", doc, DAY, NEXT, at(NEXT, "08:31"), plan_f_report.VERSION)
        assert (d[0] == "判定済") == want
        if want:
            row = cp.compare("F", {}, ci.view([item(kind="E1")], []), d, {})[0]
            assert "1日1銘柄枠" in row["note"]


def test_estimate_normal_guard_and_lot():
    cfg = dict(
        lot=100,
        d=dict(limit_mult=1.01, headwind_factor=0, position_cap=500000, risk_cap=10000, stop_atr=2),
        fee_rate=0,
        fee_fixed=0,
        d_weight=0.5,
        v_weight=0.5,
        v=dict(slots=5),
    )
    state = dict(positions=[], cash=5000000, nav=5000000, halt_active=False)
    r = SimpleNamespace(Close=1000, ATR14=20, Code="12340")
    assert ci.d_estimate(r, cfg, False, state) == (1010, 200, "")
    assert ci.d_estimate(r, cfg, True, state)[1] == 0
    assert ci.d_estimate(r, cfg, None, state)[1] is None
    assert ci.d_estimate(r, cfg, False, None) == (1010, 200, "余力照合前の単独上限")
    state["cash"] = 100
    assert ci.d_estimate(r, cfg, False, state)[1] == 0


def test_quarter_accepts_only_confirmed_saved_row(tmp_path):
    args = tmp_path, DAY, NEXT, at(DAY, "22:15"), "hash"
    assert not ci.quarter(*args)
    doc = dict(
        config_hash="hash",
        signal=DAY,
        target=NEXT,
        v_ready=True,
        recorded_at=at(DAY, "22:05").isoformat(),
        v_orders=[item(kind="V")],
    )
    with closing(sqlite3.connect(tmp_path / "ledger.sqlite")) as db:
        db.execute("CREATE TABLE quarters(day,body)")
        db.execute("INSERT INTO quarters VALUES(?,?)", (NEXT, json.dumps(doc)))
        db.commit()
    assert ci.quarter(*args) == doc
    assert not ci.quarter(tmp_path, DAY, NEXT, at(), "hash")
    assert not ci.quarter(*args[:-1], "wrong")


def test_changed_quantities_and_individual_guard(base):
    rows = cp.compare("E_v2", {}, ci.view([item()], []), ("判定済", [item(qty=100)], {}), {})
    assert "株数を更新" in rows[0]["note"]
    assert "1,002円 / 100株" == format_order(rows[0]["morning"])
    assert format_order(None) == "—"
    (plan_f_report.root(base) / "STOP").touch()
    assert cp.match(base, "F", None, DAY, NEXT, at(NEXT, "08:25"), {}, {})[0] == "停止中"


def test_tab_filters_and_empty(base):
    import tkinter as tk

    from trading_system import desktop_style as ui
    from trading_system.candidate_panel import CandidatePanel
    from trading_system.tk_startup import create_window

    cp.run(base, clock=at, builder=build)
    doc = cp.read(cp.root(base) / "latest.json")
    win = create_window(tk)
    win.withdraw()
    try:
        notebook = ui.notebook(win)
        ui.configure(notebook)
        panel = CandidatePanel(notebook, base)
        panel.doc = doc
        panel.render(at())
        assert len(panel.grid.get_children()) == 1
        panel.summary.selection_set("F")
        panel.select_plan(None)
        assert not panel.grid.get_children()
        assert panel.message.get() == "F 旧ME　確報待ち"
        panel.choice.set("全口座")
        panel.draw()
        panel.grid.selection_set("0")
        panel.select_row(None)
        assert "架空企業" in panel.detail.get()
    finally:
        win.destroy()


def test_retry_preserves_good_rows_and_original_time(base):
    cp.run(base, clock=lambda: at(DAY, "22:00"), builder=build)
    cp.run(base, clock=lambda: at(DAY, "22:15"), builder=Mock(side_effect=ValueError()))
    result = cp.read(cp.root(base) / "latest.json")
    assert len(result["rows"]) == 1
    assert "22:00" in result["accounts"]["E_v2"]["notes"]
    assert len(list((cp.root(base) / NEXT / "history").glob("night-*.json"))) == 2


def test_early_first_good_snapshot_is_retained(base):
    cp.run(base, clock=at, builder=build)
    again = Mock()
    cp.run(base, clock=lambda: at(DAY, "19:10"), builder=again)
    again.assert_not_called()
    doc = cp.read(cp.root(base) / "latest.json")
    assert doc["early_at"] == at().isoformat()


def test_actual_decision_without_evening_is_not_an_addition(base):
    cp.save(
        plan_f_report.root(base) / "sessions" / NEXT / "decision.json",
        f_doc(orders=[dict(code="12340", tag="ME_E1", limit_open_price=1000, shares=200)]),
    )
    result = cp.report(base, DAY, NEXT, at(NEXT, "08:31"), {}, {}, {"12340": "テスト"})
    assert result["rows"][0]["note"] == "朝の判定にあり"
    assert result["accounts"]["E_v2"]["formal"] == "判定待ち"
    assert result["accounts"]["F"]["formal"] == "判定済 1件"


def test_no_jsf_confirmation_is_not_a_rejection(tmp_path):
    decision = cp.official(
        tmp_path,
        "E_v2",
        e_doc(gate=dict(jsf_ready_at_0815=False)),
        DAY,
        NEXT,
        at(NEXT, "08:25"),
        store.CONFIG_HASH,
    )
    assert decision[0] == "入力・判定保留"


def test_independent_strategy_rows_and_on_record_reasons():
    doc = e_doc(gate={"d_margin_guard": "headwind"}, blocked_codes=["22220"])
    assert "逆風" in cp.e_reason(doc, "D", "12340")
    assert "権利落ち" in cp.e_reason(doc, "V", "22220")
    info = ci.view([item(), item(kind="V")], [])
    comp = cp.compare("E_v2", info, {}, ("判定待ち", [], {}), {})
    assert len(comp) == 2
