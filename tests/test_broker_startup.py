"""Exercise Rakuten Tk startup and RSS recovery with isolated vendor inputs."""

import sqlite3
import time
import tkinter as tk
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from tkinter import ttk
from unittest.mock import Mock

import pytest
from test_research_panel import T, sample
from test_research_workbook import fixture

from trading_system import desktop_launcher as launcher
from trading_system import research_panel
from trading_system.research_status import active_status
from trading_system.tk_startup import create_window


def test_one_click_rakuten_capture_recovers_after_rss_login(tmp_path, monkeypatch):
    root = tmp_path / "data/rss-panel"
    root.parent.mkdir()
    fixture(root)
    stamp = int(T.timestamp() * 1e9)
    monkeypatch.setattr(launcher, "time_ns", lambda: stamp)
    monkeypatch.setattr(launcher, "ensure_broker_app", Mock())
    unlocked = Event()
    children, starts = [], []
    pool = ThreadPoolExecutor(max_workers=1)

    def rss(*args):
        payload = sample()
        if not unlocked.is_set():
            for item in payload["items"]:
                item.update(chart_status="connection_required", bars=[], quote=[None] * 10)
        return payload

    def start(args, **kwargs):
        assert args[args.index("--requested") + 1] == str(stamp)
        assert kwargs["cwd"] == tmp_path
        module = args[args.index("-m") + 1]
        assert module == "trading_system.research_panel"
        starts.append(module)
        child = pool.submit(
            research_panel.run,
            root,
            stamp,
            "none",
            clock=lambda: T,
            sleep=lambda _: time.sleep(0.003),
            opener=lambda _: None,
            reader=rss,
        )
        children.append(child)
        return Mock(poll=lambda: 0 if child.done() else None)

    monkeypatch.setattr(launcher.subprocess, "Popen", start)
    window = create_window(tk)
    window.withdraw()
    view = launcher.Launcher(window, tmp_path)
    widgets = [window]
    for w in widgets:
        widgets.extend(w.winfo_children())

    def until(ready):
        limit = time.monotonic() + 12
        while time.monotonic() < limit:
            view.refresh()
            if ready():
                return
            for future in children:
                if future.done():
                    future.result()
            time.sleep(0.02)
        pytest.fail(view.status["panel"].get())

    try:
        button = next(
            w for w in widgets if isinstance(w, ttk.Button) and w.cget("text") == "プログラム開始"
        )
        button.invoke()
        until(lambda: "未接続" in view.status["panel"].get())
        unlocked.set()
        until(lambda: "当日分足受信中 31/31" in view.status["panel"].get())
        button.invoke()
        until(lambda: not view.vendor_tasks)
        assert starts == ["trading_system.research_panel"]
        assert set(view.status) == {"rakuten", "panel"}
        assert not (tmp_path / "data/mufg-panel").exists()
        with sqlite3.connect(root / "research.sqlite") as db:
            assert db.execute("select count(distinct symbol) from bars").fetchone()[0] == 31
    finally:
        launcher.request_stop(tmp_path, "panel")
        unlocked.set()
        view.vendor_executor.shutdown()
        pool.shutdown()
        view.daily_executor.shutdown()
        window.destroy()
    for child in children:
        child.result()


def test_pending_rakuten_vendor_does_not_restart_after_stop(tmp_path, monkeypatch):
    from test_desktop_launcher import research_view

    view = research_view(tmp_path, "both")
    pending = Future()
    view.vendor_executor.submit.return_value = pending
    spawn = Mock()
    monkeypatch.setattr(launcher.subprocess, "Popen", spawn)
    monkeypatch.setattr(launcher, "time_ns", lambda: int(T.timestamp() * 1e9))
    view.start_research()
    view.start_research()
    assert view.vendor_executor.submit.call_count == 1
    view.stop_all()
    view.refresh_research_starts()
    assert pending.cancelled()
    spawn.assert_not_called()


