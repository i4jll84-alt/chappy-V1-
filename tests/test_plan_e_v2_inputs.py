"""Independent Plan E v2 coverage, quarter budget and retention tests."""

import copy
import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from trading_system.research import plan_e_inputs as frozen
from trading_system.research.plan_e_v2 import forward as daily
from trading_system.research.plan_e_v2 import inputs as e

SIGNAL = "2026-11-30"
PREVIOUS = "2026-11-27"
TARGET = "2026-12-01"
CUTOFF = datetime.fromisoformat(TARGET + "T08:15:00+09:00")
CFG = dict(
    min_close=300,
    min_turnover=1e8,
    min_avg20=5e8,
    lot=100,
    fee_rate=0.0005,
    fee_fixed=10,
    d_weight=0.4,
    v_weight=0.6,
    d=dict(
        rsi_max=15,
        volume_mult=1.5,
        atr_ratio_min=0.025,
        headwind_factor=0.5,
        limit_mult=1.01,
        position_cap=800000,
        risk_cap=55000,
        stop_atr=2,
    ),
    v=dict(
        slots=15,
        months=(2, 5, 8, 11),
        limit_mult=1.03,
        pbr_min=0.1,
        pbr_max=1.5,
        div_min=0.03,
        div_max=0.15,
        headwind_factor=0.5,
    ),
)


def state(positions=()):
    return dict(nav=5e6, cash=5e6, positions=list(positions))


def position(code, shares=100, mark=999999):
    return dict(strategy="V", code=code, shares=shares, mark=mark)


def market(codes=("72030",)):
    return pd.DataFrame(
        [
            dict(
                Code=c,
                IsEligible=True,
                Close=1000.0,
                Open=990.0,
                ATR14=30.0,
                Turnover=1e9,
                Avg_Turnover20=1e9,
                SMA200=900.0,
                RSI5=10.0,
                Prev_Close=990.0,
                Prev_BB_Lower2=995.0,
                Volume=1e6,
                Prev_Avg_Vol5=1e6,
            )
            for c in codes
        ]
    )


def values(codes=("72030",)):
    frame = market(codes)
    frame["bps"], frame["op"], frame["eps"] = 2000.0, 1e9, 100.0
    frame["pbr"], frame["div_yield"], frame["disclosure_cutoff_ok"] = 0.5, 0.08, True
    return frame


def credit(codes=("72030",)):
    return pd.DataFrame(
        [dict(Code=c, MarginLoan=100.0, StockLoan=20.0, Restriction="") for c in codes]
    )


def bars(codes):
    return pd.DataFrame(
        [dict(Date=day, Code=code, C=1000.0) for day in (PREVIOUS, SIGNAL) for code in codes]
    )


def prepare_fixture(monkeypatch, *, off=False, size=500):
    codes = ["72030", *[f"{i:04}0" for i in range(1000, 1000 + size - 1)]]
    dates = pd.bdate_range(end=SIGNAL, periods=200).strftime("%Y-%m-%d").tolist()
    source = SimpleNamespace(calendar=lambda first, last: [first, last], evidence=lambda: [])
    monkeypatch.setattr(
        e.shared, "_market", lambda *a: (source, dates, bars(codes), pd.DataFrame(dict(Code=codes)))
    )
    monkeypatch.setattr(e.shared, "_features", lambda *a: market(codes))
    monkeypatch.setattr(e.shared, "_public", lambda *a: (set(), set()))
    monkeypatch.setattr(e.shared, "_credit", lambda *a: (credit(codes), credit(codes)))
    monkeypatch.setattr(e, "_corporate", lambda *a: ([], set(), "no_timely_manifest"))
    monkeypatch.setattr(e, "_topix", lambda *a: (800.0 if off else 1000.0, 900.0, off))
    monkeypatch.setattr(e, "_v_universe", lambda *a: market())
    monkeypatch.setattr(
        e,
        "_financials",
        lambda *a: pd.DataFrame([dict(Code="72030", DocType="FinancialStatements", DiscNo="01")]),
    )
    monkeypatch.setattr(e, "_splits", lambda *a: pd.DataFrame())
    monkeypatch.setattr(e, "_value_features", lambda *a: values())
    return codes


