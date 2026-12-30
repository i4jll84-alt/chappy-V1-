"""Offline replay of pre-open health, including year-end rollover."""

import gzip
import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from unittest.mock import Mock

import pytest

from trading_system import health_alerts as alerts
from trading_system import intraday_health as h
from trading_system import intraday_health_worker as worker
from trading_system import morning_readiness as morning
from trading_system import rss_stop

DAY = "2027-01-04"
SIGNAL = "2026-12-30"


def at(slot="08:45"):
    return datetime.fromisoformat(f"{DAY}T{slot}:00+09:00")


def components():
    def feed(n):
        return dict(
            active=True,
            manual_stop=False,
            state="recording",
            issues=[],
            target_symbols=n,
            data=dict(recent_symbols=n),
        )

    return dict(panel=feed(61), kabu_panel=feed(31))


def setup(book):
    h.save(
        book / "data/rss-panel/daily" / DAY / "selection.json",
        dict(target_session=DAY, source_date=SIGNAL, published_at="2026-12-30T18:00:00+09:00"),
    )
    h.save(
        book / "data/jquants/daily-snapshots" / SIGNAL / "last_collection.json",
        dict(date=SIGNAL, state="complete", daily_rows=123, next_panel=dict(target_session=DAY)),
    )
    accounts = book / "data/plan-forward/accounts"
    for name in morning.E_ACCOUNTS:
        h.save(
            accounts / name / "sessions" / DAY / "decision.json",
            dict(
                recorded_at=at("08:16").isoformat(),
                target=DAY,
                signal=SIGNAL,
                d_ready=True,
                v_ready=True,
                errors=[],
                d_orders=[],
                v_orders=[],
                v_sell=[],
                watch_codes=[],
                gate=dict(jsf_ready_at_0815=True),
            ),
        )
    h.save(
        accounts / "F/sessions" / DAY / "decision.json",
        dict(
            recorded_at=at("08:18").isoformat(),
            target=DAY,
            signal=SIGNAL,
            status="ready",
            orders=[],
            exits=[],
        ),
    )
    return accounts


def test_zero_safely_distinct_from_no_decision(tmp_path):
    a = setup(tmp_path)

    def assess():
        return morning.readiness(tmp_path, at(), components())

    r = assess()
    assert r["state"] == "ready" and r["labels"]["board"] == "対象なし"
    assert "0件" in r["labels"]["e"] and "0件" in r["labels"]["f"]
    p = a / "F/sessions" / DAY / "decision.json"
    h.save(p, dict(morning.load(p), status="waiting_inputs"))
    assert "f" in assess()["due"]
    p = a / "E_v2/sessions" / DAY / "decision.json"
    h.save(p, dict(morning.load(p), errors=["no_input"]))
    assert "e" in assess()["due"]
    h.save(p, dict(morning.load(p), errors=[], recorded_at=at("08:51").isoformat()))
    assert "e" in assess()["due"]
    assert morning.readiness(tmp_path, at("08:00"), components())["state"] == "waiting"


def test_only_fresh_paper_boards_count(tmp_path):
    a = setup(tmp_path)
    p = a / "E_v3/sessions" / DAY / "decision.json"
    h.save(p, dict(morning.load(p), watch_codes=["87660"], d_orders=[{"qty": 100}]))

    def result():
        return morning.readiness(tmp_path, at(), components())

    assert result()["due"] == ["board"]
    path = a.parent / "mufg-sor/research.sqlite"
    path.parent.mkdir()
    with closing(sqlite3.connect(path)) as db:
        db.execute("create table samples(id integer primary key,symbol,operation,quality,known_at)")
        for sym, quality, sec, valid in [
            ("8766", "observed_book", -181, False),
            ("7203", "observed_book", -5, False),
            ("8766", "observed_book", -5, True),
            ("8766", "incomplete_or_crossed_book", -4, False),
            ("8766", "observed_book", 1, False),
        ]:
            db.execute(
                "insert into samples values(null,?,'board',?,?)",
                (sym, quality, (at() + timedelta(seconds=sec)).isoformat()),
            )
            db.commit()
            assert (result()["state"] == "ready") == valid


def test_rss_preopen_no_trade_required(tmp_path, monkeypatch):
    folder = tmp_path / "data/rss-panel"
    folder.mkdir(parents=True)
    (folder / "research.sqlite").touch()

    def run(status):
        data = {"items": [dict(symbol="7203.T", chart_status=status, bars=[])]}
        raw = gzip.compress(json.dumps(data).encode())
        monkeypatch.setattr(h, "database_tail", lambda *_: [(1, at().isoformat(), "read", raw)])
        return h.data_health(tmp_path, "panel", at())

    assert run("streaming")["issues"] == []
    assert run("connection_required")["issues"] == ["rss_disconnected"]
    assert run("subscribing")["issues"] == ["rss_subscription_unconfirmed"]


