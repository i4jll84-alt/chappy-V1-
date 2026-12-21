"""Exercise actual Tk widgets with stale ABCD reports and the isolated E receipt."""

import json
import tkinter as tk
from concurrent.futures import Future
from datetime import datetime
from tkinter import ttk

import pytest

from trading_system import desktop_launcher, paper_market, plan_dashboard, plan_forward
from trading_system.plan_holdings import holdings_snapshot
from trading_system.research.plan_e_v2 import store
from trading_system.tk_startup import create_window

DAY = "2026-12-10"
NOW = datetime.fromisoformat(DAY + "T08:30:00+09:00")


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def project(tmp_path, monkeypatch):
    save(tmp_path / "config/plan-e-v2.json", {})  # UI activation only; no engine invocation.
    root = tmp_path / "data/plan-forward"
    old = {
        key: dict(
            display_name="プラン" + key,
            status="ready",
            nav=999,
            positions={},
            capital=999,
            cash=999,
        )
        for key in "ABCD"
    }
    save(root / "summary.json", dict(checked_at="2026-12-09T08:15:00+09:00", plans=old))
    save(
        tmp_path / "config/forward-plans.json",
        dict(plans=[dict(id=key, display_name="プラン" + key, stage="active") for key in "ABCD"]),
    )
    save(
        root / "morning-check" / (DAY + ".json"),
        dict(target=DAY, label="旧全口座成功", state="ready", plans=old),
    )
    save(
        root / "recovery/latest.json",
        dict(
            status="ok",
            target="2026-12-09",
            steps={
                "native_evening": dict(status="ok", reason="A0_5"),
                "native_positions": dict(status="ok"),
                "a_preopen": dict(status="ok"),
                "legacy_close": dict(status="ok"),
                "daily": dict(status="ready", date="2026-12-09"),
                "plans": dict(status="ok", reason="プランA/B/C/D更新済み"),
            },
        ),
    )
    book, _ = store.roots(tmp_path)
    save(
        book / "state.json",
        dict(
            config_hash=store.CONFIG_HASH,
            nav=5_001_234,
            cash=5_001_234,
            positions=[],
            last_mark="2026-12-09",
            peak=5_001_234,
            risk_state="NORMAL",
            halt_active=False,
        ),
    )
    save(
        book / "batch-status.json",
        dict(
            status="waiting_close",
            next_entry=DAY,
            checked_at=DAY + "T08:20:00+09:00",
            last_decision="2026-12-09",
        ),
    )
    monkeypatch.setattr(
        plan_dashboard,
        "datetime",
        type("Clock", (datetime,), {"now": classmethod(lambda cls, tz: NOW)}),
    )
    monkeypatch.setattr(plan_dashboard.PlanDashboard, "on_startup", lambda self: self.refresh())
    return tmp_path


def texts(window):
    widgets = [window]
    parts = []
    for widget in widgets:
        widgets.extend(widget.winfo_children())
        for key in ("text", "textvariable"):
            try:
                value = widget.cget(key)
                if key == "textvariable" and value:
                    value = window.getvar(str(value))
                parts.append(str(value))
            except tk.TclError:
                pass
    return "\n".join(parts)


def receipt(project, day=DAY, ready=True, prospective=True, audit=()):
    book, _ = store.roots(project)
    save(
        book / "sessions" / day / "decision.json",
        dict(
            config_hash=store.CONFIG_HASH,
            target=day,
            signal="2026-12-09",
            recorded_at=day + "T08:16:42+09:00",
            cutoff=day + "T08:15:00+09:00",
            prospective=prospective,
            d_ready=ready is True,
            v_ready=True,
            d_orders=[dict(code="12340")] if ready is True else [],
            v_orders=[dict(code="56780")],
            d_candidate_audit=list(audit),
            errors=[],
            gate=dict(jsf_ready_at_0815=ready),
        ),
    )