def test_frozen_readers_reused_but_decision_preparation_is_independent():
    assert e._financials is frozen._financials
    assert e._d_screen is frozen._d_screen
    assert e._corporate is frozen._corporate
    assert e._prepare is not frozen._prepare
    assert e._v_decision is not frozen._v_decision


def test_normal_v_decision_matches_frozen_including_ranking_unit_skip_and_audits():
    frame = values(("72030", "67580", "83060"))
    frame.loc[frame.Code.eq("83060"), ["Close", "div_yield"]] = [1e5, 0.10]
    frame.loc[frame.Code.eq("72030"), "op"] = -1
    held = state([position("83060"), position("99840")])
    full, old_full = [], []
    args = (frame, held, CFG, SIGNAL, TARGET, 3e6, False)
    assert e._v_decision(*args, full) == frozen._v_decision(*args, old_full)
    assert full == old_full


def test_headwind_retains_whole_positions_in_yield_turnover_code_order():
    frame = values(("30000", "20000", "10000", "40000", "50000"))
    frame.loc[frame.Code.eq("30000"), "div_yield"] = 0.09
    frame.loc[frame.Code.eq("20000"), "Turnover"] = 2e9
    held = state([position(c, 600) for c in frame.Code])
    # 1.5m budget: ranked 30000, 20000 fit; 10000/40000/50000 do not.
    original = copy.deepcopy(held)
    _, audit, sell, ranks = e._v_decision(frame, held, CFG, SIGNAL, TARGET, 1.5e6, True)
    assert sell == ["10000", "40000", "50000"]
    assert ranks == ["30000", "20000"]
    actions = {r["code"]: r["action"] for r in audit}
    assert actions == {
        "30000": "KEEP",
        "20000": "KEEP",
        "10000": "HEADWIND_SELL",
        "40000": "HEADWIND_SELL",
        "50000": "HEADWIND_SELL",
    }
    assert held == original  # marks cannot silently become signal prices.
    assert all(r["target_alloc_yen"] == 100000 for r in audit)
    assert all(r["disclosure_cutoff_ok"] for r in audit)


def test_headwind_can_skip_large_holding_and_keep_smaller_lower_rank():
    frame = values(("10000", "20000", "30000"))
    held = state([position("10000", 1600), position("20000", 1500), position("30000", 100)])
    _, audit, sell, _ = e._v_decision(frame, held, CFG, SIGNAL, TARGET, 1.5e6, True)
    assert sell == ["10000", "30000"]
    assert next(r for r in audit if r["code"] == "20000")["action"] == "KEEP"


def test_headwind_keeps_ordinary_candidate_conditions_and_new_entry_exclusions():
    frame = values(("10000", "20000", "30000"))
    frame.loc[frame.Code.eq("10000"), "op"] = -1
    full = []
    orders, audit, sell, _ = e._v_decision(
        frame,
        state([position("10000")]),
        CFG,
        SIGNAL,
        TARGET,
        3e6,
        True,
        full,
        new_exclusions={"20000"},
    )
    assert sell == ["10000"]
    assert orders == [dict(code="30000", limit_price=1030)]
    assert next(r for r in audit if r["code"] == "10000")["action"] == "DROP_SELL"
    assert (
        next(r for r in full if r["code"] == "20000")["action"]
        == "corporate_action_new_entry_excluded"
    )


def test_headwind_continuing_corporate_exclusion_does_not_force_exit():
    _, audit, sell, _ = e._v_decision(
        values(),
        state([position("72030")]),
        CFG,
        SIGNAL,
        TARGET,
        1.5e6,
        True,
        new_exclusions={"72030"},
    )
    assert sell == [] and audit[0]["action"] == "KEEP"


def test_headwind_new_unit_budget_is_half_capital_divided_by_fifteen():
    orders, audit, _, _ = e._v_decision(values(), state(), CFG, SIGNAL, TARGET, 1.5e6, True)
    assert orders == [] and audit[0]["action"] == "SKIPPED_UNIT"
    assert audit[0]["target_alloc_yen"] == 100000
    f = values(tuple(f"{i:04}0" for i in range(1000, 1017)))
    orders, _, _, _ = e._v_decision(f, state(), CFG, SIGNAL, TARGET, 3e6, True)
    assert len(orders) == 15


