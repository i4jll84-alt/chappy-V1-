"""Monitoring reconstructs retained journal facts without changing the account."""

import csv
import json
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from trading_system.research.plan_e_v2 import monitor


@pytest.fixture
def cfg():
    return dict(
        reference_buy_slip=0.001, reference_sell_slip=0.001, risk=dict(yellow_pct=-15, red_pct=-20)
    )


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    for table in ("decisions", "closes", "reviews"):
        conn.execute(f"CREATE TABLE {table}(day TEXT PRIMARY KEY,body TEXT)")
    conn.execute("CREATE TABLE resumes(id INTEGER PRIMARY KEY,body TEXT)")
    yield conn
    conn.close()


def put(db, table, day, body):
    db.execute(f"INSERT INTO {table} VALUES(?,?)", (day, json.dumps(body)))


def decision(db, day, ready=True, halted=False):
    put(
        db,
        "decisions",
        day,
        dict(
            halt_at_decision=halted,
            gate=dict(jsf_ready_at_0815=ready, jsf_matched_count=0, d_raw_signal_count=0),
        ),
    )


def fill(side="BUY", qty=100, ref=1000, px=1002, fee=10, **extra):
    row = dict(
        order_id="one",
        strategy="D",
        side=side,
        code="12340",
        session_type="OPEN",
        filled_qty=qty,
        order_qty=100,
        ref_price=ref,
        exec_price=px,
        commission_yen=fee,
        limit_price=1001,
        fill_status="FILLED",
        paper_only=True,
    )
    row.update(extra)
    return row


def close(db, day, orders=(), nav=5_000_000, dd=0, halt_dd=0, halted=False):
    put(
        db,
        "closes",
        day,
        dict(
            orders=list(orders),
            audit=dict(
                ending_equity=nav,
                ending_cash=nav - 1_500_000,
                d_market_value=1_000_000,
                v_market_value=500_000,
                drawdown_pct=dd,
                halt_ref_drawdown_pct=halt_dd,
                risk_state="RED_HALT_NEW"
                if halted
                else "YELLOW_INSPECT"
                if dd <= -15
                else "NORMAL",
                halt_active=halted,
            ),
            state=dict(positions=[dict(strategy="D"), dict(strategy="V")]),
            recorded_at=day + "T16:00:00+09:00",
        ),
    )


def read(out, key):
    with (out / monitor.FILES[key][0]).open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def test_empty_is_not_zero_and_does_not_require_state_or_quarters(db, tmp_path, cfg):
    result = monitor.export(db, tmp_path, cfg)
    assert result["status"] == "EMPTY"
    assert result["latest"] is None and result["total_cost"] is None
    for key in monitor.FILES:
        assert read(tmp_path, key) == []
    assert json.loads(Path(result["paths"]["status"]).read_text(encoding="utf-8")) == result


def test_theory_and_market_slip_with_fee_are_separate_and_signed(db, tmp_path, cfg):
    day = "2026-12-09"
    decision(db, day)
    close(db, day, [fill(), fill("SELL", px=998, order_id="two")])
    result = monitor.export(db, tmp_path, cfg)
    buy, sell = read(tmp_path, "orders")
    assert float(buy["theory_price"]) == pytest.approx(1001)
    assert float(buy["market_slip_bp"]) == pytest.approx(20)
    assert float(buy["theory_slip_bp"]) == pytest.approx((1002 / 1001 - 1) * 10000)
    assert float(buy["total_cost_bp"]) == pytest.approx(21)
    assert float(sell["theory_price"]) == pytest.approx(999)
    assert float(sell["theory_slip_bp"]) == pytest.approx((1 - 998 / 999) * 10000)
    assert result["latest"]["investment_ratio"] == 0.3
    assert result["latest"]["cash_ratio"] == 0.7
    assert result["latest"]["d_position_count"] == result["latest"]["v_position_count"] == 1
    assert result["total_cost"]["total_cost_bp"] == pytest.approx(21)
    assert result["total_cost"]["commission_yen"] == 20
    assert result["paper_only"] is True


def test_theory_buy_limit_caps_and_favorable_slip_is_negative(db, tmp_path, cfg):
    day = "2026-12-09"
    close(db, day, [fill(px=999, limit_price=1000.5, fee=0)])
    monitor.export(db, tmp_path, cfg)
    row = read(tmp_path, "orders")[0]
    assert float(row["theory_price"]) == 1000.5
    assert float(row["market_slip_bp"]) == pytest.approx(-10)
    assert float(row["total_cost_bp"]) == pytest.approx(-10)


