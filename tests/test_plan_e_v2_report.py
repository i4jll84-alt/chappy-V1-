"""Confirmed Plan E v2 ledger accounting and report integration."""

import json
from datetime import datetime
from pathlib import Path

import pytest

from trading_system.research import forward_report_data as report
from trading_system.research.plan_e_v2 import report as e
from trading_system.research.plan_e_v2 import store

SEED = "2026-12-10"
DAY = "2026-12-11"
END = "2026-12-14"
NOW = datetime.fromisoformat(END + "T23:00:00+09:00")


def setup(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    source = Path(__file__).resolve().parents[1] / "config/plan-e-v2.json"
    (config / source.name).write_bytes(source.read_bytes())
    (config / "forward-plans.json").write_text(json.dumps(dict(plans=[])), encoding="utf8")
    cfg = store.config(tmp_path)
    db = store.connect(store.roots(tmp_path)[0], cfg)
    plan = e.selection(report._Reader(tmp_path, NOW), END)
    return db, cfg, plan


def order(day, strategy, side, price, name="72030"):
    return dict(
        trade_date=day,
        order_id=day + strategy + side + name,
        strategy=strategy,
        side=side,
        session_type="OPEN",
        code=name,
        limit_price=1300 if side == "BUY" else None,
        ref_price=price,
        board_quote_price=price,
        board_quote_qty=100,
        order_qty=100,
        filled_qty=100,
        fill_status="FILLED",
        exec_price=price,
        slip_bp=0,
        commission_yen=10 + price * 100 * 0.0005,
        event_at=day + "T09:00:00+09:00",
        known_at=day + "T09:00:01+09:00",
        paper_only=True,
    )


def save(db, day, previous, orders, positions, cash):
    decision = dict(
        target=day,
        signal=previous,
        config_hash=store.CONFIG_HASH,
        cutoff=day + "T08:15:00+09:00",
        recorded_at=day + "T08:15:01+09:00",
        prospective=True,
        d_orders=[],
        v_orders=[],
    )
    for fill in orders:
        if fill["side"] == "BUY":
            decision["d_orders" if fill["strategy"] == "D" else "v_orders"].append(
                dict(code=fill["code"], shares=100, limit_price=1300)
            )
    state = dict(
        last_mark=day,
        cash=cash,
        nav=cash + sum(p["shares"] * p["mark"] for p in positions),
        positions=positions,
        peak=5e6,
        halt_ref_peak=5e6,
        halt_active=False,
        risk_state="NORMAL",
    )
    evidence = [
        dict(
            kind="observed_board_and_estimated_fill",
            **{k: o[k] for k in ("code", "strategy", "side", "event_at", "known_at")},
            estimated_fill_price=o["exec_price"],
            estimated_fill_qty=100,
        )
        for o in orders
    ]
    close = dict(
        config_hash=store.CONFIG_HASH,
        orders=orders,
        state=state,
        recorded_at=day + "T22:00:00+09:00",
        evidence=evidence,
        refs=[],
        audit=dict(valuation_status="CONFIRMED", cash_recon_diff_yen=0, ending_equity=state["nav"]),
    )
    db.execute("INSERT INTO decisions VALUES(?,?)", (day, store.encoded(decision)))
    db.execute("INSERT INTO closes VALUES(?,?)", (day, store.encoded(close)))
    store.write_state(db, state)
    db.commit()
    return close


def populated(tmp_path):
    db, cfg, plan = setup(tmp_path)
    held = [
        dict(
            strategy=k,
            code="72030",
            shares=100,
            entry_price=1000,
            entry_fee=60,
            entry_date=DAY,
            mark=1100,
        )
        for k in ("D", "V")
    ]
    first = save(db, DAY, SEED, [order(DAY, k, "BUY", 1000) for k in ("D", "V")], held, 4799880)
    remaining = [dict(held[1], mark=900)]
    last = save(db, END, DAY, [order(END, "D", "SELL", 1200)], remaining, 4919810)
    return db, cfg, plan, first, last


def test_account_realized_uses_closed_nets_once_and_d_v_lots_are_independent(tmp_path):
    db, _, plan, _, _ = populated(tmp_path)
    db.close()
    state, closed, fees, _ = e.account(report._Reader(tmp_path, NOW), plan, END, [DAY, END])
    assert state["realized"] == 19870
    assert state["unrealized"] == -10060
    assert state["nav"] == 5009810
    assert len(closed) == 1 and closed[0]["strategy"] == "D"
    assert closed[0]["fees"] == 130
    assert sum(f["fee"] for f in fees) == 190
    assert state["positions"][0]["strategy"] == "V"


def test_holdings_check_official_prices_and_include_entry_cost(tmp_path):
    db, _, plan, _, _ = populated(tmp_path)
    db.close()
    state, *_ = e.account(report._Reader(tmp_path, NOW), plan, END, [DAY, END])
    price = {"72030": dict(Date=END, C=900)}
    rows = e.holdings(state, price, {"72030": dict(CoName="トヨタ")}, END)
    assert rows[0]["cost"] == 100060 and rows[0]["unrealized_jpy"] == -10060
    price["72030"]["C"] = 901
    with pytest.raises(report.ReportInputError, match="official and saved"):
        e.holdings(state, price, {}, END)


@pytest.mark.parametrize(
    "fault",
    [
        "future_close",
        "future_fill",
        "missing_proof",
        "wrong_cash",
        "wrong_fee",
        "wrong_basis",
        "wrong_config",
        "missing_decision",
    ],
)
def test_unverified_ledger_never_becomes_zero_pnl(tmp_path, fault):
    db, _, plan, _, close = populated(tmp_path)
    if fault == "future_close":
        close["recorded_at"] = "2026-12-15T01:00:00+09:00"
    if fault == "future_fill":
        close["orders"][0]["known_at"] = "2026-12-15T01:00:00+09:00"
    if fault == "missing_proof":
        close["evidence"] = []
    if fault == "wrong_cash":
        close["state"]["cash"] += 1
    if fault == "wrong_fee":
        close["orders"][0]["commission_yen"] += 1
    if fault == "wrong_basis":
        close["state"]["positions"][0]["entry_price"] += 1
    if fault == "wrong_config":
        close["config_hash"] = "bad"
    if fault == "missing_decision":
        db.execute("DELETE FROM decisions WHERE day=?", (END,))
    db.execute("UPDATE closes SET body=? WHERE day=?", (store.encoded(close), END))
    db.commit()
    db.close()
    with pytest.raises((report.ReportInputError, ValueError)):
        e.account(report._Reader(tmp_path, NOW), plan, END, [DAY, END])


def test_missing_session_is_unavailable(tmp_path):
    db, _, plan, _, _ = populated(tmp_path)
    db.execute("DELETE FROM closes WHERE day=?", (DAY,))
    db.commit()
    db.close()
    with pytest.raises(report.ReportInputError, match="missing or extra"):
        e.account(report._Reader(tmp_path, NOW), plan, END, [DAY, END])


def packet_inputs(monkeypatch):
    monkeypatch.setattr(
        report, "_calendar", lambda *a: ([SEED, DAY, END, "2026-12-15"], "2026-12-15")
    )
    monkeypatch.setattr(report, "_topix", lambda *a: {SEED: 100, DAY: 102, END: 101})
    monkeypatch.setattr(
        report, "dated_inputs", lambda *a: ({"72030": [dict(Date=END, C=900)]}, {}, [])
    )


def test_packet_with_all_old_accounts_retired_uses_e_and_hashes_ledger(monkeypatch, tmp_path):
    db, _, _, _, _ = populated(tmp_path)
    db.close()
    packet_inputs(monkeypatch)
    packet = report.build_report_packet(tmp_path, END, now=NOW)
    assert packet["active_plan_ids"] == ["E"]
    row = packet["plans"]["E"]
    assert row["history_status"] == "complete" and row["status"] == "partial"
    assert row["next_plan_status"] == "unavailable"
    assert row["realized_jpy"] == 19870 and row["unrealized_jpy"] == -10060
    assert row["realized_curve"][-1]["equity"] == 5019870
    assert row["periods"]["inception"]["trade_count"] == 1
    paths = {p["path"] for p in packet["input_manifest"]}
    assert "data/plan-forward/accounts/E_v2/ledger.sqlite" in paths
    assert "config/plan-e-v2.json" in paths
    assert packet["dataset_sha256"] == report.logical_hash(
        {k: v for k, v in packet.items() if k not in ("generated_at", "dataset_sha256")}
    )


def test_missing_close_packet_has_no_performance_numbers(monkeypatch, tmp_path):
    db, _, _, _, _ = populated(tmp_path)
    db.execute("DELETE FROM closes WHERE day=?", (END,))
    db.commit()
    db.close()
    packet_inputs(monkeypatch)
    row = report.build_report_packet(tmp_path, END, now=NOW)["plans"]["E"]
    assert row["status"] == "unavailable"
    assert "realized_jpy" not in row and "periods" not in row


def test_selection_preserves_legacy_without_config_or_before_seed(tmp_path):
    reader = report._Reader(tmp_path, NOW)
    assert e.selection(reader, END) is None
    db, _, _ = setup(tmp_path)
    db.close()
    assert e.selection(reader, "2026-12-09") is None
    assert e.selection(reader, SEED)["capital"] == 5000000


def test_seed_is_confirmed_empty_baseline_without_claiming_next_decision(monkeypatch, tmp_path):
    db, _, _ = setup(tmp_path)
    db.close()
    monkeypatch.setattr(report, "_calendar", lambda *a: ([SEED, DAY], DAY))
    monkeypatch.setattr(report, "_topix", lambda *a: {SEED: 100})
    monkeypatch.setattr(report, "dated_inputs", lambda *a: ({}, {}, []))
    packet = report.build_report_packet(tmp_path, SEED, now=NOW)
    row = packet["plans"]["E"]
    assert row["history_status"] == "complete" and row["realized_jpy"] == 0
    assert row["cash"] == 5000000 and row["holdings"] == []
    assert row["next_plan_status"] == "unavailable"


def test_next_decision_rejects_future_receipt(tmp_path):
    db, _, plan, _, _ = populated(tmp_path)
    next_day = "2026-12-15"
    value = dict(
        target=next_day,
        signal=END,
        config_hash=store.CONFIG_HASH,
        prospective=True,
        recorded_at=next_day + "T08:15:01+09:00",
        cutoff=next_day + "T08:15:00+09:00",
        d_orders=[],
        v_orders=[],
    )
    db.execute("INSERT INTO decisions VALUES(?,?)", (next_day, store.encoded(value)))
    db.commit()
    db.close()
    with pytest.raises(report.ReportInputError, match="unavailable"):
        e.planned(report._Reader(tmp_path, NOW), plan, dict(last_mark=END), next_day, {})


def test_daily_pdf_accepts_e_only_registry(monkeypatch, tmp_path):
    from trading_system.research import forward_reports

    db, _, _ = setup(tmp_path)
    db.close()
    monkeypatch.setattr(report, "_calendar", lambda *a: ([SEED, DAY], DAY))
    monkeypatch.setattr(report, "_topix", lambda *a: {SEED: 100})
    monkeypatch.setattr(report, "dated_inputs", lambda *a: ({}, {}, []))
    packet = report.build_report_packet(tmp_path, SEED, now=NOW)
    assert packet["plans"]["E"]["paper_monitor"]["theory_slip_bp"] is None
    packet["report_periods"] = ["day"]
    src = tmp_path / "packet.json"
    src.write_text(json.dumps(packet, ensure_ascii=False), "utf-8")
    output = tmp_path / "pdf"
    got = forward_reports.render(src, output, {})
    assert set(got["reports"]) == {"day"}
    pdf = forward_reports.PdfReader(got["reports"]["day"]["path"])
    pages = [page.extract_text() for page in pdf.pages]
    assert any("現物純資産" in page and "口座DD" in page for page in pages)