@pytest.mark.parametrize("shares", [np.nan, -100, 100.5])
def test_headwind_invalid_holding_cannot_be_guessed(shares):
    with pytest.raises(ValueError, match="holding_value_invalid"):
        e._v_decision(
            values(), state([position("72030", shares)]), CFG, SIGNAL, TARGET, 1.5e6, True
        )


@pytest.mark.parametrize("off,capital", [(False, 3e6), (True, 1.5e6)])
def test_preparation_uses_d40_v60_and_quarter_headwind_capital(monkeypatch, tmp_path, off, capital):
    prepare_fixture(monkeypatch, off=off)
    out = e.prepare(tmp_path, SIGNAL, TARGET, CUTOFF, state(), CFG)
    assert out["v_ready"] and out["d_ready"]
    assert out["v_capital"] == capital
    assert out["v_audit"][0]["target_alloc_yen"] == capital / 15
    assert out["gate"]["jsf_matched_count"] == 500
    assert len(out["d_orders"]) == 500


@pytest.mark.parametrize("off", [False, True])
def test_missing_or_insufficient_jsf_only_stops_d_and_preserves_v_exit(monkeypatch, tmp_path, off):
    prepare_fixture(monkeypatch, off=off, size=499)
    monkeypatch.setattr(e, "_value_features", lambda *a: values().assign(op=-1))
    out = e.prepare(tmp_path, SIGNAL, TARGET, CUTOFF, state([position("72030")]), CFG)
    assert not out["d_ready"] and not out["d_orders"]
    assert out["gate"]["jsf_ready_at_0815"] is False
    assert out["gate"]["jsf_matched_count"] == 499
    assert out["v_ready"] and out["v_sell"] == ["72030"]
    assert "insufficient_jsf_join" in out["errors"][0]["reason"]


def test_both_jsf_dates_use_own_dated_positive_close_and_finite_balance():
    codes = [f"{i:04}0" for i in range(1000, 1500)]
    prices = bars(codes)
    prices.loc[prices.Date.eq(PREVIOUS) & prices.Code.eq(codes[0]), "C"] = np.nan
    refs = []
    with pytest.raises(ValueError, match=PREVIOUS + ":499"):
        e._credit_sufficiency(prices, credit(codes), credit(codes), SIGNAL, PREVIOUS, refs)
    assert refs[0]["joined_counts"] == {SIGNAL: 500, PREVIOUS: 499}
    prices["C"] = 1000
    prev = credit(codes)
    prev.loc[0, "MarginLoan"] = np.inf
    with pytest.raises(ValueError, match=PREVIOUS + ":499"):
        e._credit_sufficiency(prices, credit(codes), prev, SIGNAL, PREVIOUS, [])


def test_missing_jsf_does_not_make_v_unready(monkeypatch, tmp_path):
    prepare_fixture(monkeypatch)

    def missing(*args):
        raise ValueError("no_timely_jsf_receipt")

    monkeypatch.setattr(e.shared, "_credit", missing)
    out = e.prepare(tmp_path, SIGNAL, TARGET, CUTOFF, state(), CFG)
    assert out["v_ready"] and not out["d_ready"] and len(out["v_orders"]) == 1


def test_headwind_quarter_needs_financials_and_never_liquidates_on_missing(monkeypatch, tmp_path):
    prepare_fixture(monkeypatch, off=True)

    def missing(*args):
        raise ValueError("v_financial_receipt_gaps")

    monkeypatch.setattr(e, "_financials", missing)
    out = e.prepare(tmp_path, SIGNAL, TARGET, CUTOFF, state([position("72030")]), CFG)
    assert out["d_ready"] and not out["v_ready"] and out["v_sell"] == []


