"""Calendar coverage and integrated gates for the fixed Plan E forward review."""

import csv
import json
import shutil
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

import pytest

from trading_system.research import plan_e_review as review
from trading_system.research import plan_e_store as store

SEED = "2026-12-08"


def sample():
    # Synthetic sessions are supplied explicitly. Production reads the exchange calendar.
    sessions = [
        "2026-12-09",
        "2027-02-26",
        "2027-03-01",
        "2027-05-19",
        "2027-05-20",
        "2027-05-21",
        "2027-05-24",
        "2027-05-25",
        "2027-05-26",
        "2027-05-27",
        "2027-05-28",
        "2027-05-31",
        "2027-06-01",
    ]
    gate = []
    account = []
    for day in sessions:
        quarter = day in {"2027-03-01", "2027-06-01"}
        gate.append(
            dict(
                trade_date=day,
                config_hash=store.CONFIG_HASH,
                jsf_ready_at_0815="True",
                d_raw_signal_count="10",
                d_excluded_by_jsf_restrict="1",
                d_final_order_count="0",
                batch_error_count="0",
                observation_status="PREOPEN",
                v_rebalance_day=str(quarter),
                v_quarter_sealed=str(quarter),
                v_audit_row_count="0" if quarter else "",
                regime_headwind=str(quarter),
            )
        )
        account.append(
            dict(
                trade_date=day,
                valuation_status="CONFIRMED",
                cash_recon_diff_yen="0",
                drawdown_pct="0",
                risk_state="NORMAL",
                halt_active="False",
                open_cash_before_buy="5000000",
                d_buy_used_cash="0",
                v_buy_used_cash="0",
                intraday_close_sell_cash="0",
                ending_cash="5000000",
                prev_equity="5000000",
                d_market_value="0",
                v_market_value="0",
                ending_equity="5000000",
                equity_peak="5000000",
            )
        )
    gate[-1]["d_final_order_count"] = "1"
    account[-1].update(
        d_buy_used_cash="100060",
        ending_cash="4899940",
        d_market_value="100000",
        ending_equity="4999940",
        drawdown_pct="-0.0012",
    )
    order = dict(
        trade_date=sessions[-1],
        order_id="E-2027-06-01-D-BUY-12340-OPEN",
        strategy="D",
        side="BUY",
        session_type="OPEN",
        code="1234",
        filled_qty="100",
        order_qty="100",
        fill_status="FILLED",
        valuation_status="CONFIRMED",
        slip_bp="0",
        exec_price="1000",
        ref_price="1000",
        board_quote_price="1000",
        board_quote_qty="100",
        limit_price="1010",
        commission_yen="60",
    )
    return sessions, dict(gate=gate, account=account, orders=[order], v3=[])


def test_good_receipts_only_go_from_june():
    sessions, logs = sample()
    result = review.assess(logs, sessions, sessions[-1], SEED, opening_cash=5_000_000)
    assert result["step2"]["status"] == "PASS"
    assert result["step4"]["status"] == "GO", result["step4"]
    assert result["step4"]["v3"]["completed"] == 2
    assert (
        review.assess(logs, sessions, "2027-05-31", SEED, opening_cash=5_000_000)["step4"]["status"]
        == "NOT_DUE"
    )


@pytest.mark.parametrize(
    "failure",
    [
        "both_missing",
        "different_dates",
        "duplicate",
        "jsf_false",
        "null_cash",
        "pending",
        "bad_hash",
        "negative_errors",
        "nonfinite",
        "missed_morning",
        "stale_tail",
        "cash_over",
        "hash_missing",
        "off_calendar",
    ],
)
def test_dryrun_fails_closed(failure):
    sessions, logs = sample()
    g = logs["gate"]
    a = logs["account"]
    if failure == "both_missing":
        del g[-2]
        del a[-2]
    elif failure == "different_dates":
        del g[-2]
        del a[-3]
    elif failure == "duplicate":
        a[-2] = a[-1]
    elif failure == "jsf_false":
        g[-2]["jsf_ready_at_0815"] = "False"
    elif failure == "null_cash":
        a[-2]["cash_recon_diff_yen"] = ""
    elif failure == "pending":
        a[-2]["valuation_status"] = "PENDING_REVIEW"
    elif failure == "bad_hash":
        for row in g:
            row["config_hash"] = "same-wrong-hash"
    elif failure == "negative_errors":
        g[-2]["batch_error_count"] = "-1"
    elif failure == "nonfinite":
        a[-2]["cash_recon_diff_yen"] = "NaN"
    elif failure == "missed_morning":
        g[-2]["observation_status"] = "MISSED_PREOPEN"
    elif failure == "stale_tail":
        g.pop()
        a.pop()
    elif failure == "cash_over":
        a[-2]["cash_recon_diff_yen"] = "-0.01001"
    elif failure == "hash_missing":
        g[-2]["config_hash"] = ""
    else:
        a.append(dict(a[-2], trade_date="2027-05-30"))
    assert review.check_dryrun(g, a, sessions, sessions[-1], SEED)["status"] == "FAIL"