def test_stop_today_expires_on_next_verified_session_only(tmp_path):
    p = tmp_path / "data/mufg-panel"
    q = tmp_path / "data/rss-panel"
    rss_stop.publish_stop(p, through=date.fromisoformat(SIGNAL))
    rss_stop.publish_stop(q)
    rss_stop.expire_session_stops(tmp_path, date.fromisoformat(SIGNAL))
    assert (p / "STOP").is_file()
    h.run(tmp_path, clock=at, session_check=lambda *_: False)
    assert (p / "STOP").is_file()
    rss_stop.expire_session_stops(tmp_path, at().date())
    assert not (p / "STOP").exists() and (q / "STOP").exists()


def test_new_stop_wins_expiration_race(tmp_path, monkeypatch):
    p = tmp_path / "data/mufg-panel"
    rss_stop.publish_stop(p, through=date.fromisoformat(SIGNAL))
    original = rss_stop.can_start

    def racing(root, ticket):
        rss_stop.publish_stop(root)
        return original(root, ticket)

    monkeypatch.setattr(rss_stop, "can_start", racing)
    rss_stop.expire_session_stops(tmp_path, at().date())
    assert (p / "STOP").exists() and rss_stop.stop_day(p) is None


def test_caps_and_no_duplicate_kabu():
    c = components()
    c["panel"]["issues"] = ["rss_disconnected"]
    c["kabu_panel"].update(recoverable_installation=True, state="waiting_for_station")
    m = Mock()
    budget = {}
    for _ in range(10):
        h.recovery_actions({"components": c}, m, budget, at("08:00"))
    assert budget == {"pre:panel": 4, "pre:kabu_panel": 4}
    m.reset_mock()
    c["kabu_panel"].update(state="prompt", issues=["saved_observations_stale"])
    h.recovery_actions({"components": c}, m, {}, at("08:55"))
    m.assert_not_called()
    c["panel"]["manual_stop"] = True
    h.recovery_actions({"components": c}, m, {}, at("09:05"))
    m.assert_not_called()


@pytest.mark.parametrize(
    "time,active,expected",
    [
        ("07:30", False, "station_prepared"),
        ("07:35", False, "capture_requested"),
        ("08:40", True, "session_present"),
    ],
)
def test_kabu_preflight(tmp_path, monkeypatch, time, active, expected):
    from trading_system.research import plan_e_sor_capture as cap

    monkeypatch.setattr(h, "calendar_state", lambda *_: True)
    monkeypatch.setattr(h, "monitor_kabu", lambda *_: True)
    monkeypatch.setattr(worker.launcher, "lock_active", lambda *_: active)
    monkeypatch.setattr(cap, "listening", lambda: False, raising=False)
    monkeypatch.setattr(worker.launcher, "default_settings", lambda: dict(mufg_app="broker.lnk"))
    ensure = Mock()
    dispatch = Mock()
    monkeypatch.setattr(worker.launcher, "ensure_broker_app", ensure)
    monkeypatch.setattr(worker, "dispatch_capture", dispatch)
    assert worker.run(tmp_path, "kabu_recovery", clock=lambda: at(time)) == expected
    assert dispatch.call_count == int(expected == "capture_requested")
    ensure.assert_called_once()
    rss_stop.publish_stop(tmp_path / "data/mufg-panel")
    assert worker.run(tmp_path, "kabu_recovery", clock=lambda: at(time)) == "manual_stop"
    ensure.assert_called_once()


def test_reminders_for_unresolved_only(tmp_path, monkeypatch):
    hook = tmp_path / "mock"
    hook.write_bytes(b"mock")
    monkeypatch.setattr(alerts, "path", lambda: hook)
    monkeypatch.setattr(alerts, "protect", lambda *a, **kw: b"local-only")
    deliver = Mock(return_value=("sent", 0))

    def check(slot, issue=True):
        snapshot = {"components": {"panel": {"issues": ["private"] if issue else []}}, "issues": []}
        report = dict(
            before=snapshot,
            after=snapshot,
            schedule=dict(slot=slot),
            finished_at=at(slot).isoformat(),
            next=dict(date=DAY),
        )
        alerts.process(tmp_path, report, {}, network=lambda *_: [], deliver=deliver)

    for slot in ["07:35", "08:00", "08:45", "08:45", "08:50", "08:55"]:
        check(slot)
    assert deliver.call_count == 3
    text = [args.args[1] for args in deliver.call_args_list]
    assert "未解消" in text[1] and "至急" in text[2] and "private" not in str(text)
    check("09:05", False)
    assert "復旧" in deliver.call_args.args[1]


