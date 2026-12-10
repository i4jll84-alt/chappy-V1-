"""Exercise both paper accounts through shared operational entry points."""

import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pytest

from trading_system import (
    paper_market,
    plan_dashboard,
    plan_e_accounts,
    plan_forward,
    plan_holdings,
    plan_schedule,
)
from trading_system import plan_jsf_schedule as jsf
from trading_system.research import c500_rakuten, shared_c_inputs
from trading_system.research.plan_e_v2 import active as cash
from trading_system.research.plan_e_v2 import store as cash_store
from trading_system.research.plan_e_v3 import active as margin
from trading_system.research.plan_e_v3 import inputs as margin_inputs
from trading_system.research.plan_e_v3 import store as margin_store

DAY = "2026-12-11"
NOW = datetime.fromisoformat(DAY + "T08:14:00+09:00")


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


@pytest.fixture
def project(tmp_path):
    source = Path(__file__).resolve().parents[1]
    for version, store in (("v2", cash_store), ("v3", margin_store)):
        cfg = source / "config" / ("plan-e-" + version + ".json")
        target = tmp_path / "config" / cfg.name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(cfg.read_bytes())
        book, _ = store.roots(tmp_path)
        with store.connect(book, store.config(tmp_path)) as db:
            state = store.get_state(db)
        db.close()
        save(book / "state.json", dict(state, config_hash=store.CONFIG_HASH))
        save(book / "batch-status.json", dict(status="waiting_close", checked_at=NOW.isoformat()))
    save(tmp_path / "config/forward-plans.json", dict(plans=[]))
    return tmp_path


def test_views_keep_both_balances_and_missing_one_does_not_borrow_the_other(project):
    root = project / "data/plan-forward"
    cash_state = cash_store.roots(project)[0] / "state.json"
    cash_doc = json.loads(cash_state.read_bytes())
    cash_doc.update(cash=5_001_000, nav=5_001_000)
    save(cash_state, cash_doc)
    report = dict(plans={"A": dict(nav=999)}, checked_at="old")
    plan_forward.include_plan_e(root, report)
    assert set(report["plans"]) == {"E", "E_v3"}
    assert report["plans"]["E"]["nav"] == 5_001_000
    assert report["plans"]["E_v3"]["nav"] == 5_000_000
    rows, states, _ = paper_market.Books(project).load(NOW)
    assert not rows and set(states) == {"E", "E_v3"}
    cash_state.unlink()
    plan_forward.include_plan_e(root, report)
    assert report["plans"]["E"]["status"] == "needs_review"
    assert report["plans"]["E_v3"]["nav"] == 5_000_000
    assert report["checked_at"] is None


def test_scheduled_failure_of_cash_export_does_not_suppress_credit(project, monkeypatch):
    a = Mock(side_effect=OSError("cash export unavailable"))
    b = Mock(return_value=dict(status="settled"))
    monkeypatch.setattr(cash, "scheduled", a)
    monkeypatch.setattr(margin, "scheduled", b)
    monkeypatch.setattr(plan_schedule, "_run_scheduled_close", lambda *a, **k: dict(status="ok"))
    assert plan_schedule.run_scheduled_close(project, now=NOW)["status"] == "ok"
    a.assert_called_once_with(project, now=NOW)
    b.assert_called_once_with(project, now=NOW)


def test_rss_union_retains_cash_credit_and_spot_codes_without_duplicate(project):
    for store, codes in ((cash_store, ["12340", "56780"]), (margin_store, ["56780", "90120"])):
        save(
            store.roots(project)[0] / "sessions" / DAY / "decision.json",
            dict(config_hash=store.CONFIG_HASH, target=DAY, watch_codes=codes),
        )
    assert c500_rakuten.capture_codes(project, DAY) == ["1234", "5678", "9012"]
    (project / "config/plan-e-v2.json").unlink()
    assert c500_rakuten.enabled(project)
    assert c500_rakuten.capture_codes(project, DAY) == ["5678", "9012"]


def test_holdings_values_spot_and_margin_with_their_respective_cost_timing(project):
    def position(strategy, trade_type, code):
        return dict(
            strategy=strategy,
            trade_type=trade_type,
            code=code,
            shares=100,
            entry_price=1000,
            entry_date="2026-12-10",
            entry_fee=60,
            accrued_interest=20,
        )

    plan = dict(
        last_mark=DAY,
        positions=[position("D", "MARGIN_LONG", "12340"), position("V", "SPOT", "56780")],
    )
    rows = plan_holdings.positions(project, "E_v3", plan)
    assert [r["acquisition_cost"] for r in rows] == [Decimal(100020), Decimal(100060)]
    q = paper_market.Quote(Decimal(1100), NOW, "fixture")
    assert paper_market.valuation(rows[0], q)[1] == Decimal(9980)
    assert paper_market.valuation(rows[1], q)[1] == Decimal(9940)
    assert "信用買い" in rows[0]["note"] and "現物" in rows[1]["note"]


def test_credit_fill_dispatch_never_uses_cash_ledger(project, monkeypatch):
    read_cash, read_margin = (
        Mock(return_value=[]),
        Mock(return_value=[("1234", "買い約定", 100, 1000)]),
    )
    monkeypatch.setattr(cash, "fills", read_cash)
    monkeypatch.setattr(margin, "fills", read_margin)
    assert paper_market.session_fills(project, "E_v3", "2026-12-10", NOW)
    read_cash.assert_not_called()
    read_margin.assert_called_once_with(project, "2026-12-10", NOW)


