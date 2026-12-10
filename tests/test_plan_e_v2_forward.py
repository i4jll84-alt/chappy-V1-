"""End-to-end checks on the new E account, its board, risk latch and desktop model."""

import shutil
from contextlib import closing
from pathlib import Path

import pytest
from test_plan_e_execution import bar, order, position, quote
from test_plan_e_forward import blank

from trading_system import plan_dashboard, plan_forward
from trading_system.research import c500_rakuten
from trading_system.research.plan_e_v2 import active, execution, forward, inputs, store


@pytest.fixture
def project(tmp_path):
    folder = tmp_path / "config"
    folder.mkdir()
    root = Path(__file__).resolve().parents[1]
    for name in ("plan-e-v2.json", "plan-e-v1.json"):
        shutil.copyfile(root / "config" / name, folder / name)
    return tmp_path


def settle(project, monkeypatch, boards, *, holdings=(), d=(), sells=(), halted=False):
    cfg = store.config(project)
    monkeypatch.setattr(c500_rakuten, "quote_policy", lambda _: "observed_non_special")
    monkeypatch.setattr(c500_rakuten, "snapshots", lambda _, day, code, **kw: boards.get(code, []))
    nav = cfg["capital"]
    cash = nav - sum(p["shares"] * p["mark"] for p in holdings)
    old = dict(
        cash=cash,
        nav=nav,
        peak=nav,
        halt_ref_peak=nav,
        halt_active=halted,
        risk_state="RED_HALT_NEW" if halted else "NORMAL",
        positions=list(holdings),
        last_mark="2026-12-07",
    )
    dec = dict(
        signal=old["last_mark"],
        target="2026-12-08",
        d_orders=list(d),
        v_orders=[],
        v_sell=list(sells),
        gate={},
        v_capital=3_000_000,
        d_capital=2_000_000,
    )
    codes = {p["code"] for p in holdings} | {o["code"] for o in d}
    new, orders, _, flows, _ = execution.settle(
        project, dec, old, [bar(code) for code in codes], cfg
    )
    store.reconcile(dec["target"], old, new, orders, flows, cfg)
    return new, orders


@pytest.mark.parametrize("age,filled", [(60, 100), (61, 0)])
def test_both_quotes_and_event_at_sixty_seconds(project, monkeypatch, age, filled):
    sample = quote(clock=f"09:01:{age - 60:02d}")
    new, rows = settle(project, monkeypatch, {"72030": [sample]}, d=[order()])
    assert rows[0]["filled_qty"] == filled
    assert len(new["positions"]) == bool(filled)
    if not filled:
        assert rows[0]["reason"] == "stale_board"


@pytest.mark.parametrize(
    "bad,reason",
    [("special", "special_quote"), ("stale", "stale_board"), ("missing", "no_received_board")],
)
def test_bad_book_independent_of_other_symbol(project, monkeypatch, bad, reason):
    sample = quote()
    if bad == "special":
        sample[1].update(_rss_non_special=False, _rss_special=True)
    elif bad == "stale":
        sample[1]["Sell1"]["Time"] = "2026-12-08T08:58:59+09:00"
    boards = {"72030": [sample] if bad != "missing" else [], "67580": [quote(ask=1002)]}
    new, rows = settle(project, monkeypatch, boards, d=[order(), order("67580")])
    (pending,) = [r for r in rows if r["fill_status"] == "PENDING_BOARD"]
    assert pending["reason"] == reason and pending["filled_qty"] == 0
    assert [p["code"] for p in new["positions"]] == ["67580"]


def test_depth_lot_buy_and_sell_hold_and_both_open_limits(project, monkeypatch):
    boards = {"72030": [quote(qty=150)], "67580": [quote(qty=99)], "72010": [quote(ask=1011)]}
    new, rows = settle(
        project,
        monkeypatch,
        boards,
        holdings=[position(code="67580", sell_next_open=True)],
        d=[order(shares=200, reserve=202200), order("72010")],
    )
    by_code = {r["code"]: r for r in rows}
    assert by_code["72030"]["filled_qty"] == 100 and by_code["72030"]["fill_status"] == "PARTIAL"
    assert by_code["72010"]["fill_status"] == "MISSED_LIMIT"
    assert by_code["67580"]["reason"] == "exit_depth_insufficient"
    assert next(p for p in new["positions"] if p["code"] == "67580")["sell_next_open"]


def test_red_latch_and_explicit_release(project, monkeypatch):
    cfg = store.config(project)
    book, _ = store.roots(project)
    with closing(store.connect(book, cfg)) as db:
        s = store.get_state(db)
        assert store.risk(s, 4_250_000, cfg)[0]["risk_state"] == "YELLOW_INSPECT"
        latch = store.risk(s, 4_000_000, cfg)[0]
        assert latch["halt_active"]
        s.update(latch, nav=4_500_000)
        with db:
            store.write_state(db, s)
    with closing(store.connect(book, cfg)) as db:
        assert store.risk(store.get_state(db), 5_000_000, cfg)[0]["halt_active"]
        store.resume(db, cfg, forward.stamp("2026-12-11", 8, 0), "検査完了")
        assert not store.get_state(db)["halt_active"]
    new, rows = settle(
        project,
        monkeypatch,
        {"67580": [quote()]},
        holdings=[position(code="67580", sell_next_open=True)],
        d=[order()],
        halted=True,
    )
    assert not new["positions"] and [r["side"] for r in rows] == ["SELL"]


def test_normal_start_and_desktop_use_same_account(project, monkeypatch):
    seed, day, nxt = "2026-12-10", "2026-12-11", "2026-12-14"
    monkeypatch.setattr(forward, "calendar", lambda *_: [seed, day, nxt])
    monkeypatch.setattr(inputs, "prepare", blank)
    assert active.engine(project) is forward
    assert active.scheduled(project, now=forward.stamp(seed, 22, 0))["next_entry"] == day
    summary = {"plans": {}}
    plan_forward.include_plan_e(project / "data/plan-forward", summary)
    row = summary["plans"]["E"]
    assert row["version"] == "v1-plan-e-v2-frozen" and row["nav"] == 5000000
    assert plan_dashboard.account_line(row)[0] == "初回08:15判定待ち"
    assert active.pending(project, day)
    active.scheduled(project, now=forward.stamp(day, 8, 15))
    assert not active.pending(project, day)
    assert c500_rakuten.capture_codes(project, day) == []
    assert active.scheduled(project, now=forward.stamp(day, 22, 0))["status"] == "settled"
    active.scheduled(project, now=forward.stamp(day, 22, 0))
    book, out = store.roots(project)
    assert not (project / "data/plan-forward/accounts/E").exists()
    assert (out / "monitor_daily.csv").exists()
    with closing(store.connect(book, store.config(project))) as db:
        assert db.execute("SELECT count(*) FROM closes").fetchone() == (1,)


def test_operator_stop_and_calendar_failure_have_priority():
    for status in ("operator_stop", "calendar_unconfirmed"):
        row = dict(adapter="plan_e_v2", status=status, halt_active=True)
        assert plan_dashboard.account_line(row)[0] == plan_forward.STATUS_LABELS[status]
        assert plan_forward.summary_status({"E": row}) == "attention"
    assert (
        plan_forward.summary_status({"E": {"status": "settled", "halt_active": True}})
        == "attention"
    )
