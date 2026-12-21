"""Synthetic checks for the fourth paper-only Plan E account."""

import json
from contextlib import closing
from importlib import import_module
from pathlib import Path
from shutil import copyfile

import pandas as pd
import pytest
from test_plan_e_execution import bar, order
from test_plan_e_sor import DAY, archive, at, metadata

from trading_system import plan_e_accounts as accounts
from trading_system import plan_forward, plan_holdings, plan_schedule
from trading_system.research import forward_report_data as data
from trading_system.research import plan_e_sor_capture as capture
from trading_system.research import shared_c_inputs
from trading_system.research.plan_e_cash_first import (
    CONFIG_FILE,
    DISPLAY_NAME,
    PLAN,
    active,
    execution,
    forward,
    inputs,
    store,
)
from trading_system.research.plan_e_v2 import forward as common

ROOT = Path(__file__).resolve().parents[1]
SEED = "2026-12-11"


@pytest.fixture
def project(tmp_path):
    (tmp_path / "config").mkdir()
    copyfile(ROOT / "config" / CONFIG_FILE, tmp_path / "config" / CONFIG_FILE)
    (tmp_path / "config/forward-plans.json").write_text('{"plans":[]}', encoding="utf-8")
    return tmp_path


def decision():
    return dict(
        d_orders=[order(margin_eligible=True)],
        v_orders=[],
        v_sell=[],
        v_audit=[],
        v_capital=4000000,
        gate={"regime_headwind": False, "jsf_ready_at_0815": True},
        d_ready=True,
        v_ready=True,
        signal=SEED,
        target=DAY,
        errors=[],
        refs=[],
        trading_calendar=[SEED, DAY, "2026-12-15"],
    )


def state(project):
    with closing(store.connect(store.roots(project)[0], store.config(project))) as db:
        return store.get_state(db)


def test_four_accounts_independent_capture_and_name(project, monkeypatch):
    for _, pkg, filename, _ in accounts.SPECS[:3]:
        copyfile(ROOT / "config" / filename, project / "config" / filename)
    monkeypatch.setattr(common, "calendar", lambda *args: [SEED, DAY, "2026-12-15"])
    result = accounts.scheduled(project, now=at("07:30:00"))
    keys = ["E", "E_v3", "E_v3_cap980", PLAN]
    assert list(result) == keys
    assert result[PLAN]["status"] == "waiting_0815"
    report = {"plans": {}}
    plan_forward.include_plan_e(project / "data/plan-forward", report)
    assert list(report["plans"]) == keys
    assert report["plans"][PLAN]["display_name"] == "プランE（現物優先）"
    assert report["plans"][PLAN]["nav"] == 5e6
    for k, (_, pkg, _, _) in enumerate(accounts.SPECS):
        j = import_module("trading_system.research." + pkg + ".store")
        session = j.roots(project)[0] / "sessions" / DAY
        session.mkdir(parents=True, exist_ok=True)
        (session / "decision.json").write_text(
            j.encoded(
                dict(target=DAY, config_hash=j.CONFIG_HASH, watch_codes=["72030", f"300{k}0"])
            )
        )
    assert capture.targets(project, DAY) == (["3000", "3001", "3002", "3003", "7203"], True)
    (store.roots(project)[0] / "STOP").touch()
    assert active.scheduled(project, now=at("08:25:00"))["status"] == "operator_stop"
    assert "3003" not in capture.targets(project, DAY)[0]