def test_pending_review_is_not_confirmed_fill_and_rebuild_replaces_it(db, tmp_path, cfg):
    day = "2026-12-09"
    decision(db, day, ready=False)
    put(
        db,
        "reviews",
        day,
        dict(
            reason="plan_e_review:stale_board:12340",
            orders=[fill(), fill(filled_qty=None, fill_status=None, order_id="pending")],
        ),
    )
    before = db.total_changes
    result = monitor.export(db, tmp_path, cfg)
    assert db.total_changes == before
    row = result["latest"]
    assert row["nav"] is None and row["investment_ratio"] is None
    assert row["filled_order_count"] is None
    assert row["freshness_hold_count"] == 1
    assert row["jsf_d_skip_status"] == "JSF_UNAVAILABLE_D_SKIPPED"
    assert result["total_cost"]["total_cost_bp"] is None
    assert all(r["total_cost_bp"] == "" for r in read(tmp_path, "orders"))
    assert read(tmp_path, "daily")[0]["nav"] == ""
    close(db, day, [])
    # A retained stale review must not override a now confirmed close.
    rebuilt = monitor.export(db, tmp_path, cfg)
    assert rebuilt["latest"]["nav"] == 5_000_000
    assert rebuilt["latest"]["filled_order_count"] == 0
    assert rebuilt["latest"]["freshness_hold_count"] == 0
    assert read(tmp_path, "orders") == []


def valid_morning(db, day, **changes):
    data = dict(
        target=day,
        prospective=True,
        recorded_at=day + "T08:15:30+09:00",
        gate=dict(jsf_ready_at_0815=True, batch_error_count=0),
        halt_at_decision=False,
        errors=[],
        d_ready=True,
        v_ready=True,
    )
    put(db, "decisions", day, dict(data, **changes))


def test_intraday_wait_is_informational_until_evening_but_remains_auditable(db, tmp_path, cfg):
    day = "2026-12-17"
    valid_morning(db, day)
    now = datetime.fromisoformat(day + "T10:00:00+09:00")
    before = db.total_changes
    result = monitor.export(db, tmp_path, cfg, now=now)
    assert result["status"] == "AWAITING_CLOSE"
    assert result["messages"] == result["active_alerts"] == []
    assert result["close_wait"]["code"] == "VALUATION_PENDING"
    assert result["latest"]["nav"] is None
    assert read(tmp_path, "alerts")[0]["code"] == "VALUATION_PENDING"
    assert read(tmp_path, "daily")[0]["nav"] == ""
    for at in (now.replace(hour=22), now.replace(day=18)):
        overdue = monitor.export(db, tmp_path, cfg, now=at)
        assert overdue["status"] == "ATTENTION"
        assert overdue["active_alerts"] == [result["close_wait"]]
        assert overdue["messages"] == [result["close_wait"]["message"]]
    assert db.total_changes == before


@pytest.mark.parametrize(
    "changes",
    [
        dict(prospective=False),
        dict(errors=[{"reason": "input_failed"}]),
        dict(gate=dict(jsf_ready_at_0815=False, batch_error_count=0)),
        dict(gate=dict(jsf_ready_at_0815=True, batch_error_count=1)),
        dict(halt_at_decision=True),
        dict(recorded_at="2026-12-17T09:00:00+09:00"),
        dict(recorded_at=None),
        dict(v_ready=False),
    ],
)
def test_impaired_decision_is_not_a_routine_wait(db, tmp_path, cfg, changes):
    day = "2026-12-17"
    valid_morning(db, day, **changes)
    now = datetime.fromisoformat(day + "T10:00:00+09:00")
    result = monitor.export(db, tmp_path, cfg, now=now)
    assert result["status"] == "ATTENTION"
    assert any(a["code"] == "VALUATION_PENDING" for a in result["active_alerts"])


def test_intraday_review_and_parallel_cost_alert_are_not_silenced(db, tmp_path, cfg):
    day = "2026-12-17"
    close(db, "2026-12-16", [fill(px=1010)])
    valid_morning(db, day)
    now = datetime.fromisoformat(day + "T10:00:00+09:00")
    result = monitor.export(db, tmp_path, cfg, now=now)
    assert result["status"] == "ATTENTION" and result["messages"]
    assert {a["code"] for a in result["active_alerts"]} == {"COST_50BP"}
    put(db, "reviews", day, dict(reason="board_missing", orders=[]))
    result = monitor.export(db, tmp_path, cfg, now=now)
    assert "board_missing" in result["messages"]
    assert result["latest"]["valuation_status"] == "PENDING_REVIEW"