@pytest.mark.parametrize("at, captures", [("08:14:00", 1), ("08:15:00", 0)])
def test_existing_jsf_schedule_captures_credit_evidence_only_before_cutoff(
    project, monkeypatch, at, captures
):
    moment = datetime.fromisoformat(DAY + "T" + at + "+09:00")
    cutoff = datetime.fromisoformat(DAY + "T08:15:00+09:00")
    monkeypatch.setattr(
        jsf.policy, "settings", lambda p: dict(fetch_times=["08:14"], receipt_cutoff="08:15")
    )
    monkeypatch.setattr(jsf.policy, "cutoff_at", lambda *a: cutoff)
    monkeypatch.setattr(
        jsf, "calendar_days", lambda *a: ({"2026-12-09": "1", "2026-12-10": "1", DAY: "1"}, [])
    )
    monkeypatch.setattr(jsf, "active", lambda *a: [])
    monkeypatch.setattr(jsf, "acquire", lambda *a: None)
    monkeypatch.setattr(shared_c_inputs, "capture_public", lambda *a: project / "fixture.json")
    capture = Mock()
    monkeypatch.setattr(margin_inputs, "capture_if_due", capture)
    monkeypatch.setattr(plan_e_accounts, "scheduled", lambda *a, **k: {})
    assert jsf.scheduled(project, clock=lambda: moment) == "ok"
    assert capture.call_count == captures


def test_morning_proof_reports_missing_credit_separately_from_cash(project, monkeypatch):
    monkeypatch.setattr(
        plan_dashboard,
        "datetime",
        type(
            "Clock",
            (datetime,),
            {"now": classmethod(lambda cls, tz: NOW.replace(hour=8, minute=30))},
        ),
    )
    save(
        cash_store.roots(project)[0] / "sessions" / DAY / "decision.json",
        dict(
            config_hash=cash_store.CONFIG_HASH,
            target=DAY,
            signal="2026-12-10",
            recorded_at=DAY + "T08:16:00+09:00",
            cutoff=DAY + "T08:15:00+09:00",
            prospective=True,
            d_ready=True,
            v_ready=True,
            d_orders=[],
            v_orders=[],
            gate=dict(jsf_ready_at_0815=True),
        ),
    )
    report, issue = plan_dashboard.morning_check(project / "data/plan-forward", DAY)
    assert issue is None and set(report["plans"]) == {"E", "E_v3"}
    assert report["plans"]["E"]["jsf_ready_at_0815"] is True
    assert report["plans"]["E_v3"]["state"] == "pending"
    assert "未観測" in report["plans"]["E_v3"]["label"]


def test_actual_dashboard_keeps_both_account_rows(project, monkeypatch):
    import tkinter as tk
    from tkinter import ttk

    from trading_system.tk_startup import create_window

    monkeypatch.setattr(plan_dashboard.PlanDashboard, "on_startup", lambda self: self.refresh())
    window = create_window(tk)
    window.withdraw()
    try:
        view = plan_dashboard.PlanDashboard(ttk.Notebook(window), project, lambda _: False)
        window.update_idletasks()
        assert view.accounts.get_children() == ("E", "E_v3")
        assert "信用買いあり" in view.accounts.set("E_v3", "plan")
        view.accounts.selection_set("E_v3")
        view.show_account()
        assert "信用買いあり" in view.detail.get()
        assert "通常 D40%／V60%" not in view.detail.get()
    finally:
        window.destroy()


def test_seed_report_uses_both_independent_ledger_readers(project, monkeypatch):
    from trading_system.research import forward_report_data as report

    seed = "2026-12-10"
    monkeypatch.setattr(report, "_calendar", lambda *a: ([seed, DAY], DAY))
    monkeypatch.setattr(report, "_topix", lambda *a: {seed: 100})
    monkeypatch.setattr(report, "dated_inputs", lambda *a: ({}, {}, []))
    packet = report.build_report_packet(project, seed, now=NOW)
    assert packet["active_plan_ids"] == ["E", "E_v3"]
    assert all(packet["plans"][key]["history_status"] == "complete" for key in ("E", "E_v3"))
    assert packet["plans"]["E_v3"]["margin_account"]
    assert packet["plans"]["E_v3"]["periods"]["day"]["interest_jpy"] == 0
    assert packet["plans"]["E"]["nav"] == packet["plans"]["E_v3"]["nav"] == 5_000_000
    from trading_system.research import forward_reports

    packet["report_periods"] = ["day"]
    path = project / "packet.json"
    save(path, packet)
    rendered = forward_reports.render(path, project / "pdf", {})
    pages = [
        p.extract_text()
        for p in forward_reports.PdfReader(rendered["reports"]["day"]["path"]).pages
    ]
    assert any("Vは現物、Dは信用買い" in text for text in pages)
    assert any("D未払金利" in text for text in pages)
    assert not any("共通Cの信用口座" in text for text in pages)
    (margin_store.roots(project)[0] / "ledger.sqlite").unlink()
    broken = report.build_report_packet(project, seed, now=NOW)
    assert broken["plans"]["E_v3"]["status"] == "unavailable"
    assert broken["plans"]["E"]["history_status"] == "complete"


def test_bad_credit_snapshot_cannot_hide_healthy_cash_account(project, monkeypatch):
    monkeypatch.setattr(margin, "status", Mock(side_effect=ValueError("bad snapshot")))
    report = dict(plans={})
    plan_forward.include_plan_e(project / "data/plan-forward", report)
    assert report["plans"]["E"]["nav"] == 5_000_000
    assert report["plans"]["E_v3"]["status"] == "needs_review"
    rows, states, _ = paper_market.Books(project).load(NOW)
    assert rows == [] and states["E_v3"] == (None, None)
    assert states["E"] == (0, "2026-12-10")