@pytest.mark.parametrize("recovery", ["saturday", "monday", "retry_before_open", "after_open"])
def test_all_four_accounts_recover_friday_before_next_buy(project, monkeypatch, recovery):
    thursday, friday, saturday, monday, tuesday = (
        "2026-12-17",
        "2026-12-18",
        "2026-12-19",
        "2026-12-21",
        "2026-12-22",
    )
    monkeypatch.setattr(common, "calendar", lambda *_: [SEED, thursday, friday, monday, tuesday])
    attempts = []
    ready = False
    cap_store = import_module("trading_system.research.plan_e_v3_cap980.store")
    monkeypatch.setattr(
        cap_store,
        "calendar_days",
        lambda *_args, **_kwargs: (
            {
                friday: "1",
                saturday: "0",
                "2026-12-20": "0",
                monday: "1",
                tuesday: "1",
                "2026-12-23": "1",
            },
            [{"dataset": "fixture_calendar"}],
        ),
    )

    def prepared(project, signal, target, cutoff, old, cfg):
        assert cutoff == common.stamp(target, 8, 15)
        doc = decision()
        if target == friday:
            doc["d_orders"] = []
        doc["d_candidate_audit"] = [{"code": o["code"], "reasons": []} for o in doc["d_orders"]]
        return doc

    close_day = common.close_day

    def settle(project, db, doc, old, now, cfg, **kwargs):
        assert doc["target"] == friday
        attempts.append((now.date().isoformat(), doc["recorded_at"]))
        if not ready:
            return False
        return close_day(project, db, doc, old, now, cfg, **kwargs)

    monkeypatch.setattr(common, "close_day", settle)
    for _, package, filename, _ in accounts.SPECS:
        copyfile(ROOT / "config" / filename, project / "config" / filename)
        module = import_module("trading_system.research." + package)
        journal = import_module(module.__name__ + ".store")
        reader = import_module(module.__name__ + ".inputs")
        monkeypatch.setattr(reader, "prepare", prepared)
        book, _ = journal.roots(project)
        with closing(journal.connect(book, journal.config(project))) as db, db:
            journal.write_state(db, dict(journal.get_state(db), last_mark=thursday))

    accounts.scheduled(project, now=common.stamp(friday, 8, 15))
    assert not attempts
    if recovery == "saturday":
        ready = True
        assert (
            plan_schedule.run_scheduled_close(project, now=common.stamp(saturday, 7, 36))["state"]
            == "weekend"
        )
        assert [day for day, _ in attempts] == [saturday] * 4
        plan_schedule.run_scheduled_close(project, now=common.stamp(saturday, 7, 50))
    elif recovery in ("retry_before_open", "after_open"):
        result = accounts.scheduled(project, now=common.stamp(monday, 8, 15))
        assert all(
            row["d_candidates"] == 0 and row["last_mark"] == thursday for row in result.values()
        )
    ready = True
    hour, minute = (9, 1) if recovery == "after_open" else (8, 24)
    result = accounts.scheduled(project, now=common.stamp(monday, hour, minute))
    assert all(row["last_mark"] == friday for row in result.values()), result
    for _, package, _, _ in accounts.SPECS:
        journal = import_module("trading_system.research." + package + ".store")
        with closing(journal.connect(journal.roots(project)[0], journal.config(project))) as db:
            assert db.execute("SELECT day FROM closes").fetchall() == [(friday,)]
            prior = common.event(db, "decisions", friday)
            assert prior["prospective"] and prior["recorded_at"].startswith(friday)
            current = common.event(db, "decisions", monday)
            if recovery == "after_open":
                assert not current["prospective"] and not current["d_orders"]
                assert current["d_candidate_audit"][0]["reasons"] == ["prior_account_unreconciled"]
            else:
                assert current["prospective"] and len(current["d_orders"]) == 1
                assert current["d_candidate_audit"][0]["reasons"] == []
            if recovery == "retry_before_open":
                assert current["pre_recovery_decision"]["errors"] == [
                    {"reason": "prior_account_unreconciled"}
                ]
    assert all(stamp.startswith(friday) for _, stamp in attempts)


@pytest.mark.parametrize("eligible,expected", [(True, "margin"), (False, "skip")])
def test_v_reserve_and_credit_eligibility(project, eligible, expected):
    cfg = store.config(project)
    old = state(project)
    doc = decision()
    doc["v_orders"] = [dict(code="11110", limit_price=500)]
    doc["d_orders"][0]["margin_eligible"] = eligible
    old["cash"] = 300000
    inputs.freeze_funding(doc, old, cfg)
    assert doc["funding_log"][0]["method"] == expected
    assert doc["v_orders"][0]["sor_preopen_max_qty"] == 500
    assert len(doc["d_orders"]) == int(eligible)


@pytest.mark.parametrize("mode", ["halt", "headwind", "unknown"])
def test_no_new_d_under_guards(project, mode):
    old = state(project)
    old["halt_active"] = mode == "halt"
    doc = decision()
    doc["gate"]["regime_headwind"] = {"halt": False, "headwind": True, "unknown": None}[mode]
    inputs.freeze_funding(doc, old, store.config(project))
    assert doc["d_orders"] == []


@pytest.mark.parametrize("credit", [False, True])
def test_fill_stop_interest_and_costs(project, credit):
    cfg = store.config(project)
    old = state(project)
    archive(project, metadata())
    doc = decision()
    if credit:
        old["cash"] = 101050
    inputs.freeze_funding(doc, old, cfg)
    new, orders, _, flows, _ = execution.settle(project, doc, old, [bar(Low=950)], cfg)
    audit = store.reconcile(DAY, old, new, orders, flows, cfg)
    assert [o["cash_margin"] for o in orders] == ([2, 3] if credit else [1, 1])
    assert all(o["paper_only"] for o in orders)
    assert audit["margin_interest_paid"] == (7 if credit else 0)
    assert [row["commission_yen"] for row in orders] == [0, 0]
    assert audit["ending_equity"] == pytest.approx(old["cash"] - 5200 - (7 if credit else 0))
    assert audit["cash_recon_diff_yen"] == 0


def test_missing_board_is_never_an_assumed_buy(project):
    cfg = store.config(project)
    doc = decision()
    old = state(project)
    inputs.freeze_funding(doc, old, cfg)
    new, orders, _, flows, _ = execution.settle(project, doc, old, [bar()], cfg)
    audit = store.reconcile(DAY, old, new, orders, flows, cfg)
    assert new["positions"] == [] and audit["pending_board"] == 1