def test_quarter_cutoff_is_evening_and_no_morning_jsf_is_read(monkeypatch, tmp_path):
    prepare_fixture(monkeypatch, off=True)

    def forbidden(*args):
        raise AssertionError("evening must not read morning credit")

    monkeypatch.setattr(e.shared, "_credit", forbidden)
    asof = datetime.fromisoformat(SIGNAL + "T18:00:00+09:00")
    out = e.prepare_quarter(tmp_path, SIGNAL, TARGET, asof, state([position("72030")]), CFG)
    assert out["confirmation"] == "confirmed" and out["v_ready"]
    assert out["gate"]["jsf_ready_at_0815"] is None
    assert out["v_capital"] == 1.5e6 and not out["v_sell"]
    assert out["publication_cutoff"] == SIGNAL + "T15:00:00+09:00"
    with pytest.raises(ValueError, match="quarter_asof"):
        e.prepare_quarter(tmp_path, SIGNAL, TARGET, CUTOFF, state(), CFG)


def test_corporate_new_entry_exclusion_and_counts_preserved(monkeypatch, tmp_path):
    prepare_fixture(monkeypatch)
    event = dict(code="72030", effective_date=TARGET)
    monkeypatch.setattr(e, "_corporate", lambda *a: ([event], set(), "verified_receipt"))
    out = e.prepare(tmp_path, SIGNAL, TARGET, CUTOFF, state(), CFG)
    assert out["d_ready"] and out["v_ready"] and not out["v_orders"]
    assert out["gate"]["d_raw_signal_count"] == 500
    assert out["gate"]["d_excluded_by_corp_action"] == 1
    assert len(out["d_orders"]) == 499
    assert out["v_candidate_audit"][0]["action"] == "corporate_action_new_entry_excluded"


def other_public(*args):
    args[-1]["72030"] = {"その他"}
    return set(), set()


def test_other_rights_only_blocks_new_entries_in_affected_stock(monkeypatch, tmp_path):
    codes = prepare_fixture(monkeypatch)
    monkeypatch.setattr(e.shared, "_public", other_public)
    out = e.prepare(tmp_path, SIGNAL, TARGET, CUTOFF, state(), CFG)
    assert out["d_ready"] and out["v_ready"] and not out["errors"]
    assert {o["code"] for o in out["d_orders"]} == set(codes) - {"72030"}
    assert not out["v_orders"] and not out["v_sell"]
    assert out["gate"]["d_excluded_by_corp_action"] == 1
    assert out["corporate_excluded_codes"] == ["72030"]
    assert out["ex_codes"] == out["corporate_unresolved"] == []
    assert out["jpx_other_rights"][0]["action"] == "exclude_new_entry"
    assert out["v_candidate_audit"][0]["action"] == "corporate_action_new_entry_excluded"
    evening = e.prepare_quarter(
        tmp_path, SIGNAL, TARGET, datetime.fromisoformat(SIGNAL + "T18:00:00+09:00"), state(), CFG
    )
    assert evening["v_ready"] and not evening["v_orders"] and not evening["errors"]


@pytest.mark.parametrize("events", [[], [dict(code="72030", effective_date=TARGET, type="split")]])
def test_other_rights_holding_needs_its_own_evidence(monkeypatch, tmp_path, events):
    prepare_fixture(monkeypatch)
    monkeypatch.setattr(e.shared, "_public", other_public)
    monkeypatch.setattr(e, "_corporate", lambda *a: (events, set(), "verified_receipt"))
    out = e.prepare(tmp_path, SIGNAL, TARGET, CUTOFF, state([position("72030")]), CFG)
    assert out["corporate_unresolved"] == ["72030"]
    assert out["jpx_other_rights"][0]["action"] == "held_review"
    assert not out["d_ready"] and not out["d_orders"]
    assert any(r["strategy"] == "corporate_held" for r in out["errors"])
    assert not out["v_sell"]


def test_other_rights_transfer_target_blocks_original_holding(monkeypatch, tmp_path):
    prepare_fixture(monkeypatch)
    monkeypatch.setattr(e.shared, "_public", other_public)
    transfer = dict(code="10000", new_code="72030", effective_date=TARGET, type="transfer")
    monkeypatch.setattr(e, "_corporate", lambda *a: ([transfer], set(), "verified_receipt"))
    out = e.prepare(tmp_path, SIGNAL, TARGET, CUTOFF, state([position("10000")]), CFG)
    assert out["corporate_unresolved"] == ["10000"]
    assert out["jpx_other_rights"][0]["action"] == "held_review"
    assert not out["d_ready"] and not out["v_orders"]