def test_actual_dashboard_shows_only_e_and_ignores_old_morning_and_native_rows(project):
    window = create_window(tk)
    window.withdraw()
    try:
        notebook = ttk.Notebook(window)
        view = plan_dashboard.PlanDashboard(notebook, project, lambda _: False)
        window.update_idletasks()
        assert notebook.tab(0, "text") == "プランEの稼働状況"
        assert view.accounts.get_children() == ("E",)
        assert view.accounts.set("E", "nav") == "5,001,234円"
        assert "08:20 JST" in view.checked.get()
        assert "当日08:15判定は未観測" in view.morning_label.get()
        assert "日証金　未観測" in view.detail.get()
        assert "旧全口座成功" not in texts(window)
        assert view.recovery.get_children() == ("daily", "plans")
        assert view.recovery.set("plans", "stage") == "プランE更新"
        assert "A0_5" not in texts(window)
        assert "プランA/B/C/D" not in texts(window)
        assert "A：口座記録待ち" not in view.holdings_status.get()
        receipt(project, audit=[dict(code="99990", reasons=["already_held"])])
        view.refresh()
        assert "D候補 9999　保有済み・買い増し禁止" in view.detail_text.get("1.0", "end-1c")
        assert "2026-12-10 08:16 JST" in view.morning_label.get()
        assert "日証金 確認済み" in view.plan_proof.get()
        assert "D候補 1" in view.plan_proof.get() and "V候補 1" in view.plan_proof.get()
        assert "朝の判定根拠" in view.detail_text.get("1.0", "end-1c")
        receipt(project, ready=False)
        view.refresh()
        assert "不足・D新規見送り" in view.plan_proof.get()
        assert "D候補 未観測" in view.plan_proof.get()
        assert "候補 0銘柄" not in view.plan_proof.get()
        path = project / "data/plan-forward/evening-preview/latest.json"
        preview = dict(
            signal="2026-12-09",
            target=DAY,
            checked_at="2026-12-09T22:01:00+09:00",
            state="waiting",
        )
        save(path, preview)
        view.refresh()
        assert "データ待ち" in view.preview_summary.get()
        preview.update(state="ready", candidates=[])
        save(path, preview)
        view.refresh()
        assert "0銘柄" in view.preview_summary.get()
        preview["candidates"] = [dict(code="132A0", name="試験銘柄")]
        save(path, preview)
        view.refresh()
        view.toggle_panel("night")
        assert "1銘柄" in view.toggles["night"].cget("text")
        assert view.preview_table.item(view.preview_table.get_children()[0], "values") == (
            "132A",
            "試験銘柄",
        )
    finally:
        window.destroy()


def test_close_wait_does_not_ring_or_warn_but_expires_without_new_files(project, monkeypatch):
    from trading_system.research.plan_e_v2 import active

    current = NOW
    monkeypatch.setattr(
        active,
        "datetime",
        type("Clock", (datetime,), {"now": classmethod(lambda cls, tz: current)}),
    )
    receipt(project)
    book, out = store.roots(project)
    batch = json.loads((book / "batch-status.json").read_bytes())
    batch.update(jsf_ready_at_0815=True, gate_errors=0)
    save(book / "batch-status.json", batch)
    wait = dict(trade_date=DAY, code="VALUATION_PENDING", message="引け評価待ち。")
    report = dict(
        close_wait=wait,
        latest=dict(trade_date=DAY, valuation_status="AWAITING_CLOSE"),
        messages=[],
    )
    save(out / "monitor_status.json", report)
    bells = []
    monkeypatch.setattr(tk.Misc, "bell", lambda self: bells.append(1))
    window = create_window(tk)
    window.withdraw()
    try:
        view = plan_dashboard.PlanDashboard(ttk.Notebook(window), project, lambda _: False)
        window.update_idletasks()
        assert not view.warnings and not bells
        assert view.accounts.set("E", "state") == "引け評価待ち"
        assert "引け評価待ち" in view.account_detail("E", "plan")
        assert "要確認" not in view.banner.cget("text")
        current = NOW.replace(hour=21, minute=59)
        view.refresh()
        assert not view.warnings
        current = NOW.replace(hour=22, minute=0)
        view.refresh()
        assert "E" in view.warnings and len(bells) == 1
        assert "要確認 1口座" in view.banner.cget("text")
        view.refresh()
        assert len(bells) == 1
        current = NOW
        save(out / "monitor_status.json", dict(report, messages=["費用警告"]))
        view.refresh()
        assert "費用警告" in view.warnings["E"]
        assert "引け評価待ち" not in view.warnings["E"]
        save(book / "batch-status.json", dict(batch, next_entry="2026-12-09"))
        view.refresh()
        assert "引け評価待ち" in view.warnings["E"]
    finally:
        window.destroy()


def test_e_view_survives_missing_saved_summary_and_registry_without_ab_fallback(project):
    root = project / "data/plan-forward"
    (root / "summary.json").unlink()
    (project / "config/forward-plans.json").unlink()
    books = paper_market.Books(project)
    rows, states, issue = books.load(NOW)
    assert rows == [] and set(states) == {"E"}
    assert states["E"] == (0, "2026-12-09")
    assert set(books.labels) == {"E"}
    assert "A：" not in issue and "B：" not in issue
    (store.roots(project)[0] / "state.json").unlink()
    rows, states, _ = books.load(NOW)
    assert states == {"E": (None, None)}
    snapshot = holdings_snapshot(project, {}, NOW)
    assert "プランE" in snapshot["status"]
    assert "A：" not in snapshot["status"] and "B：" not in snapshot["status"]
    report = {"plans": dict.fromkeys("ABCD", {}), "checked_at": "old"}
    plan_forward.include_plan_e(root, report)
    assert set(report["plans"]) == {"E"}
    assert report["checked_at"] is None