def test_morning_close_repeat_report_and_spot_d(project, monkeypatch):
    archive(project, metadata())
    monkeypatch.setattr(common, "calendar", lambda *args: [SEED, DAY, "2026-12-15"])
    monkeypatch.setattr(inputs, "prepare", lambda *args: decision())
    monkeypatch.setattr(shared_c_inputs, "close_frame", lambda *args: pd.DataFrame([bar()]))
    book, _ = store.roots(project)
    first = forward.scheduled(project, now=at("08:25:00"))
    assert first["status"] == "waiting_close", first
    assert forward.watch_codes(project, DAY) == ["7203"]
    for _ in range(2):
        final = forward.scheduled(project, now=at("18:30:00"))
        assert final["status"] == "settled", final
    with closing(store.connect(book, store.config(project))) as db:
        close = common.event(db, "closes", DAY)
        assert close["orders"][0]["trade_type"] == "SPOT"
        assert db.execute("select count(*) from closes").fetchone()[0] == 1
        assert common.event(db, "decisions", DAY)["d_orders"][0]["funding"] == "cash"
    snap = active.status(project)
    assert snap["nav"] == 5002000 and snap["margin_notional"] == 0
    assert plan_holdings.positions(project, PLAN, snap)
    monkeypatch.setattr(data, "_calendar", lambda *a: ([SEED, DAY], "2026-12-15"))
    monkeypatch.setattr(data, "_topix", lambda *a: {SEED: 100, DAY: 100})
    monkeypatch.setattr(
        data,
        "dated_inputs",
        lambda *a: ({"72030": [dict(C=1020, Date=DAY)]}, {"72030": dict(CoName="test")}, []),
    )
    packet = data.build_report_packet(project, DAY, now=at("19:00:00"))
    assert packet["active_plan_ids"] == [PLAN]
    row = packet["plans"][PLAN]
    assert row["display_name"] == DISPLAY_NAME
    assert row["history_status"] == "complete", row
    assert row["nav"] == 5002000 and row["fees"] == 0
    from trading_system.research import forward_reports

    packet["report_periods"] = ["day"]
    path = project / "packet.json"
    path.write_text(json.dumps(packet, ensure_ascii=False), encoding="utf8")
    rendered = forward_reports.render(path, project / "pdf", {})
    pages = forward_reports.PdfReader(rendered["reports"]["day"]["path"]).pages
    assert any(DISPLAY_NAME in p.extract_text() for p in pages)
    assert active.fills(project, DAY, at("19:00:00")) == [("7203", "買い約定", 100, 1000)]
    with closing(store.connect(book, store.config(project))) as db, db:
        close["orders"][0]["trade_type"] = "MARGIN_LONG"
        db.execute("update closes set body=? where day=?", (json.dumps(close), DAY))
    assert (
        data.build_report_packet(project, DAY, now=at("19:00:00"))["plans"][PLAN]["status"]
        == "unavailable"
    )


def test_margin_capacity_guard(project):
    cfg = store.config(project)
    old = dict(state(project), cash=100000)
    archive(project, metadata())
    doc = decision()
    inputs.freeze_funding(doc, old, cfg)
    new, orders, _, flows, _ = execution.settle(project, doc, old, [bar(Low=950)], cfg)
    store.reconcile(DAY, old, new, orders, flows, cfg)
    assert len(orders) == 1 and not orders[0]["filled_qty"]
    assert orders[0]["fill_status"] == "SKIPPED_CASH"
    assert not new["positions"]


def test_unavailable_credit_check_only_prevents_borrowing(project, monkeypatch):
    monkeypatch.setattr(inputs.base, "prepare", lambda *args: decision())
    monkeypatch.setattr(inputs, "calendar_days", lambda *args, **kwargs: ({DAY: "1"}, []))

    def unavailable(*args):
        raise ValueError("not received")

    monkeypatch.setattr(inputs, "dated_inputs", unavailable)
    cfg = store.config(project)
    old = state(project)
    doc = inputs.prepare(project, SEED, DAY, at("08:15:00"), old, cfg)
    inputs.freeze_funding(doc, old, cfg)
    assert doc["d_orders"][0]["funding"] == "cash"
    assert doc["gate"]["margin_screen"] == "unconfirmed"
    old["cash"] = 5000
    inputs.freeze_funding(doc, old, cfg)
    assert not doc["d_orders"]


def test_spot_and_margin_valued_separately(project):
    cfg = store.config(project)
    common_pos = dict(strategy="D", shares=100, entry_price=1000, mark=1100)
    s = dict(
        cash=4800000,
        positions=[
            dict(common_pos, trade_type="SPOT"),
            dict(common_pos, trade_type="MARGIN_LONG", accrued_interest=7),
        ],
    )
    m = execution.metrics(s, cfg)
    assert m["nav"] == 4800000 + 110000 + 10000 - 7 and m["spot_market_value"] == 110000
    assert m["margin_notional"] == 100000 and m["total_accrued_interest"] == 7