def test_zero_ten_day_boundaries_and_no_early_go():
    sessions, logs = sample()
    for n in range(11):
        end = sessions[n - 1] if n else SEED
        logs["account"][max(0, n - 1)]["cash_recon_diff_yen"] = "-0.01"
        r = review.check_dryrun(logs["gate"], logs["account"], sessions[:n], end, SEED)
        assert r["status"] == ("PASS" if n == 10 else "WAITING")
        assert r["confirmed_days"] == n


def test_startup_failure_not_erased_by_later_clean_dryrun():
    s, logs = sample()
    logs["gate"][0]["batch_error_count"] = "1"
    r = review.assess(logs, s, s[-1], SEED, opening_cash=5_000_000)
    assert r["step2"]["status"] == "PASS"
    assert r["step4"]["status"] == "NO-GO"
    assert r["step4"]["integrity"]["batch_errors"] == 1


def test_risk_stop_binds_even_if_every_numeric_gate_passes():
    s, logs = sample()
    logs["account"][-1].update(risk_state="RED_HALT_NEW", halt_active="True", drawdown_pct="-20")
    r = review.assess(logs, s, s[-1], SEED, opening_cash=5_000_000)["step4"]
    assert r["quantitative_gates_passed"] and r["status"] == "NO-GO"


def test_no_july_lookahead_into_june():
    s, logs = sample()
    logs["gate"].append(dict(logs["gate"][-1], trade_date="2027-07-01", batch_error_count="1"))
    r = review.assess(logs, [*s, "2027-07-01"], "2027-07-01", SEED, opening_cash=5_000_000)
    assert r["step4"]["status"] == "GO"
    assert r["step4"]["as_of"] == "2027-06-30"
    assert r["step2"]["status"] == "FAIL"


@pytest.mark.parametrize(
    "raw,exclude,passed",
    [
        ("10", "3", False),
        ("10001", "3000", True),
        ("0", "0", False),
        ("10", "", False),
        ("1", "2", False),
    ],
)
def test_jsf_boundary(raw, exclude, passed):
    metric = review.jsf_metric(
        [
            dict(
                trade_date="2027-06-01",
                d_raw_signal_count=raw,
                d_excluded_by_jsf_restrict=exclude,
                jsf_ready_at_0815="True",
            )
        ]
    )
    assert metric["passed"] == passed


def test_calendar_hole_is_not_a_holiday(monkeypatch, tmp_path):
    monkeypatch.setattr(review, "calendar_days", lambda *a, **kw: ({"2026-12-09": "1"}, []))
    with pytest.raises(ValueError, match="2026-12-10"):
        review.market_sessions(tmp_path, SEED, date(2026, 12, 10), datetime.now(review.JST))