def test_nonrebalance_headwind_does_not_sell_or_change_v_capital(monkeypatch, tmp_path):
    prepare_fixture(monkeypatch, off=True)

    def forbidden(*args):
        raise AssertionError("nonrebalance must not read financials")

    monkeypatch.setattr(e, "_financials", forbidden)
    out = e.prepare(tmp_path, "2026-12-01", "2026-12-02", CUTOFF, state([position("72030")]), CFG)
    assert out["v_ready"] and not out["v_sell"] and not out["v_orders"]
    assert not out["gate"]["v_rebalance_day"] and out["v_capital"] == 3e6


def test_morning_cutoff_is_capped_at_0815(monkeypatch, tmp_path):
    prepare_fixture(monkeypatch)
    original = e.shared._credit
    seen = []

    def capture(*args):
        seen.append(args[4])
        return original(*args)

    monkeypatch.setattr(e.shared, "_credit", capture)
    later = datetime.fromisoformat(TARGET + "T08:59:00+09:00")
    e.prepare(tmp_path, SIGNAL, TARGET, later, state(), CFG)
    assert seen == [CUTOFF]


def test_missing_topix_cannot_choose_either_regime(monkeypatch, tmp_path):
    prepare_fixture(monkeypatch)

    def missing(*args):
        raise ValueError("topix_actual_200_sessions_missing")

    monkeypatch.setattr(e, "_topix", missing)
    out = e.prepare(tmp_path, SIGNAL, TARGET, CUTOFF, state([position("72030")]), CFG)
    assert out["gate"]["regime_headwind"] is None
    assert not out["v_ready"] and not out["d_ready"]
    assert out["v_sell"] == [] and out["v_orders"] == []


def test_headwind_missing_held_statement_is_unconfirmed(monkeypatch, tmp_path):
    prepare_fixture(monkeypatch, off=True)
    out = e.prepare(
        tmp_path,
        SIGNAL,
        TARGET,
        CUTOFF,
        state([dict(position("72030"), statement_no="missing")]),
        CFG,
    )
    assert not out["v_ready"] and not out["v_sell"]
    assert any("v_held_financial_snapshot_missing" in r["reason"] for r in out["errors"])


@pytest.mark.parametrize("population,matched", [(1000, 0), (501, 499)])
def test_d_requires_500_same_symbols_on_both_dates(monkeypatch, tmp_path, population, matched):
    codes = prepare_fixture(monkeypatch, size=population)
    monkeypatch.setattr(e.shared, "_credit", lambda *a: (credit(codes[:500]), credit(codes[-500:])))
    out = e.prepare(tmp_path, SIGNAL, TARGET, CUTOFF, state(), CFG)
    assert not out["d_ready"] and not out["d_orders"]
    assert out["v_ready"] and len(out["v_orders"]) == 1
    assert out["gate"]["jsf_matched_count"] == matched
    evidence = next(r for r in out["refs"] if r["dataset"] == "plan_e_v2_jsf_sufficiency")
    assert evidence["joined_counts"] == {SIGNAL: 500, PREVIOUS: 500}
    assert evidence["paired_matched_count"] == matched
    assert any("insufficient_jsf_pair_join" in r["reason"] for r in out["errors"])


@pytest.mark.parametrize("rebalance", [False, True])
def test_rights_scope_covers_every_holding_raw_candidate_and_rebalance(
    monkeypatch, tmp_path, rebalance
):
    codes = prepare_fixture(monkeypatch)
    frame = market(codes)
    frame.loc[frame.Code != "72030", "RSI5"] = 60
    monkeypatch.setattr(e.shared, "_features", lambda *args: frame)
    seen = []

    def public(project, signal, target, cutoff, refs, relevant, unrelated, other_rights):
        seen.append(relevant)
        unrelated.append({"code": "55440", "note": "未分類"})
        return set(), {"72030"}

    monkeypatch.setattr(e.shared, "_public", public)
    cfg = CFG if rebalance else dict(CFG, v=dict(CFG["v"], months=[]))
    held = state([position("99990")])
    doc = e.prepare(tmp_path, SIGNAL, TARGET, CUTOFF, held, cfg)
    assert seen == [({"99990"} | (set(codes) if rebalance else {"72030"}))]
    assert doc["ex_codes"] == ["72030"]
    assert doc["d_orders"] == []
    assert doc["unrelated_rights_notes"] == [{"code": "55440", "note": "未分類"}]