def test_awaiting_close_and_confirmed_no_trades_are_distinct(db, tmp_path, cfg):
    decision(db, "2026-12-09", ready=None)
    decision(db, "2026-12-10")
    close(db, "2026-12-10", [])
    monitor.export(db, tmp_path, cfg)
    waiting, confirmed = read(tmp_path, "daily")
    assert waiting["jsf_status"] == "UNKNOWN"
    assert waiting["nav"] == waiting["order_count"] == waiting["board_missing_hold_count"] == ""
    assert confirmed["order_count"] == confirmed["filled_order_count"] == "0"
    assert confirmed["market_slip_bp"] == confirmed["total_cost_bp"] == ""


@pytest.mark.parametrize(
    ("reason", "column"),
    [
        ("no_received_board", "board_missing_hold_count"),
        ("incomplete_board", "board_missing_hold_count"),
        ("snapshot_unverified", "freshness_hold_count"),
        ("stale_board", "freshness_hold_count"),
        ("special_quote", "special_quote_hold_count"),
        ("insufficient_depth", "quantity_hold_count"),
        ("exit_depth_insufficient", "quantity_hold_count"),
        ("event_book_unavailable", "unclassified_hold_count"),
        ("quote_condition_unverified", "unclassified_hold_count"),
    ],
)
def test_order_holds_count_once_with_confirmed_nav(db, tmp_path, cfg, reason, column):
    close(
        db,
        "2026-12-09",
        [
            fill(
                fill_status="PENDING_BOARD",
                filled_qty=None,
                exec_price=None,
                commission_yen=None,
                reason=reason,
            )
        ],
    )
    result = monitor.export(db, tmp_path, cfg)
    row = result["latest"]
    assert row["nav"] == 5_000_000
    assert row[column] == 1
    assert sum(row[k] for k in row if k.endswith("_hold_count")) == 1
    assert row["pending_order_count"] == 1
    assert row["total_cost_bp"] is None
    assert result["total_cost"]["cost_status"] == "PARTIAL"


def test_partial_and_missed_liquidity_are_quantity_issues(db, tmp_path, cfg):
    close(
        db,
        "2026-12-09",
        [
            fill(fill_status="PARTIAL", qty=50),
            fill(fill_status="MISSED_LIQUIDITY", qty=0, px=None, fee=0, order_id="two"),
        ],
    )
    result = monitor.export(db, tmp_path, cfg)
    assert result["latest"]["quantity_hold_count"] == 2
    assert result["latest"]["filled_order_count"] == 1
    assert result["total_cost"]["market_notional_yen"] == 50_000


def test_weighted_monthly_cumulative_cost_and_thresholds(db, tmp_path, cfg):
    # Exactly 30bp = 20bp market slip + 10bp actual fee. Theory slip is ~10bp.
    close(db, "2026-11-30", [fill(fee=100)])
    # Exactly 50bp = 40bp market slip + 10bp fee.
    close(db, "2026-12-01", [fill(qty=300, px=1004, fee=300)])
    result = monitor.export(db, tmp_path, cfg)
    november, december, total = read(tmp_path, "costs")
    assert float(november["total_cost_bp"]) == 30
    assert november["cost_band"] == "REVIEW_30BP"
    assert float(december["total_cost_bp"]) == 50
    assert december["cost_band"] == "CRITICAL_50BP"
    assert float(total["total_cost_bp"]) == 45
    assert result["total_cost"]["total_cost_bp"] == 45
    assert {a["code"] for a in result["active_alerts"]} == {"COST_30BP", "COST_50BP", "JSF_UNKNOWN"}
    assert all(a["code"] != "DD_HALT" for a in result["active_alerts"])


def test_missing_fee_does_not_become_zero_or_recalculated_fee(db, tmp_path, cfg):
    close(db, "2026-12-09", [fill(fee=None)])
    result = monitor.export(db, tmp_path, cfg)
    assert result["total_cost"]["cost_status"] == "PARTIAL"
    assert result["total_cost"]["missing_cost_order_count"] == 1
    assert result["latest"]["market_slip_bp"] == pytest.approx(20)
    assert result["total_cost"]["total_cost_bp"] is None
    assert read(tmp_path, "orders")[0]["commission_yen"] == ""