def test_yesterday_or_wrong_target_receipt_cannot_be_presented_as_today(project):
    receipt(project, "2026-12-09")
    report, issue = plan_dashboard.morning_check(project / "data/plan-forward", DAY)
    assert report == {} and "未観測" in issue
    receipt(project)
    path = store.roots(project)[0] / "sessions" / DAY / "decision.json"
    row = json.loads(path.read_bytes())
    row["target"] = "2026-12-09"
    save(path, row)
    assert "対象日" in plan_dashboard.morning_check(project / "data/plan-forward", DAY)[1]


def test_actual_launcher_and_daily_completion_remove_old_plan_wording(project, monkeypatch):
    monkeypatch.setattr(desktop_launcher.Launcher, "refresh", lambda self: None)
    window = create_window(tk)
    window.withdraw()
    view = None
    try:
        view = desktop_launcher.Launcher(window, project)
        window.update_idletasks()
        rendered = texts(window)
        assert "プランEの板" in rendered
        assert "プランB" not in rendered and "ABCD" not in rendered
        task = Future()
        task.set_result(
            dict(
                state="complete",
                date=DAY,
                daily_rows=4000,
                a0_5=dict(accounts={"3000000": dict(state="ok")}),
            )
        )
        view.daily_task = task
        view.refresh_daily_save()
        assert "保存完了" in view.daily_status.get()
        assert "A0_5" not in view.daily_status.get()
        assert "プランB" not in desktop_launcher.NAMES["panel"]
    finally:
        if view is not None:
            view.vendor_executor.shutdown(wait=False)
            view.daily_executor.shutdown(wait=False)
        window.destroy()


def test_last_booked_e_fills_keep_their_real_past_date(project, monkeypatch):
    from trading_system.research.plan_e_v2 import active

    called = []

    def fills(p, day, now):
        called.append((p, day, now))
        return [("1234", "買い約定", 100, 1000)]

    monkeypatch.setattr(active, "fills", fills)
    assert paper_market.session_fills(project, "E", "2026-12-09", NOW) == [
        ("1234", "買い約定", 100, 1000)
    ]
    assert called == [(project, "2026-12-09", NOW)]


def test_seed_day_uses_only_recorded_first_gate_and_does_not_invent_later_sessions(project):
    from pathlib import Path

    configuration = Path(__file__).resolve().parents[1] / "config/plan-e-v2.json"
    save(project / "config/plan-e-v2.json", json.loads(configuration.read_bytes()))
    book, _ = store.roots(project)
    state = json.loads((book / "state.json").read_bytes())
    state["last_mark"] = DAY
    save(book / "state.json", state)
    save(
        book / "batch-status.json",
        dict(
            status="waiting_first_gate",
            last_mark=DAY,
            next_entry="2026-12-11",
            checked_at=DAY + "T08:20:00+09:00",
        ),
    )
    root = project / "data/plan-forward"
    report, issue = plan_dashboard.morning_check(root, DAY)
    text = plan_dashboard.morning_evidence(report, DAY, issue)
    assert "初回判定待ち・2026-12-11 08:15" in text
    assert "初期残高日 2026-12-10" in text
    assert "確認済み" not in text and "候補 0" not in text
    window = create_window(tk)
    window.withdraw()
    try:
        view = plan_dashboard.PlanDashboard(ttk.Notebook(window), project, lambda _: False)
        window.update_idletasks()
        assert "初回判定待ち・2026-12-11 08:15" in view.morning_label.get()
        assert "未観測" not in view.morning_label.get()
        assert view.accounts.get_children() == ("E",)
    finally:
        window.destroy()
    report, issue = plan_dashboard.morning_check(root, "2026-12-11")
    assert report == {} and "未観測" in issue
    # No calendar estimate if the batch could not record its next session.
    save(
        book / "batch-status.json",
        dict(
            status="waiting_first_gate",
            last_mark=DAY,
            next_entry=None,
            checked_at=DAY + "T08:20:00+09:00",
        ),
    )
    report, issue = plan_dashboard.morning_check(root, DAY)
    assert report == {} and "未観測" in issue
