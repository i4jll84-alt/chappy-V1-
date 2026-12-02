"""Shared margin report integration: ledger chain, accounting and seven-plan mapping."""

import json
from datetime import datetime

import pytest

from trading_system.research import forward_report_data as report
from trading_system.research import shared_c_execution as execution
from trading_system.research.shared_c_orders import VERSION

START, FIRST, ASOF, NEXT = "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07"
NOW = datetime.fromisoformat(ASOF + "T23:00:00+09:00")
LEGACY = ("B", "C500", "C500M", "B_SL20", "C500_SL10", "C500M_SL10")


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def read(path):
    return json.loads(path.read_bytes())


def order(strategy):
    return dict(
        code="72030",
        strategy=strategy,
        sector33="A",
        shares=100,
        limit_price=1050,
        reserve_amount=105000 + execution.fee(105000),
        signal_atr14=20.0,
    )


def decision(previous, target, picks=()):
    return dict(
        strategy=VERSION,
        signal=previous["account"]["last_mark"],
        signal_date=previous["account"]["last_mark"],
        target=target,
        status="ready",
        recorded_at=target + "T08:00:00+09:00",
        cutoff=target + "T07:59:00+09:00",
        decision_origin="08:15_paper",
        previous_sha256=report.logical_hash(previous),
        picks=list(picks),
        d_orders=[p for p in picks if p["strategy"] == "D5-2"],
        b_orders=[p for p in picks if p["strategy"] == "B1-A"],
        topix_ok=True,
        ex_codes=[],
    )


@pytest.fixture
def shared_book(tmp_path, monkeypatch):
    plan = dict(
        id="C_SHARED",
        stage="active",
        adapter="shared_c_forward",
        version=VERSION,
        start=START,
        capital=5000000,
        display_name="C（共通信用・1.4倍）",
    )
    book = tmp_path / "data/plan-forward/accounts/C_SHARED"
    previous = dict(
        strategy=VERSION,
        initial_capital=5000000,
        account=dict(last_mark=START, cash=5000000.0, nav=5000000.0, positions=[]),
    )
    write(book / "initial.json", previous)
    monkeypatch.setattr(execution.rss, "quote_policy", lambda _: "observed_non_special")
    for day, opening, closing, picks in (
        (FIRST, 1000, 1010, [order("D5-2"), order("B1-A")]),
        (ASOF, 1020, 1030, []),
    ):
        at = datetime.fromisoformat(day + "T09:00:00+09:00")
        board = dict(
            OpeningPrice=opening,
            OpeningPriceTime=at.isoformat(),
            _rss_non_special=True,
            Buy1=dict(Price=opening - 1, Qty=1000, Time=at.isoformat()),
            Sell1=dict(Price=opening, Qty=1000, Time=at.isoformat()),
        )
        monkeypatch.setattr(
            execution.rss,
            "snapshots",
            lambda *a, **kw: [(at, board, dict(sample_id=1, known_at=at.isoformat()))],
        )
        doc = decision(previous, day, picks)
        account, fills, evidence = execution.settle(
            tmp_path,
            doc,
            previous["account"],
            [
                dict(
                    Code="72030",
                    Open=opening,
                    High=closing + 10,
                    Low=opening - 5,
                    Close=closing,
                    SMA5=1000,
                    ATR14=20,
                    Factor=1.0,
                )
            ],
        )
        close = dict(
            strategy=VERSION,
            target=day,
            recorded_at=day + "T17:00:00+09:00",
            previous_sha256=report.logical_hash(previous),
            decision_sha256=report.logical_hash(doc),
            preopen_stop_sha256=None,
            account=account,
            trades=fills,
            evidence=evidence,
            refs=[],
        )
        write(book / "sessions" / day / "decision.json", doc)
        write(book / "sessions" / day / "close.json", close)
        previous = close
    write(
        book / "sessions" / NEXT / "decision.json",
        decision(previous, NEXT, [order("D5-2"), order("B1-A")]),
    )
    return tmp_path, book, plan, previous


def loaded(shared_book):
    root, _, plan, _ = shared_book
    return report._shared_account(report._Reader(root, NOW), plan, ASOF, [FIRST, ASOF])


def test_shared_margin_cash_nav_costs_and_same_code_lots(shared_book):
    state, trades, fees, _ = loaded(shared_book)
    _, _, _, latest = shared_book
    assert state["cash"] == latest["account"]["cash"]
    assert len(trades) == 1 and trades[0]["strategy"] == "D5-2"
    assert trades[0]["interest"] == 7
    assert state["nav"] == pytest.approx(state["cash"] + 2900)
    assert state["cash"] == pytest.approx(5000000 + trades[0]["net"] - 60.05)
    assert sum(f["fee"] for f in fees) == pytest.approx(181)
    assert state["positions"][0]["strategy"] == "B1-A"
    holding = report._holdings(state, shared_book[2], {"72030": dict(Date=ASOF, C=1030)}, {}, ASOF)[
        0
    ]
    assert holding["unrealized_jpy"] == pytest.approx(2900)
    assert holding["entry_fee"] == pytest.approx(60.05)
    assert holding["strategy"] == "B1-A"


def test_shared_same_code_remains_two_distinct_strategy_holdings(shared_book):
    root, _, plan, _ = shared_book
    state, _, _, _ = report._shared_account(report._Reader(root, NOW), plan, FIRST, [FIRST])
    holdings = report._holdings(state, plan, {"72030": dict(Date=FIRST, C=1010)}, {}, FIRST)
    assert {h["strategy"] for h in holdings} == {"D5-2", "B1-A"}
    assert len(holdings) == 2
    assert sum(h["unrealized_jpy"] for h in holdings) == pytest.approx(1900)


