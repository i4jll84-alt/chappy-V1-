"""Interactive checks with isolated, artificial paper snapshots. No collector is started."""

import tkinter as tk
from unittest.mock import Mock

import pytest

from trading_system import desktop_launcher, plan_dashboard
from trading_system.plan_e_accounts import SPECS
from trading_system.tk_startup import create_window


@pytest.fixture
def screen(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    plans = {}
    for n, (key, adapter, filename, label) in enumerate(SPECS):
        (tmp_path / "config" / filename).write_text("{}")
        plans[key] = dict(
            display_name=label,
            adapter=adapter,
            status="needs_review" if n == 3 else "waiting_0815",
            issue="記録未確認" if n == 3 else "",
            nav=[5010000, 4990000, 5000000, None][n],
            cash=4000000,
            capital=5000000,
            total_wealth=5000000,
            positions=[1, 1, 0, None][n],
            last_mark="2026-12-17",
        )
    rows = [
        dict(
            plan=key,
            code="00010",
            name="テスト",
            shares="100",
            entry_price="1000",
            current_price="1020",
            net="2000",
            return_pct="2",
            price_date="2026-12-17",
            entry_date="2026-12-14",
            note="テスト備考",
        )
        for key in list(plans)[:2]
    ]
    data = dict(
        rows=rows,
        issue="",
        status="　　".join(
            p["display_name"]
            + "："
            + (
                "保有記録を確認できません"
                if p["positions"] is None
                else f"保有{p['positions']}銘柄"
            )
            for p in plans.values()
        ),
    )
    monkeypatch.setattr(
        plan_dashboard,
        "include_plan_e",
        lambda root, report: report.update(plans={k: v.copy() for k, v in plans.items()}),
    )
    monkeypatch.setattr(plan_dashboard, "morning_check", lambda *_: ({}, "未観測"))
    monkeypatch.setattr(plan_dashboard.PlanDashboard, "on_startup", lambda self: self.refresh())
    monkeypatch.setattr(desktop_launcher.Launcher, "refresh", lambda self: None)
    monkeypatch.setattr(plan_dashboard.HoldingsReader, "read", lambda *_: data)
    worker = Mock(side_effect=AssertionError("unexpected worker"))
    monkeypatch.setattr(plan_dashboard, "spawn_catchup", worker)
    window = create_window(tk)
    window.withdraw()
    window.attributes("-alpha", 0)
    launcher = desktop_launcher.Launcher(window, tmp_path)
    try:
        window.deiconify()
        window.update()
        yield window, launcher.plan_dashboard, plans
        worker.assert_not_called()
    finally:
        window.destroy()
        launcher.daily_executor.shutdown()
        launcher.vendor_executor.shutdown()


def test_morning_coverage_counts_only_e_accounts_and_keeps_missing_receipts(screen):
    _, view, plans = screen
    plans["F"] = dict(adapter="plan_f", status="waiting_close", display_name="F")
    view.refresh()
    view.morning = dict(plans={key: {"state": "recorded"} for key in plans})
    view.update_panels()
    assert "プランE 08:15の判定　記録 4 / 4 口座" in view.toggles["morning"].cget("text")
    del view.morning["plans"]["E_v3"]
    view.update_panels()
    assert "記録 3 / 4 口座" in view.toggles["morning"].cget("text")
    assert "F" in view.accounts.get_children()


def test_rows_open_with_one_click_and_keep_live_values(screen):
    w, v, plans = screen
    assert not v.detail_open
    for width in (960, 820, 1100, 960):
        w.geometry(f"{width}x700")
        w.update()
        for key in plans:
            for col in v.accounts["columns"]:
                cell = v.cells.cells[key, col]
                x, y, dx, dy = v.accounts.bbox(key, col)
                assert (cell.winfo_x(), cell.winfo_y(), cell.winfo_width()) == (x, y, dx)
                assert y + dy <= v.accounts.winfo_height()
                assert x + dx <= v.accounts.winfo_width()
    assert "+10,000円" in v.cells.cells["E", "net"].cget("text")
    assert "未確認" in v.cells.cells["E_cash_first", "net"].cget("text")
    v.cells.cells["E_v3", "net"].event_generate("<Button-1>")
    w.update()
    assert v.detail_open and v.detail_box.winfo_ismapped()
    assert v.accounts.selection() == ("E_v3",)
    assert "信用買いあり" in v.detail.get()
    plans["E_v3"]["nav"] = 5050000
    v.refresh()
    w.update()
    assert v.detail_open and v.accounts.selection() == ("E_v3",)
    assert "+50,000円" in v.cells.cells["E_v3", "net"].cget("text")
    v.cells.cells["E_v3", "plan"].event_generate("<Button-1>")
    w.update()
    assert not v.detail_open
    v.banner.invoke()
    assert v.accounts.selection() == ("E_cash_first",)
    assert "記録未確認" in v.detail.get()
    plans["E_cash_first"].update(status="waiting_0815", issue="")
    v.refresh()
    assert not v.warnings
    assert str(v.banner["state"]) == "disabled"


def test_filters_do_not_mix_the_same_symbol_or_conflate_unknown_with_zero(screen):
    w, v, plans = screen
    v.choose_account("E_v3")
    v.open_holdings.invoke()
    w.update()
    assert v.notebook.select() == str(v.holdings_tab)
    assert v.holding_filter == "E_v3" and len(v.holdings.get_children()) == 1
    assert "信用買いあり" in v.holding_info.get() and "テスト備考" in v.holding_info.get()
    v.filter_buttons[None].invoke()
    w.update()
    assert len(v.holdings.get_children()) == 2
    assert "plan" in v.holdings["displaycolumns"]
    for width in (820, 960):
        w.geometry(f"{width}x700")
        w.update()
        last = v.holdings.bbox(v.holdings.get_children()[-1], "price_date")
        assert last and last[0] + last[2] <= v.holdings.winfo_width()
    v.filter_buttons["E_v3_cap980"].invoke()
    assert "保有0銘柄" in v.holdings_status.get()
    v.filter_buttons["E_cash_first"].invoke()
    assert "保有0銘柄" not in v.holdings_status.get()
    assert "確認できません" in v.holdings_status.get()
    assert not v.holdings.get_children()
    v.back_to_accounts()
    w.update()
    assert v.notebook.select() == str(v.status_tab)
    assert v.detail_open and v.accounts.selection() == ("E_cash_first",)
    v.toggles["morning"].invoke()
    assert v.open_panel == "morning"
    v.toggles["night"].invoke()
    assert v.open_panel == "night"
    v.toggles["night"].invoke()
    assert v.open_panel is None