@pytest.mark.parametrize(
    "state,fields,at,expected",
    [
        (
            "read",
            {"current_day_chart_symbols": 0, "streaming_charts": 31},
            T.replace(hour=8),
            "寄り付き待ち",
        ),
        ("read", {"current_day_chart_symbols": 0}, T, "当日分足 0/31"),
        (
            "read",
            {"current_day_chart_symbols": 31, "index_issue": "excel_call_rejected"},
            T,
            "指数の読取は自動再試行中",
        ),
        (
            "read",
            {"current_day_chart_symbols": 0},
            T.replace(hour=12, minute=0),
            "昼休み",
        ),
        (
            "read",
            {
                "current_day_chart_symbols": 31,
                "latest_chart_at": (T - timedelta(minutes=7)).isoformat(),
            },
            T,
            "更新待ち",
        ),
        ("read", {"current_day_chart_symbols": 31}, T.replace(hour=16), "引け後"),
    ],
)
def test_status_uses_market_phase_and_recorded_evidence(state, fields, at, expected):
    assert expected in active_status(
        "panel",
        dict(state=state, updated_at=at.isoformat(), **fields),
        at,
    )


@pytest.mark.parametrize("source,key", [("rakuten", "rakuten_app")])
@pytest.mark.parametrize("result", [0, 3, 1])
def test_vendor_probe_opens_only_absent_app(tmp_path, monkeypatch, source, key, result):
    path = tmp_path / "test.exe"
    path.touch()
    run = Mock(return_value=Mock(returncode=result))
    opening = Mock()
    monkeypatch.setattr(launcher.subprocess, "run", run)
    monkeypatch.setattr(launcher, "open_vendor", opening)
    if result == 1:
        with pytest.raises(OSError):
            launcher.ensure_broker_app(tmp_path, source, path)
    else:
        launcher.ensure_broker_app(tmp_path, source, path)
    assert run.call_args.args[0][-4:] == ["-AppPath", str(path), "-Broker", source]
    if result == 3:
        opening.assert_called_once_with(key, path)
    else:
        opening.assert_not_called()


def test_empty_regression_status_does_not_claim_ready_or_no_trade():
    for at in (T.replace(hour=8), T):
        text = active_status(
            "panel",
            dict(
                state="read",
                updated_at=at.isoformat(),
                target_symbols=61,
                streaming_charts=61,
                current_day_chart_symbols=61,
                unresolved_empty_minutes=8,
                unresolved_today_empty_minutes=3,
            ),
            at,
        )
        assert "本日3件／過去5件" in text and "無約定と扱わず" in text
        assert "準備完了" not in text and "取得は継続中" in text


def test_retired_vendor_cannot_be_opened(tmp_path, monkeypatch):
    probe, opened = Mock(), Mock()
    monkeypatch.setattr(launcher.subprocess, "run", probe)
    monkeypatch.setattr(launcher, "open_vendor", opened)
    with pytest.raises(ValueError, match="Unsupported broker"):
        launcher.ensure_broker_app(tmp_path, "mufg_esmart", tmp_path / "KabuS.exe")
    probe.assert_not_called()
    opened.assert_not_called()


@pytest.mark.parametrize(
    "state,samples,expected",
    [
        ("unavailable", 0, "楽天RSS板の取得を確認できません"),
        ("invalid_snapshot", 0, "楽天RSS板の取得を確認できません"),
        ("read", 0, "楽天RSS板の保存不足"),
        ("read", 5, "楽天RSS板の原本保存 5/5銘柄"),
    ],
)
def test_board_state_is_visible_when_research_charts_are_healthy(state, samples, expected):
    data = dict(
        state="read",
        updated_at=T.isoformat(),
        target_symbols=61,
        current_day_chart_symbols=61,
        streaming_charts=61,
        rakuten_board_state=state,
        rakuten_board_targets=5,
        rakuten_board_samples=samples,
    )
    message = active_status("panel", data, T)
    assert expected in message and "当日分足受信中 61/61" in message
    if samples != 5:
        assert "操作は不要" not in message
