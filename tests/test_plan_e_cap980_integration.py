"""Third paper account through the unchanged V1 operational entry points."""

import json
from datetime import datetime
from decimal import Decimal
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock

import pytest

from trading_system import (
    paper_market,
    plan_dashboard,
    plan_e_accounts,
    plan_forward,
    plan_holdings,
)
from trading_system import plan_jsf_schedule as jsf
from trading_system.research import c500_rakuten, forward_report_data, shared_c_inputs
from trading_system.research.plan_e_v3 import inputs as shared_inputs
from trading_system.research.plan_e_v3_cap980 import active as capped
from trading_system.research.plan_e_v3_cap980 import store

SEED, DAY = "2026-12-10", "2026-12-11"
NOW = datetime.fromisoformat(DAY + "T08:20:00+09:00")
NAME = "プランE（信用買い７５％再投資cap980)"
IDS = ["E", "E_v3", "E_v3_cap980"]


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def project(tmp_path):
    source = Path(__file__).resolve().parents[1]
    for _, package, filename, _ in plan_e_accounts.SPECS[:3]:
        target = tmp_path / "config" / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((source / "config" / filename).read_bytes())
        journal = import_module("trading_system.research." + package + ".store")
        db = journal.connect(journal.roots(tmp_path)[0], journal.config(tmp_path))
        try:
            state = journal.get_state(db)
        finally:
            db.close()
        save(
            journal.roots(tmp_path)[0] / "state.json", dict(state, config_hash=journal.CONFIG_HASH)
        )
        save(
            journal.roots(tmp_path)[0] / "batch-status.json",
            dict(status="waiting_close", checked_at=NOW.isoformat()),
        )
    save(tmp_path / "config/forward-plans.json", dict(plans=[]))
    return tmp_path


def test_all_three_snapshots_keep_their_own_identity_and_cap_failure_isolated(project, monkeypatch):
    rows = plan_e_accounts.snapshots(project)
    assert list(rows) == IDS
    assert rows[IDS[-1]]["display_name"] == NAME
    assert rows[IDS[-1]]["locked_withdrawal_cash"] == 0
    assert rows[IDS[-1]]["total_wealth"] == 5_000_000
    monkeypatch.setattr(capped, "status", Mock(side_effect=ValueError("bad cap snapshot")))
    summary = dict(plans={"A": dict(nav=999)})
    plan_forward.include_plan_e(project / "data/plan-forward", summary)
    assert list(summary["plans"]) == IDS
    assert summary["plans"]["E"]["nav"] == 5_000_000
    assert summary["plans"][IDS[-1]]["status"] == "needs_review"
    assert "total_wealth" not in summary["plans"][IDS[-1]]


def test_existing_schedule_runs_three_accounts_even_after_one_export_failure(project, monkeypatch):
    checks = []
    for key, adapter in plan_e_accounts.adapters(project).items():

        def scheduled(p, now=None, key=key):
            checks.append(key)
            if key == "E_v3":
                raise OSError("fixture export failure")
            return dict(status="settled")

        monkeypatch.setattr(adapter, "scheduled", scheduled)
    result = plan_e_accounts.scheduled(project, now=NOW)
    assert checks == IDS
    assert result["E_v3"]["status"] == "error"
    assert result[IDS[-1]]["status"] == "settled"


def test_rss_union_and_cap_only_subscription(project):
    for (_, package, _, _), codes in zip(
        plan_e_accounts.SPECS[:3], (["12340"], ["56780"], ["12340", "90120"]), strict=True
    ):
        journal = import_module("trading_system.research." + package + ".store")
        save(
            journal.roots(project)[0] / "sessions" / DAY / "decision.json",
            dict(target=DAY, config_hash=journal.CONFIG_HASH, watch_codes=codes),
        )
    assert c500_rakuten.capture_codes(project, DAY) == ["1234", "5678", "9012"]
    for filename in ("plan-e-v2.json", "plan-e-v3.json"):
        (project / "config" / filename).unlink()
    assert c500_rakuten.enabled(project)
    assert c500_rakuten.capture_codes(project, DAY) == ["1234", "9012"]
    assert list(plan_e_accounts.adapters(project)) == [IDS[-1]]


@pytest.mark.parametrize("cap_only", [False, True])
def test_both_credit_accounts_reuse_one_pre_cutoff_regulation_capture(
    project, monkeypatch, cap_only
):
    if cap_only:
        for filename in ("plan-e-v2.json", "plan-e-v3.json"):
            (project / "config" / filename).unlink()
    moment = NOW.replace(minute=14)
    monkeypatch.setattr(
        jsf.policy, "settings", lambda p: dict(fetch_times=["08:14"], receipt_cutoff="08:15")
    )
    monkeypatch.setattr(jsf.policy, "cutoff_at", lambda *a: NOW.replace(minute=15))
    monkeypatch.setattr(
        jsf, "calendar_days", lambda *a: ({"2026-12-09": "1", SEED: "1", DAY: "1"}, [])
    )
    monkeypatch.setattr(jsf, "active", lambda *a: [])
    monkeypatch.setattr(jsf, "acquire", lambda *a: None)
    monkeypatch.setattr(shared_c_inputs, "capture_public", lambda *a: project / "fixture.json")
    capture = Mock()
    monkeypatch.setattr(shared_inputs, "capture_if_due", capture)
    monkeypatch.setattr(plan_e_accounts, "scheduled", lambda *a, **k: {})
    assert jsf.scheduled(project, clock=lambda: moment) == "ok"
    capture.assert_called_once_with(project, DAY, capture.call_args.args[2])