def test_four_csv_cli_compatible_with_first_export(tmp_path):
    (tmp_path / "config").mkdir()
    shutil.copyfile(
        Path(__file__).resolve().parents[1] / "config/plan-e-v1.json",
        tmp_path / "config/plan-e-v1.json",
    )
    book, folder = store.roots(tmp_path)
    with closing(store.connect(book, store.config(tmp_path))) as db:
        store.export_logs(db, folder)
    # A previously published four-CSV header is still readable.
    gate_file = folder / "fwd_daily_gate_log.csv"
    gate_file.write_text(
        ",".join(c for c in store.GATE if c not in {"v_quarter_sealed", "v_audit_row_count"})
        + "\n",
        encoding="utf8",
    )
    initial = {p.name: p.read_bytes() for p in folder.glob("*.csv")}
    r = review.run(tmp_path, now=datetime(2026, 12, 9, 8, 0, tzinfo=review.JST))
    assert r["step2"]["status"] == "WAITING" and r["step4"]["status"] == "NOT_DUE"
    assert json.loads(json.dumps(r, allow_nan=False))["step4"]["orders"]["avg_bp"] is None
    assert initial == {p.name: p.read_bytes() for p in folder.glob("*.csv")}
    with pytest.raises(ValueError, match="将来"):
        review.run(tmp_path, as_of="2027-06-01", now=datetime(2026, 12, 9, 12, tzinfo=review.JST))
    bad = folder / "fwd_order_execution_log.csv"
    bad.write_text("trade_date,trade_date\n", encoding="utf8")
    with pytest.raises(ValueError, match="列不足または重複"):
        review.load_logs(folder)


@pytest.mark.parametrize("match,expected", [(True, "True"), (False, "False")])
def test_export_proves_zero_security_cycle_only_for_referenced_quarter(tmp_path, match, expected):
    book, folder = store.roots(tmp_path)
    with closing(store.connect(book, dict(seed_date=SEED, capital=5000000))) as db:
        day, judge = "2027-03-01", "2027-02-26"
        q = dict(
            target=day,
            signal=judge,
            recorded_at=judge + "T22:01:00+09:00",
            v_ready=True,
            config_hash=store.CONFIG_HASH,
            v_audit=[],
        )
        d = dict(
            signal=judge,
            quarter_recorded_at=q["recorded_at"] if match else None,
            gate={"v_rebalance_day": True},
            config_hash=store.CONFIG_HASH,
            v_audit=[],
        )
        with db:
            db.execute("INSERT INTO quarters VALUES(?,?)", (day, store.encoded(q)))
            db.execute("INSERT INTO decisions VALUES(?,?)", (day, store.encoded(d)))
        store.export_logs(db, folder)
    (g,) = review.load_logs(folder)["gate"]
    assert (g["v_quarter_sealed"], g["v_audit_row_count"]) == (expected, "0" if match else "")


@pytest.mark.parametrize("reason", ["ONE_PRICE_LIMIT_UP", "CORPORATE_EXCLUSION", ""])
def test_v_attempt_skip_reason_requires_original_evidence(tmp_path, reason):
    book, out = store.roots(tmp_path)
    judge, day = "2027-02-26", "2027-03-01"
    v = {"code": "12340", "action": "NEW_BUY", "exec_date": day, "judge_date": judge, "exec_qty": 0}
    stamp = judge + "T22:01:00+09:00"
    quarter = dict(
        config_hash=store.CONFIG_HASH,
        recorded_at=stamp,
        v_ready=True,
        signal=judge,
        target=day,
        v_audit=[v],
    )
    dec = dict(
        config_hash=store.CONFIG_HASH,
        signal=judge,
        quarter_recorded_at=stamp,
        gate={"v_rebalance_day": True},
        v_audit=[v],
        prospective=True,
        halt_at_decision=False,
        ex_codes=["12340"] if reason == "CORPORATE_EXCLUSION" else [],
    )
    close = dict(
        orders=[],
        audit={},
        v_audit=[v],
        evidence=[{"strategy": "V", "code": "12340", "outcome": "limit_up_skip"}]
        if reason == "ONE_PRICE_LIMIT_UP"
        else [],
    )
    with closing(store.connect(book, {"seed_date": SEED, "capital": 5000000})) as db:
        with db:
            for table, record in (("quarters", quarter), ("decisions", dec), ("closes", close)):
                db.execute("INSERT INTO " + table + " VALUES(?,?)", (day, store.encoded(record)))
        store.export_logs(db, out)
    with (out / "fwd_v3_rebalance_log.csv").open(encoding="utf8", newline="") as f:
        (row,) = csv.DictReader(f)
    assert row["execution_skip_reason"] == reason