def test_f_target_and_exact_cutoff(tmp_path):
    path = setup(tmp_path) / "F/sessions" / DAY / "decision.json"
    for target, us, ok in ((SIGNAL, 0, False), (DAY, 0, True), (DAY, 1, False)):
        h.save(
            path,
            dict(
                morning.load(path),
                target=target,
                recorded_at=at("08:30").replace(microsecond=us).isoformat(),
            ),
        )
        assert ("f" not in morning.readiness(tmp_path, at(), components())["due"]) == ok


def test_new_installation_starts_but_cannot_claim_receipt(tmp_path):
    c = h.kabu_health(tmp_path, at("07:35"), lambda _: False)
    assert "no_status" in c["issues"] and not c["data"]
    c["recoverable_installation"] = True
    dispatch = Mock()
    h.recovery_actions({"components": {"kabu_panel": c}}, dispatch, {}, at("07:35"))
    dispatch.assert_called_once_with("kabu_recovery")


def test_day_stop_survives_unknown_calendar_and_lifts_at_first_session(tmp_path):
    p = tmp_path / "data/rss-continuous"
    rss_stop.publish_stop(p, through=date.fromisoformat(SIGNAL))
    h.run(
        tmp_path,
        clock=lambda: at("07:30"),
        session_check=Mock(side_effect=ValueError("calendar_date_missing")),
    )
    assert (p / "STOP").exists()
    h.run(
        tmp_path,
        clock=lambda: at("07:35"),
        session_check=lambda *_: True,
        sleeper=lambda _: None,
        probe=lambda *_: {"issues": [], "components": {}},
        starter=Mock(),
    )
    assert not (p / "STOP").exists()


def test_rss_preopen_reopen_once_then_protect_open(tmp_path, monkeypatch):
    from trading_system import research_panel
    from trading_system.research import daytrade_universe

    root = tmp_path / "data/rss-panel"
    h.save(root / "status.json", {"state": "read"})
    c = components()
    c["panel"]["issues"] = ["rss_disconnected"]
    monkeypatch.setattr(h, "calendar_state", lambda *_: True)
    monkeypatch.setattr(h, "snapshot", lambda *_: {"components": c})
    monkeypatch.setattr(worker.launcher, "lock_active", lambda _: True)
    monkeypatch.setattr(worker.launcher, "ensure_broker_app", lambda *_: None)
    monkeypatch.setattr(daytrade_universe, "panel_location", lambda *_: root / "daily" / DAY)
    book = root / "daily" / DAY / ("研究用分足-" + DAY + ".xlsx")
    monkeypatch.setattr(research_panel, "configuration", lambda *_: ([], book))
    close = Mock(return_value=True)
    monkeypatch.setattr(research_panel, "close_paired_book", close)
    import os

    opener = Mock()
    monkeypatch.setattr(os, "startfile", opener, raising=False)
    for hm, want in [
        ("08:35", "workbook_open_requested"),
        ("08:36", "waiting_for_market_update"),
        ("08:45", "opening_restart_deferred"),
    ]:
        assert worker.run(tmp_path, "panel", clock=lambda: at(hm)) == want
    close.assert_called_once_with(book)
    opener.assert_called_once_with(str(book))
    assert not (root / "health-restart.json").exists()


def test_paper_alert_can_recover_before_open(tmp_path, monkeypatch):
    setup(tmp_path)
    path = tmp_path / "config/forward-plans.json"
    h.save(path, {})
    monkeypatch.setattr(h, "monitor_kabu", lambda _: False)
    check = h.snapshot(tmp_path, at(), active=lambda _: False)
    assert check["components"]["paper"]["issues"] == []
    _, events = alerts.changes(dict(before=check, after=check), {"paper": "paper"})
    assert ("recovered", "paper") in events


def test_desktop_daily_stop_never_shortens_indefinite_stop(tmp_path):
    from types import SimpleNamespace

    app = worker.launcher
    view = SimpleNamespace(
        project=tmp_path, vendor_tasks={}, start_notes={}, stopping=set(), message=Mock()
    )
    rss_stop.publish_stop(app.collector_root(tmp_path, "panel"))
    app.Launcher.stop_all(view, today=True)
    panel = app.collector_root(tmp_path, "panel")
    diag = app.collector_root(tmp_path, "rakuten")
    assert (panel / "STOP").exists() and rss_stop.stop_day(panel) is None
    assert rss_stop.stop_day(diag) is not None
    rss_stop.expire_session_stops(tmp_path, date.max)
    assert (panel / "STOP").is_file() and not (diag / "STOP").exists()
    view.refresh_research_starts = Mock()
    view.children = {}
    view.window = Mock()
    view.refresh = Mock()
    view.refresh_daily_save = Mock()
    view.busy = lambda _: False
    view.status = {k: Mock() for k in app.CAPTURES}
    view.requested = {}
    view.vendor_tasks = {}
    app.Launcher.refresh(view)
    assert view.stopping == {"panel"}
    app.Launcher.stop_all(view)
    app.Launcher.refresh(view)
    assert "接続を確認" in view.status["rakuten"].set.call_args.args[0]