def test_dd_boundary_alerts_latched_halt_and_resume_log(db, tmp_path, cfg):
    close(db, "2026-12-09", dd=-15)
    close(db, "2026-12-10", dd=-20, halt_dd=-20, halted=True)
    close(db, "2026-12-11", dd=-10, halt_dd=-10, halted=True)
    db.execute(
        "INSERT INTO resumes(body) VALUES(?)",
        (
            json.dumps(
                dict(
                    executed_at="2026-12-12T08:00:00+09:00",
                    reason="点検完了",
                    halt_ref_peak=4_500_000,
                    last_mark="2026-12-11",
                )
            ),
        ),
    )
    result = monitor.export(db, tmp_path, cfg)
    alerts = read(tmp_path, "alerts")
    assert [a["code"] for a in alerts if a["code"] != "JSF_UNKNOWN"] == [
        "DD_WARNING",
        "DD_HALT",
        "DD_HALT",
        "MANUAL_RESUME",
    ]
    assert alerts[-1]["message"] == "点検完了"
    # Export never resets the risk latch or mutates the SQLite journal.
    assert json.loads(db.execute("SELECT body FROM closes WHERE day='2026-12-11'").fetchone()[0])[
        "audit"
    ]["halt_active"]
    assert result["latest"]["halt_active"] is True
    assert result["current_halt_active"] is False
    assert result["latest_resume"]["reason"] == "点検完了"
    assert not any(a["code"] == "DD_HALT" for a in result["active_alerts"])


def test_export_is_deterministic_and_all_periods_remain_visible(db, tmp_path, cfg):
    close(db, "2026-11-30", [fill()])
    decision(db, "2026-12-01")
    monitor.export(db, tmp_path, cfg)
    initial = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    monitor.export(db, tmp_path, cfg)
    assert initial == {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    assert len(read(tmp_path, "costs")) == 3
    assert read(tmp_path, "costs")[-1]["cost_status"] == "PARTIAL"


def test_preopen_resume_after_observation_uses_prior_mark_and_does_not_repeat_halt(
    db, tmp_path, cfg
):
    close(db, "2026-12-09", dd=-20, halt_dd=-20, halted=True)
    put(
        db,
        "decisions",
        "2026-12-10",
        dict(halt_at_decision=True, recorded_at="2026-12-10T08:15:00+09:00", gate={}),
    )
    db.execute(
        "INSERT INTO resumes(body) VALUES(?)",
        (
            json.dumps(
                dict(
                    executed_at="2026-12-10T08:20:00+09:00",
                    reason="朝点検完了",
                    halt_ref_peak=4_000_000,
                    last_mark="2026-12-09",
                )
            ),
        ),
    )
    result = monitor.export(db, tmp_path, cfg)
    assert result["latest"]["halt_active"] is True  # Historical observation.
    assert result["current_halt_active"] is False
    assert result["current_risk_state"] == "YELLOW_INSPECT"
    assert not any(a["code"] == "DD_HALT" for a in result["active_alerts"])
    assert any(a["code"] == "DD_WARNING" for a in result["active_alerts"])
    # A later close can establish a new halt after that explicit resume.
    close(db, "2026-12-10", dd=-36, halt_dd=-20, halted=True)
    result = monitor.export(db, tmp_path, cfg)
    assert result["current_halt_active"] is True
    assert any(a["code"] == "DD_HALT" for a in result["active_alerts"])


def test_review_does_not_count_a_pending_board_instruction_twice(db, tmp_path, cfg):
    put(
        db,
        "reviews",
        "2026-12-09",
        dict(
            reason="special_quote",
            orders=[fill(fill_status="PENDING_BOARD", filled_qty=None, reason="special_quote")],
        ),
    )
    result = monitor.export(db, tmp_path, cfg)
    assert result["latest"]["special_quote_hold_count"] == 1
    row = read(tmp_path, "orders")[0]
    assert row["reason"] == "special_quote"
    assert "board_quote_price" in row and "known_at" in row


@pytest.mark.parametrize("retry", [False, True])
def test_open_sell_hold_explains_only_recorded_retry(db, tmp_path, cfg, retry):
    day = "2026-12-09"
    decision(db, day)
    order = fill(
        side="SELL",
        qty=0,
        px=None,
        fee=0,
        fill_status="PENDING_BOARD",
        reason="mufg_ordinary_book_unavailable",
    )
    close(db, day, [order])
    data = json.loads(db.execute("SELECT body FROM closes").fetchone()[0])
    data["state"]["positions"][0].update(code="12340", shares=100, sell_next_open=retry)
    db.execute("UPDATE closes SET body=?", (json.dumps(data),))
    result = monitor.export(db, tmp_path, cfg)
    assert result["status"] == "ATTENTION"
    assert {a["code"] for a in result["active_alerts"]} == {"COST_INCOMPLETE", "EXECUTION_QUALITY"}
    if retry:
        assert len(result["messages"]) == 1
        assert "1234 100株" in result["messages"][0]
        assert "次の寄付で再判定" in result["messages"][0]
        assert "未確定" in result["messages"][0]
    else:
        assert result["messages"] == [a["message"] for a in result["active_alerts"]]
    assert (
        monitor._display_messages(
            result["active_alerts"] + [dict(code="DD_WARNING", message="DD")], data
        )[-1]
        == "DD"
    )