def test_cap_holdings_and_fill_route_use_the_third_ledger(project, monkeypatch):
    pos = dict(
        code="12340",
        strategy="D",
        trade_type="MARGIN_LONG",
        entry_price=1000,
        shares=100,
        entry_fee=60,
        entry_date=SEED,
        accrued_interest=20,
    )
    rows = plan_holdings.positions(project, IDS[-1], dict(positions=[pos], last_mark=DAY))
    assert rows[0]["plan"] == IDS[-1]
    assert rows[0]["acquisition_cost"] == Decimal(100020)
    read = Mock(return_value=[("1234", "買い約定", 100, 1000)])
    monkeypatch.setattr(capped, "fills", read)
    assert paper_market.session_fills(project, IDS[-1], SEED, NOW)
    read.assert_called_once_with(project, SEED, NOW)


def test_withdrawal_metrics_do_not_turn_profit_into_a_loss(project):
    plan = dict(
        adapter="plan_e_v3_cap980",
        nav=4_900_000,
        capital=5_000_000,
        total_wealth=5_300_000,
        cumulative_withdrawn=400_000,
        cash=4_900_000,
        locked_withdrawal_cash=300_000,
        usable_cash=4_600_000,
        positions=[],
        last_mark=SEED,
        status="settled",
    )
    line = plan_dashboard.account_line(plan)
    assert "4,900,000" in line[1]
    assert "+300,000" in line[2]
    text = plan_dashboard.capital_management_text(plan)
    assert "出金予約拘束 300,000円" in text
    assert "使用可能現金 4,600,000円" in text
    assert "累計出金 400,000円" in text
    assert "総資産（出金込み） 5,300,000円" in text
    brief = plan_forward.brief_status(dict(plans={IDS[-1]: plan}))["plans"][IDS[-1]]
    assert brief["total_wealth"] == 5_300_000 and brief["usable_cash"] == 4_600_000
    assert plan_dashboard.capital_management_text(dict(status="needs_review")) == ""
    assert (
        plan_e_accounts.performance_value(dict(adapter="plan_e_v3_cap980", nav=4_900_000)) is None
    )


def test_actual_tk_dashboard_displays_three_and_managed_cash_fields(project, monkeypatch):
    import tkinter as tk
    from tkinter import ttk

    from trading_system.tk_startup import create_window

    monkeypatch.setattr(plan_dashboard.PlanDashboard, "on_startup", lambda self: self.refresh())
    window = create_window(tk)
    window.withdraw()
    try:
        view = plan_dashboard.PlanDashboard(ttk.Notebook(window), project, lambda _: False)
        window.update_idletasks()
        assert list(view.accounts.get_children()) == IDS
        assert view.accounts.set(IDS[-1], "plan") == NAME
        view.accounts.selection_set(IDS[-1])
        view.show_account()
        assert "使用可能現金" in view.detail.get() and "累計出金" in view.detail.get()
        assert "通常 D40%／V60%" not in view.detail.get()
    finally:
        window.destroy()


def test_missing_cap_morning_does_not_borrow_v3_receipt(project, monkeypatch):
    monkeypatch.setattr(
        plan_dashboard,
        "datetime",
        type("Clock", (datetime,), {"now": classmethod(lambda cls, tz: NOW)}),
    )
    for _, package, _, _ in plan_e_accounts.SPECS[:2]:
        journal = import_module("trading_system.research." + package + ".store")
        save(
            journal.roots(project)[0] / "sessions" / DAY / "decision.json",
            dict(
                config_hash=journal.CONFIG_HASH,
                target=DAY,
                signal=SEED,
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
    proof, issue = plan_dashboard.morning_check(project / "data/plan-forward", DAY)
    assert issue is None and list(proof["plans"]) == IDS
    assert proof["plans"]["E_v3"]["state"] == "recorded"
    assert proof["plans"][IDS[-1]]["state"] == "pending"
    assert proof["plans"][IDS[-1]]["display_name"] == NAME


@pytest.mark.parametrize("cap_only", [False, True])
def test_seed_packet_and_pdf_show_accounts_independently(project, monkeypatch, cap_only):
    from trading_system.research import forward_reports

    expected = IDS
    if cap_only:
        for filename in ("plan-e-v2.json", "plan-e-v3.json"):
            (project / "config" / filename).unlink()
        expected = [IDS[-1]]
    monkeypatch.setattr(forward_report_data, "_calendar", lambda *a: ([SEED, DAY], DAY))
    monkeypatch.setattr(forward_report_data, "_topix", lambda *a: {SEED: 100})
    monkeypatch.setattr(forward_report_data, "dated_inputs", lambda *a: ({}, {}, []))
    packet = forward_report_data.build_report_packet(project, SEED, now=NOW)
    assert packet["active_plan_ids"] == expected
    assert all(packet["plans"][key]["history_status"] == "complete" for key in expected)
    managed = packet["plans"][IDS[-1]]
    assert managed["total_wealth"] == 5_000_000
    assert managed["usable_cash"] == 5_000_000
    assert managed["cumulative_withdrawn"] == 0
    packet["report_periods"] = ["day"]
    save(project / "packet.json", packet)
    rendered = forward_reports.render(project / "packet.json", project / "pdf", {})
    texts = [
        page.extract_text()
        for page in forward_reports.PdfReader(rendered["reports"]["day"]["path"]).pages
    ]
    assert any(NAME in text for text in texts)
    assert any("出金予約拘束" in text and "使用可能現金" in text for text in texts)
    assert any("総資産＝口座NAV＋累計出金" in text for text in texts)
    db = store.connect(store.roots(project)[0], store.config(project))
    with db:
        db.execute("UPDATE state SET config_hash='invalid'")
    db.close()
    broken = forward_report_data.build_report_packet(project, SEED, now=NOW)
    assert broken["plans"][IDS[-1]]["status"] == "unavailable"
    if not cap_only:
        assert broken["plans"]["E_v3"]["history_status"] == "complete"
