import csv
import hashlib
import json
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest
from test_plan_e_v3_report_replay import quote

from trading_system.research import forward_report_data, shared_c_inputs
from trading_system.research.plan_e_v2 import forward as common
from trading_system.research.plan_e_v3 import execution as hybrid
from trading_system.research.plan_e_v3_cap980 import (
    CONFIG_FILE,
    DISPLAY_NAME,
    active,
    execution,
    inputs,
    report,
    store,
)


@pytest.fixture
def project(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / CONFIG_FILE).write_bytes(
        (Path(__file__).resolve().parents[1] / "config" / CONFIG_FILE).read_bytes()
    )
    return tmp_path


def test_seed_status_and_separate_ledger(project):
    cfg = store.config(project)
    book, out = store.roots(project)
    with closing(store.connect(book, cfg)) as db:
        seed = store.get_state(db)
        assert seed["hwm_equity"] == 5_000_000 and seed["cumulative_withdrawn"] == 0
        common.dump(book / "state.json", dict(seed, config_hash=store.CONFIG_HASH))
        common.dump(book / "batch-status.json", dict(status="waiting_0815"))
        store.export_logs(db, out, cfg)
    row = active.status(project)
    assert (
        row["display_name"] == DISPLAY_NAME
        and row["usable_cash"] == row["total_wealth"] == 5_000_000
    )
    assert not (book.parent / "E_v3" / "ledger.sqlite").exists()
    assert (out / "capital_annual.csv").read_text(encoding="utf-8-sig").count("\n") == 1


def test_quarter_ranking_and_cash_shortfall(project):
    cfg = store.config(project)
    state = dict(
        cash=0,
        locked_withdrawal_cash=300_000,
        positions=[
            dict(code=c, strategy="V", shares=1000, mark=p)
            for c, p in [("10010", 7550), ("20020", 450)]
        ],
    )
    quarter = dict(
        v_ready=True,
        v_orders=[{"code": "30030"}],
        v_sell=[],
        v_ranked_codes=["10010", "20020", "30030"],
        v_audit=[dict(code="20020", action="KEEP"), dict(code="30030", action="NEW_BUY")],
    )
    q = inputs.funding_plan(quarter, state, cfg, "2027-02-26", "2027-03-01")
    assert q["withdrawal_plan"]["forced_sell"] == ["20020"] and q["v_sell"] == ["20020"]
    assert q["withdrawal_plan"]["projected_cash"] == 427500
    assert q["withdrawal_plan"]["keep_by_rank"] == ["10010"] and q["v_orders"] == []
    assert q["v_audit"][1]["action"] == "SKIP_WITHDRAWAL"


def test_missing_calendar_day_cannot_be_assumed_holiday(project, monkeypatch):
    flags = {"2027-02-26": "1", "2027-03-01": "1", "2027-03-02": "1", "2027-03-03": "1"}
    monkeypatch.setattr(store, "calendar_days", lambda *args: (flags, []))
    with pytest.raises(ValueError, match="gap"):
        store.close_flows(project, "2027-02-26", None, {}, {})


def test_report_replays_transfer_and_empty_sessions(project, monkeypatch):
    real = store.config(project)
    cfg = dict(real, seed_date="2027-02-25")
    monkeypatch.setattr(store, "config", lambda _: cfg)
    dates = ["2027-02-26", "2027-03-01", "2027-03-02", "2027-03-03"]
    all_dates = pd.date_range("2027-02-25", "2027-03-10")
    flags = {s.date().isoformat(): ("1" if s.weekday() < 5 else "0") for s in all_dates}
    archive = project / "data/jquants/history"
    archive.mkdir(parents=True)
    parquet = archive / "calendar.parquet"
    pd.DataFrame(list(flags.items()), columns=["Date", "HolDiv"]).to_parquet(parquet)
    ref = dict(
        endpoint="/markets/calendar",
        path=parquet.name,
        sha256=hashlib.sha256(parquet.read_bytes()).hexdigest(),
        available_at="2027-02-24T12:00:00+09:00",
    )
    monkeypatch.setattr(store, "calendar_days", lambda *args: (flags, [ref]))
    monkeypatch.setattr(hybrid.shared.rss, "quote_policy", lambda _: cfg["board_quote_policy"])
    monkeypatch.setattr(
        hybrid.shared.rss,
        "snapshots",
        lambda _, day, code, **kw: [
            quote(day, 1000, 999, 1000) if day == dates[0] else quote(day, 1500, 1500, 1501)
        ],
    )

    def bars(project, day, now, tracked):
        return pd.DataFrame(
            [
                dict(
                    Code="72030",
                    Open=1000 if day == dates[0] else 1500,
                    Low=1000,
                    Close=1500,
                    Factor=1,
                )
            ]
        )

    monkeypatch.setattr(shared_c_inputs, "close_frame", bars)
    book, out = store.roots(project)
    with closing(store.connect(book, cfg)) as db:
        for day in dates:
            old = store.get_state(db)
            dec = dict(
                signal=old["last_mark"],
                target=day,
                v_orders=[dict(code="72030", limit_price=1010)] if day == dates[0] else [],
                d_orders=[],
                v_sell=["72030"] if day == dates[1] else [],
                v_audit=[],
                gate={},
                prospective=True,
                d_capital=2_000_000,
                v_capital=1_520_000,
                config_hash=store.CONFIG_HASH,
                cutoff=day + "T08:15:00+09:00",
                recorded_at=day + "T08:15:01+09:00",
            )
            with db:
                db.execute("INSERT INTO decisions VALUES(?,?)", (day, store.encoded(dec)))
            now = datetime.fromisoformat(day + "T22:00:00+09:00")
            assert common.close_day(
                project, db, dec, old, now, cfg, journal=store, executor=execution
            ), db.execute("select * from reviews").fetchall()
            state = store.get_state(db)
            if day != dates[-1]:
                assert (
                    state["cumulative_withdrawn"] == 0 and state["locked_withdrawal_cash"] == 12485
                )
        assert state["cumulative_withdrawn"] == 12485 and state["locked_withdrawal_cash"] == 0
        selection = report.selection(forward_report_data._Reader(project, now), day)
        reader = forward_report_data._Reader(project, now)
        read, trades, _, _ = report.account(reader, selection, day, dates)
        assert len(trades) == 1
        assert read["total_wealth"] == pytest.approx(5_049_855)
        assert read["nav"] == pytest.approx(read["total_wealth"] - 12485)
        store.export_logs(db, out, cfg)
        with (out / "capital_transfers.csv").open(encoding="utf-8-sig") as f:
            (transfer,) = list(csv.DictReader(f))
        assert transfer["eligible_date"] == dates[-1] and float(transfer["amount"]) == 12485
        close = json.loads(db.execute("select body from closes where day=?", (day,)).fetchone()[0])
        # A plausible extra market day in a saved audit still has to match the source calendar.
        correct_calendar = list(close["audit"]["settlement_calendar"])
        close["audit"]["settlement_calendar"].append("2027-03-13")
        with db:
            db.execute("update closes set body=? where day=?", (store.encoded(close), day))
        with pytest.raises(ValueError, match="cap980_report_audit_mismatch"):
            report.account(forward_report_data._Reader(project, now), selection, day, dates)
        close["audit"]["settlement_calendar"] = correct_calendar
        close["audit"]["actual_withdraw"] += 100
        with db:
            db.execute("update closes set body=? where day=?", (store.encoded(close), day))
        with pytest.raises(ValueError, match="cap980_report_audit_mismatch"):
            report.account(forward_report_data._Reader(project, now), selection, day, dates)