def test_unknown_held_rights_still_block_settlement(monkeypatch, tmp_path):
    prepare_fixture(monkeypatch)

    def public(project, signal, target, cutoff, refs, relevant, unrelated, other_rights):
        assert "72030" in relevant
        raise e.shared.UnknownRights([("72030", "その他")], set())

    monkeypatch.setattr(e.shared, "_public", public)
    doc = e.prepare(tmp_path, SIGNAL, TARGET, CUTOFF, state([position("72030")]), CFG)
    assert not doc["d_ready"]
    assert doc["corporate_unresolved"] == ["72030"]
    assert doc["errors"][0]["strategy"] == "corporate"


def _empty_decision():
    return dict(
        signal=SIGNAL,
        target=TARGET,
        prospective=True,
        halt_at_decision=False,
        recorded_at=(CUTOFF + timedelta(seconds=3)).isoformat(),
        cutoff=CUTOFF.isoformat(),
        config_hash="cfg",
        d_ready=False,
        v_ready=True,
        watch_codes=[],
        d_orders=[],
        v_orders=[],
        v_sell=[],
        v_audit=[],
        v_capital=3e6,
        gate=dict(
            v_rebalance_day=False, d_raw_signal_count=0, jsf_ready_at_0815=True, batch_error_count=1
        ),
        errors=[dict(strategy="corporate", reason="jpx_ex_rights_unknown_kind:55440:その他")],
        refs=[{"dataset": "jpx", "sha256": "fixed"}],
    )


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "held",
        "candidate",
        "rebalance",
        "receipt",
        "other_error",
        "late_start",
        "late_finish",
        "new_order",
        "other_code",
        "unchanged_error",
    ],
)
def test_only_empty_preopen_can_be_rechecked_with_same_receipts(tmp_path, case):
    previous = _empty_decision()
    saved = dict(state(), halt_active=False, last_mark=SIGNAL)
    if case == "held":
        saved["positions"] = [position("72030")]
    if case == "candidate":
        previous["gate"]["d_raw_signal_count"] = 1
    if case == "rebalance":
        previous["gate"]["v_rebalance_day"] = True
    if case == "other_error":
        previous["errors"].append({"strategy": "D", "reason": "missing"})
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE decisions(day TEXT PRIMARY KEY, body TEXT)")
    db.execute("CREATE TABLE quarters(day TEXT PRIMARY KEY, body TEXT)")
    db.execute("INSERT INTO decisions VALUES(?,?)", (TARGET, daily.journal.encoded(previous)))
    journal = SimpleNamespace(
        CONFIG_HASH="cfg", get_state=lambda db: saved, encoded=daily.journal.encoded
    )
    cfg = dict(CFG, v=dict(CFG["v"], months=[]))
    now = CUTOFF + timedelta(minutes=45 if case == "late_start" else 20)

    def prepare(project, signal, day, cutoff, state, cfg):
        nonlocal now
        assert cutoff == CUTOFF
        doc = copy.deepcopy(previous)
        doc["errors"] = [] if case != "unchanged_error" else doc["errors"]
        doc["d_ready"] = True
        doc["unrelated_rights_notes"] = [
            {"code": "00000" if case == "other_code" else "55440", "note": "その他"}
        ]
        if case == "receipt":
            doc["refs"][0]["sha256"] = "changed"
        if case == "late_finish":
            now = CUTOFF + timedelta(minutes=45)
        if case == "new_order":
            doc["v_sell"] = ["72030"]
        return doc

    def run():
        return daily.observe(
            tmp_path,
            db,
            SIGNAL,
            TARGET,
            lambda: now,
            cfg,
            journal=journal,
            input_reader=SimpleNamespace(prepare=prepare),
        )

    result = run()
    assert daily.event(db, "decisions", TARGET) == result
    if case == "ok":
        assert result["pre_recovery_decision"] == previous
        assert result["gate"]["batch_error_count"] == 0
        assert result["recorded_at"] == now.isoformat()
        assert result["watch_codes"] == []
    else:
        assert result == previous
    assert run() == result
    db.close()