@pytest.mark.parametrize("change", ["chain", "decision", "cash", "nav", "interest", "proof"])
def test_shared_corrupt_ledger_is_unavailable(shared_book, change):
    _, book, _, _ = shared_book
    path = book / "sessions" / ASOF / "close.json"
    close = read(path)
    if change == "chain":
        close["previous_sha256"] = "bad"
    elif change == "decision":
        close["decision_sha256"] = "bad"
    elif change in {"cash", "nav"}:
        close["account"][change] += 100
    elif change == "interest":
        close["trades"][0]["interest"] = 0
    else:
        close["evidence"] = []
    write(path, close)
    with pytest.raises(report.ReportInputError):
        loaded(shared_book)


def test_shared_next_picks_distinguish_d_and_b_holdings(shared_book):
    state, _, _, _ = loaded(shared_book)
    root, _, plan, _ = shared_book
    rows, _, _ = report._planned(
        report._Reader(root, datetime.fromisoformat(NEXT + "T08:30:00+09:00")),
        plan,
        state,
        NEXT,
        {},
    )
    assert [(p["strategy"], p["status"]) for p in rows] == [
        ("D5-2", "conditional"),
        ("B1-A", "skip_already_held"),
    ]


def packet_fixture(shared_book, monkeypatch):
    root, book, plan, _ = shared_book
    plans = [
        dict(
            id=key,
            stage="active",
            start=START,
            capital=5000000,
            adapter="plan_b_v21" if key in {"B", "B_SL20"} else "plan_c500",
            version="existing",
            display_name=key,
        )
        for key in LEGACY
    ]
    plans += [dict(id=key, stage="retired") for key in ("A", "A9", "A10")]
    plans.insert(0, plan)
    write(root / "config/forward-plans.json", dict(plans=plans))
    days = [START, FIRST, ASOF]
    monkeypatch.setattr(report, "_calendar", lambda *a: (days, NEXT))
    monkeypatch.setattr(report, "_topix", lambda *a: dict.fromkeys(days, 100))
    monkeypatch.setattr(
        report, "dated_inputs", lambda *a: ({"72030": [dict(Date=ASOF, C=1030)]}, {}, [])
    )
    monkeypatch.setattr(
        report,
        "_v21_account",
        lambda *a: (
            dict(cash=5000000, nav=5000000, realized=0, unrealized=0, positions={}, last_mark=ASOF),
            [],
            [],
            [],
        ),
    )
    return root, book


def test_shared_added_registry_preserves_six_existing_accounts_and_metrics(
    shared_book, monkeypatch
):
    root, _ = packet_fixture(shared_book, monkeypatch)
    packet = report.build_report_packet(root, ASOF, now=NOW)
    write(root / "shared_report_preview.json", packet)
    assert packet["active_plan_ids"] == [*LEGACY, "C_SHARED"]
    shared = packet["plans"]["C_SHARED"]
    assert shared["history_status"] == "complete"
    assert shared["next_plan_status"] == "unavailable"  # future record unavailable at this time
    assert shared["nav"] == pytest.approx(shared["cash"] + shared["unrealized_jpy"])
    metric = shared["periods"]["inception"]
    assert metric["interest_jpy"] == 7
    assert metric["commission_fees_jpy"] == pytest.approx(181)
    assert metric["fees"] == pytest.approx(188)
    assert metric["end_equity"] == pytest.approx(5000000 + shared["realized_jpy"])
    for key in LEGACY:
        assert packet["plans"][key]["history_status"] == "complete"
        assert packet["plans"][key]["periods"]["inception"]["return_pct"] == 0
    assert any(
        r["path"].endswith("C_SHARED/sessions/2026-12-04/close.json")
        for r in packet["input_manifest"]
    )


def test_shared_missing_morning_decision_preserves_history_and_marks_unconfirmed(
    shared_book, monkeypatch
):
    root, book = packet_fixture(shared_book, monkeypatch)
    (book / "sessions" / NEXT / "decision.json").unlink()
    row = report.build_report_packet(root, ASOF, now=NOW)["plans"]["C_SHARED"]
    assert row["status"] == "partial" and row["history_status"] == "complete"
    assert row["next_plan_status"] == "unavailable"
    assert row["planned_buys"] == []
    assert "未確定" in row["no_buy_reason"]


def test_shared_board_review_is_visible_without_fake_zero_performance(shared_book, monkeypatch):
    root, book = packet_fixture(shared_book, monkeypatch)
    folder = book / "sessions" / ASOF
    (folder / "close.json").unlink()
    doc = read(folder / "decision.json")
    write(
        folder / "board-review.json",
        dict(
            target=ASOF,
            recorded_at=ASOF + "T17:00:00+09:00",
            decision_sha256=report.logical_hash(doc),
            reason="missing closing receipt",
            evidence=[],
        ),
    )
    row = report.build_report_packet(root, ASOF, now=NOW)["plans"]["C_SHARED"]
    assert row["status"] == "unavailable"
    assert "periods" not in row
    assert "unresolved_board_evidence" in row


def test_shared_next_decision_chain_and_0815_deadline_are_verified(shared_book):
    root, book, plan, _ = shared_book
    state, _, _, _ = loaded(shared_book)
    reader = report._Reader(root, datetime.fromisoformat(NEXT + "T08:30:00+09:00"))
    path = book / "sessions" / NEXT / "decision.json"
    original = read(path)
    for change in (dict(previous_sha256="bad"), dict(recorded_at=NEXT + "T08:16:00+09:00")):
        write(path, dict(original, **change))
        with pytest.raises(report.ReportInputError):
            report._planned(reader, plan, state, NEXT, {})
        reader.manifest.clear()
