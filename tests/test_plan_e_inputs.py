"""Focused prospective E input timing, independent gates and fixed ranking tests."""

import hashlib
import json
from datetime import datetime
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from trading_system.research import plan_e_inputs as e

SIGNAL = "2026-11-30"
TARGET = "2026-12-01"
CUTOFF = datetime.fromisoformat(TARGET + "T08:15:00+09:00")
CFG = dict(
    min_close=300,
    min_turnover=1e8,
    min_avg20=5e8,
    lot=100,
    fee_rate=0.0005,
    fee_fixed=10,
    d_weight=0.5,
    v_weight=0.5,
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
    ),
)


def state(positions=()):
    return dict(cash=5e6, nav=5e6, positions=list(positions))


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


def credit(codes=("72030",)):
    return pd.DataFrame(
        [dict(Code=c, MarginLoan=100.0, StockLoan=20.0, Restriction="") for c in codes]
    )


def disclosure(**kw):
    row = {k: "" for k in e.FIN_COLUMNS}
    row.update(
        Code="72030",
        DiscDate="2026-11-10",
        DiscTime="15:00",
        DiscNo="01",
        DocType="2QFinancialStatements_Consolidated_JP",
        CurPerType="2Q",
        CurPerEn="2026-09-30",
        CurFYEn="2027-03-31",
        NxtFYEn="2028-03-31",
        BPS=2000.0,
        OP=1e9,
        FEPS=100.0,
        NxFEPS=np.nan,
        FDivAnn=80.0,
        NxFDivAnn=np.nan,
    )
    row.update(kw)
    row["published"] = pd.Timestamp(row["DiscDate"] + " " + row["DiscTime"], tz=e.JST)
    return row


def value_frame(codes=("72030",)):
    f = market(codes)
    f["bps"], f["op"], f["eps"] = 2000.0, 1e9, 100.0
    f["pbr"], f["div_yield"], f["disclosure_cutoff_ok"] = 0.5, 0.08, True
    return f


def test_d_rank_restrictions_and_corporate_counts():
    f = market(("72030", "67580", "83060", "99840"))
    f.loc[f.Code.eq("67580"), "RSI5"] = 9
    today = credit(tuple(f.Code))
    today.loc[today.Code.eq("83060"), "Restriction"] = "申込停止"
    orders, counts = e._d_screen(
        f, today, credit(tuple(f.Code)), state(), CFG, False, set(), {"99840"}
    )
    assert [o["code"] for o in orders] == ["67580", "72030"]
    assert counts == dict(
        d_raw_signal_count=4,
        jsf_matched_count=4,
        d_excluded_by_jsf_restrict=1,
        d_excluded_by_corp_action=1,
    )
    assert orders[0]["shares"] == 700
    assert orders[0]["reserve"] == pytest.approx(1010 * 700 * 1.0005 + 10)


def test_d_atr_floor_headwind_and_held_exclusion():
    f = market(("72030", "67580"))
    f.loc[f.Code.eq("67580"), "ATR14"] = 24.999
    orders, counts = e._d_screen(
        f, credit(tuple(f.Code)), credit(tuple(f.Code)), state(), CFG, True, set(), set()
    )
    assert counts["d_raw_signal_count"] == 1
    assert orders[0]["shares"] == 300
    held = state([dict(strategy="D", code="72030")])
    assert not e._d_screen(
        f, credit(tuple(f.Code)), credit(tuple(f.Code)), held, CFG, False, set(), set()
    )[0]


def test_d_candidate_audit_accounts_for_each_raw_signal():
    codes = ("11110", "22220", "33330", "44440", "55550", "66660", "77770")
    f = market(codes)
    f.loc[f.Code.eq("55550"), ["Close", "ATR14"]] = [7000, 1000]
    today = credit(codes)
    today.loc[today.Code.eq("11110"), "MarginLoan"] += 100
    today.loc[today.Code.eq("22220"), "Restriction"] = "申込停止"
    previous = credit(tuple(code for code in codes if code != "33330"))
    audit = []
    orders, _ = e._d_screen(
        f,
        today,
        previous,
        state([dict(strategy="D", code="44440")]),
        CFG,
        True,
        {"66660"},
        set(),
        audit=audit,
    )
    assert [row["code"] for row in orders] == ["77770"]
    assert {row["code"]: row["reasons"] for row in audit} == {
        "11110": ["jsf_net_loan_increased"],
        "22220": ["jsf_restriction"],
        "33330": ["missing_jsf_pair"],
        "44440": ["already_held"],
        "55550": ["below_position_lot", "below_risk_lot"],
        "66660": ["corporate_restriction"],
        "77770": [],
    }


@pytest.mark.parametrize("size", [199, 200])
def test_topix_requires_real_200_sessions(size):
    days = pd.bdate_range(end=SIGNAL, periods=200).strftime("%Y-%m-%d").tolist()
    source = SimpleNamespace(table=lambda *a: pd.DataFrame(dict(Date=days[:size], C=1000.0)))
    if size == 199:
        with pytest.raises(ValueError, match="actual_200"):
            e._topix(source, days, SIGNAL)
    else:
        assert e._topix(source, days, SIGNAL) == (1000.0, 1000.0, False)


def test_financial_latest_period_revision_and_split():
    docs = [
        disclosure(),
        disclosure(
            DiscDate="2026-11-11",
            DiscNo="02",
            DocType="EarnForecastRevision",
            FEPS=120.0,
            FDivAnn=np.nan,
        ),
        disclosure(DiscDate="2026-11-12", DiscNo="03", CurPerEn="2026-06-30", BPS=1.0),
        disclosure(
            DiscDate="2026-11-13",
            DiscNo="04",
            DocType="DividendForecastRevision",
            CurFYEn="2026-03-31",
            FDivAnn=1.0,
        ),
    ]
    splits = pd.DataFrame([dict(Date="2026-11-20", Code="72030", AdjFactor=0.5)])
    f = e._value_features(market(), pd.DataFrame(docs), splits, SIGNAL).iloc[0]
    assert f.bps == 1000
    assert f.eps == 60
    assert f["div"] == 40
    assert f.pbr == 1
    assert f.eps_doc == "02"
    assert f.statement_no == "01"


def test_financial_missing_current_dividend_does_not_use_next_year():
    doc = disclosure(FDivAnn=np.nan, NxFDivAnn=999.0)
    f = e._value_features(
        market(), pd.DataFrame([doc]), pd.DataFrame(columns=["Date", "Code", "AdjFactor"]), SIGNAL
    ).iloc[0]
    assert pd.isna(f["div"])
    assert f.div_period == "2027-03-31"


def test_financial_publication_cutoff_separate_from_receipt(monkeypatch, tmp_path):
    docs = pd.DataFrame(
        [
            disclosure(DiscDate=SIGNAL, DiscTime="15:00", DiscNo="01"),
            disclosure(DiscDate=SIGNAL, DiscTime="15:00:01", DiscNo="02"),
        ]
    )
    monkeypatch.setattr(e, "bulk", lambda *a: [docs[e.FIN_COLUMNS]])
    source = SimpleNamespace(
        parts=[("/fins/summary", SIGNAL, SIGNAL)], receipts={}, calendar=lambda *a: [SIGNAL]
    )
    f = e._financials(tmp_path, source, SIGNAL, CUTOFF, [])
    assert f.DiscNo.tolist() == ["01"]
    bad = docs.copy()
    bad.loc[0, "DiscTime"] = ""
    monkeypatch.setattr(e, "bulk", lambda *a: [bad[e.FIN_COLUMNS]])
    with pytest.raises(ValueError, match="publication_time_missing"):
        e._financials(tmp_path, source, SIGNAL, CUTOFF, [])


def test_financial_trailing_receipt_gap_fails_closed(monkeypatch, tmp_path):
    monkeypatch.setattr(e, "bulk", lambda *a: [pd.DataFrame([disclosure()])[e.FIN_COLUMNS]])
    source = SimpleNamespace(
        parts=[("/fins/summary", "2026-11-10", "2026-11-10")],
        receipts={},
        calendar=lambda *a: ["2026-11-10", SIGNAL],
    )
    with pytest.raises(ValueError, match="receipt_gaps"):
        e._financials(tmp_path, source, SIGNAL, CUTOFF, [])


def test_v_ranking_all_candidates_and_continuing_unit_exemption():
    f = value_frame(("72030", "67580", "83060"))
    f.loc[f.Code.eq("83060"), ["Close", "div_yield"]] = [1e5, 0.10]
    f.loc[f.Code.eq("72030"), "op"] = -1
    held = state([dict(strategy="V", code="83060"), dict(strategy="V", code="99840")])
    orders, audit, sells, ranks = e._v_decision(f, held, CFG, SIGNAL, TARGET, 2.5e6, False)
    assert ranks == ["83060", "67580"]
    assert orders == [dict(code="67580", limit_price=1030)]
    assert sells == ["99840"]
    assert {r["code"]: r["action"] for r in audit} == {
        "67580": "NEW_BUY",
        "83060": "KEEP",
        "99840": "DROP_SELL",
    }
    assert all(r["exec_qty"] is None for r in audit)


def test_v_turnover_uses_va_and_exact_20_observations():
    dates = pd.bdate_range(end=SIGNAL, periods=20).strftime("%Y-%m-%d").tolist()
    bars = pd.DataFrame(dict(Date=dates, Code="72030", Va=1e7))
    assert e._v_universe(market(), bars, dates, CFG, set(), set()).empty
    bars["Va"] = 1e9
    assert len(e._v_universe(market(), bars, dates, CFG, set(), set())) == 1
    bars.loc[0, "Va"] = np.nan
    assert e._v_universe(market(), bars, dates, CFG, set(), set()).empty


def prepare_fixture(monkeypatch):
    days = pd.bdate_range(end=SIGNAL, periods=200).strftime("%Y-%m-%d").tolist()
    source = SimpleNamespace(calendar=lambda *a: [SIGNAL, TARGET], evidence=lambda: [])
    monkeypatch.setattr(
        e.shared,
        "_market",
        lambda *a: (source, days, pd.DataFrame(), pd.DataFrame(dict(Code=["72030"]))),
    )
    monkeypatch.setattr(e.shared, "_features", lambda *a: market())
    monkeypatch.setattr(e.shared, "_public", lambda *a: (set(), set()))
    monkeypatch.setattr(e, "_topix", lambda *a: (1000.0, 900.0, False))
    monkeypatch.setattr(e, "_v_universe", lambda *a: market())
    monkeypatch.setattr(e, "_financials", lambda *a: pd.DataFrame([disclosure()]))
    monkeypatch.setattr(
        e, "_splits", lambda *a: pd.DataFrame(columns=["Date", "Code", "AdjFactor"])
    )


def test_missing_d_jsf_does_not_block_monthend_v(monkeypatch, tmp_path):
    prepare_fixture(monkeypatch)

    def missing(*a):
        raise ValueError("jsf_missing")

    monkeypatch.setattr(e.shared, "_credit", missing)
    out = e.prepare(tmp_path, SIGNAL, TARGET, CUTOFF, state(), CFG)
    assert not out["d_ready"] and out["v_ready"]
    assert out["gate"]["d_raw_signal_count"] == 1
    assert out["gate"]["jsf_matched_count"] is None
    assert out["v_orders"] == [dict(code="72030", limit_price=1030)]
    assert out["gate"]["batch_error_count"] == 1


def test_monthend_riskoff_sells_without_financials(monkeypatch, tmp_path):
    prepare_fixture(monkeypatch)
    monkeypatch.setattr(e.shared, "_credit", lambda *a: (credit(), credit()))
    monkeypatch.setattr(e, "_topix", lambda *a: (800.0, 900.0, True))

    def forbidden(*a):
        raise AssertionError("risk-off must not need financial statements")

    monkeypatch.setattr(e, "_financials", forbidden)
    out = e.prepare(
        tmp_path, SIGNAL, TARGET, CUTOFF, state([dict(strategy="V", code="72030")]), CFG
    )
    assert out["v_ready"] and out["v_sell"] == ["72030"]
    assert not out["v_orders"]


def test_missing_topix_never_defaults_to_risk_on(monkeypatch, tmp_path):
    prepare_fixture(monkeypatch)
    monkeypatch.setattr(e.shared, "_credit", lambda *a: (credit(), credit()))

    def missing(*a):
        raise ValueError("topix_missing")

    monkeypatch.setattr(e, "_topix", missing)
    out = e.prepare(tmp_path, SIGNAL, TARGET, CUTOFF, state(), CFG)
    assert out["gate"]["regime_headwind"] is None
    assert not out["d_ready"] and not out["v_ready"]
    assert not out["d_orders"] and not out["v_orders"] and not out["v_sell"]


def test_matched_population_includes_non_signals_even_when_public_missing(monkeypatch, tmp_path):
    prepare_fixture(monkeypatch)
    f = market(("72030", "67580"))
    f.loc[1, "RSI5"] = 90
    monkeypatch.setattr(e.shared, "_features", lambda *a: f)
    monkeypatch.setattr(
        e.shared, "_credit", lambda *a: (credit(tuple(f.Code)), credit(tuple(f.Code)))
    )

    def missing(*a):
        raise ValueError("public_missing")

    monkeypatch.setattr(e.shared, "_public", missing)
    out = e.prepare(tmp_path, SIGNAL, TARGET, CUTOFF, state(), CFG)
    assert out["gate"]["jsf_matched_count"] == 2
    assert out["gate"]["d_raw_signal_count"] == 1
    assert not out["v_sell"] and not out["d_orders"]


def test_quarter_uses_evening_receipts_and_no_morning_jsf(monkeypatch, tmp_path):
    prepare_fixture(monkeypatch)
    observed = []
    original = e.shared._market

    def capture(project, signal, cutoff):
        observed.append(cutoff)
        return original(project, signal, cutoff)

    monkeypatch.setattr(e.shared, "_market", capture)

    def forbidden(*a):
        raise AssertionError("quarter must not fetch next-morning JSF")

    monkeypatch.setattr(e.shared, "_credit", forbidden)
    asof = datetime.fromisoformat(SIGNAL + "T18:00:00+09:00")
    out = e.prepare_quarter(tmp_path, SIGNAL, TARGET, asof, state(), CFG)
    assert observed == [asof]
    assert out["v_ready"] and out["confirmation"] == "confirmed"
    assert out["gate"]["jsf_ready_at_0815"] is None
    assert out["publication_cutoff"] == SIGNAL + "T15:00:00+09:00"
    assert out["v_audit"][0]["action"] == "NEW_BUY"


def test_quarter_missing_financial_receipts_is_unconfirmed_without_sell(monkeypatch, tmp_path):
    prepare_fixture(monkeypatch)

    def missing(*a):
        raise ValueError("financial_receipt_gaps")

    monkeypatch.setattr(e, "_financials", missing)
    asof = datetime.fromisoformat(SIGNAL + "T18:00:00+09:00")
    out = e.prepare_quarter(
        tmp_path, SIGNAL, TARGET, asof, state([dict(strategy="V", code="72030")]), CFG
    )
    assert not out["v_ready"] and out["v_sell"] == []
    assert out["confirmation"] == "unconfirmed_at_evening_receipt_cutoff"
    assert out["errors"][0]["reason"] == "financial_receipt_gaps"


def test_all_riskoff_sells_have_exact_audit_enum():
    orders, audit, sells, ranks = e._v_decision(
        e.value_empty(), state([dict(strategy="V", code="72030")]), CFG, SIGNAL, TARGET, 2.5e6, True
    )
    assert not orders and not ranks and sells == ["72030"]
    assert audit[0]["action"] == "HEADWIND_SELL"
    assert audit[0]["pbr"] is None and audit[0]["exec_qty"] is None


def test_d_share_cap_excludes_fee_and_reserve_charges_once():
    cfg = dict(CFG, d=dict(CFG["d"], position_cap=707000))
    orders, _ = e._d_screen(market(), credit(), credit(), state(), cfg, False, set(), set())
    assert orders[0]["shares"] == 700
    assert orders[0]["reserve"] == pytest.approx(707000 * 1.0005 + 10)


def test_quarter_rejects_next_day_even_before_target_session(monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="quarter_asof"):
        e.prepare_quarter(tmp_path, SIGNAL, TARGET, CUTOFF, state(), CFG)


def test_candidate_exclusions_preserved_outside_prescribed_audit():
    f = value_frame(("72030", "67580"))
    f.loc[0, "op"] = -1
    full = []
    _, audit, _, _ = e._v_decision(f, state(), CFG, SIGNAL, TARGET, 2.5e6, False, full)
    assert [r["action"] for r in audit] == ["NEW_BUY"]
    assert {r["code"]: r["action"] for r in full} == {
        "72030": "financial_reject",
        "67580": "NEW_BUY",
    }


def corporate_manifest(project, actions, receipt_id="receipt", **overrides):
    folder = project / e.CORPORATE_ROOT / receipt_id
    folder.mkdir(parents=True)
    raw = b"original official corporate announcement"
    (folder / "original.pdf").write_bytes(raw)
    meta = dict(
        state="complete",
        completed_at=TARGET + "T08:00:00+09:00",
        sources=[
            dict(
                path="original.pdf",
                source_url="https://www.jpx.co.jp/example-original.pdf",
                sha256=hashlib.sha256(raw).hexdigest(),
                source_published_at=SIGNAL + "T14:00:00+09:00",
                observed_at=SIGNAL + "T18:00:00+09:00",
                available_at=SIGNAL + "T18:00:01+09:00",
            )
        ],
        actions=actions,
        unresolved=[],
    )
    meta.update(overrides)
    (folder / "manifest.json").write_text(json.dumps(meta), encoding="utf-8")
    return folder, meta


def test_corporate_receipt_validates_original_and_exact_one_to_one_transfer(tmp_path):
    event = dict(
        type="transfer",
        code="72030",
        new_code="72040",
        ratio=1,
        effective_date=TARGET,
        source_index=0,
    )
    corporate_manifest(tmp_path, [event])
    refs = []
    actions, unresolved, status = e._corporate(tmp_path, TARGET, CUTOFF, refs)
    assert status == "verified_receipt" and not unresolved
    assert actions[0]["code"] == "72030" and actions[0]["ratio"] == 1
    assert actions[0]["source_ref"]["sha256"] == refs[0]["sha256"]
    assert actions[0]["known_at"] == TARGET + "T08:00:00+09:00"


def test_corporate_tamper_cannot_become_an_action(tmp_path):
    folder, _ = corporate_manifest(tmp_path, [])
    (folder / "original.pdf").write_bytes(b"changed")
    with pytest.raises(ValueError, match="検証失敗"):
        e._corporate(tmp_path, TARGET, CUTOFF, [])


def test_corporate_receipt_after_cutoff_is_not_backfilled(tmp_path):
    corporate_manifest(tmp_path, [], completed_at=TARGET + "T08:15:01+09:00")
    actions, unresolved, status = e._corporate(tmp_path, TARGET, CUTOFF, [])
    assert not actions and not unresolved and status == "no_timely_manifest"


def test_corporate_unconfirmed_ratio_is_explicit_and_exit_requires_close(tmp_path):
    event = dict(code="72030", effective_date=TARGET, source_index=0, reason="ratio_pending")
    folder, meta = corporate_manifest(tmp_path, [], unresolved=[event])
    assert e._corporate(tmp_path, TARGET, CUTOFF, [])[1] == {"72030"}
    meta["actions"] = [
        dict(
            type="exit",
            code="72030",
            effective_date=TARGET,
            source_index=0,
            last_trading_date=TARGET,
            phase="open",
        )
    ]
    (folder / "manifest.json").write_text(json.dumps(meta), encoding="utf-8")
    with pytest.raises(ValueError, match="last_trading_close"):
        e._corporate(tmp_path, TARGET, CUTOFF, [])


def test_corporate_unsupported_transfer_ratio_never_guessed(tmp_path):
    corporate_manifest(
        tmp_path,
        [
            dict(
                type="transfer",
                code="72030",
                new_code="72040",
                ratio=2,
                effective_date=TARGET,
                source_index=0,
            )
        ],
    )
    with pytest.raises(ValueError, match="one_to_one"):
        e._corporate(tmp_path, TARGET, CUTOFF, [])


def test_known_held_corporate_gap_reaches_execution_hold_metadata(monkeypatch, tmp_path):
    prepare_fixture(monkeypatch)
    monkeypatch.setattr(e.shared, "_credit", lambda *a: (credit(), credit()))
    monkeypatch.setattr(e, "_corporate", lambda *a: ([], {"72030"}, "verified_receipt"))
    out = e.prepare(
        tmp_path, SIGNAL, TARGET, CUTOFF, state([dict(strategy="V", code="72030")]), CFG
    )
    assert out["corporate_unresolved"] == ["72030"]
    assert any(x["strategy"] == "corporate_held" for x in out["errors"])


def transfer_event(**overrides):
    event = dict(
        type="transfer",
        code="72030",
        new_code="72040",
        ratio=1,
        effective_date=TARGET,
        source_index=0,
    )
    event.update(overrides)
    return event


def test_unrelated_newer_corporate_receipt_retains_known_future_event(tmp_path):
    corporate_manifest(
        tmp_path, [transfer_event()], "earlier", completed_at=TARGET + "T07:30:00+09:00"
    )
    corporate_manifest(tmp_path, [transfer_event(code="67580", new_code="67590")], "later")
    actions, unresolved, _ = e._corporate(tmp_path, TARGET, CUTOFF, [])
    assert {a["code"] for a in actions} == {"72030", "67580"}
    assert not unresolved


def test_repeated_same_event_is_deduplicated_without_losing_first_known_at(tmp_path):
    corporate_manifest(
        tmp_path, [transfer_event()], "first", completed_at=TARGET + "T07:30:00+09:00"
    )
    corporate_manifest(tmp_path, [transfer_event()], "second")
    refs = []
    actions, _, _ = e._corporate(tmp_path, TARGET, CUTOFF, refs)
    assert len(actions) == 1
    assert actions[0]["known_at"] == TARGET + "T07:30:00+09:00"
    assert any(r.get("dataset") == "plan_e_corporate_duplicate" for r in refs)


def test_corporate_same_revision_conflict_stops_instead_of_picking_latest(tmp_path):
    corporate_manifest(
        tmp_path,
        [transfer_event(event_id="event-1")],
        "first",
        completed_at=TARGET + "T07:30:00+09:00",
    )
    corporate_manifest(tmp_path, [transfer_event(event_id="event-1", new_code="72050")], "second")
    with pytest.raises(ValueError, match="same_revision_conflict"):
        e._corporate(tmp_path, TARGET, CUTOFF, [])


def test_explicit_revision_can_change_effective_date_with_predecessor_proof(tmp_path):
    corporate_manifest(
        tmp_path,
        [transfer_event(event_id="event-1")],
        "first",
        completed_at=TARGET + "T07:30:00+09:00",
    )
    previous = e._corporate(tmp_path, TARGET, CUTOFF, [])[0][0]
    revision = transfer_event(
        event_id="event-1",
        revision=2,
        effective_date="2026-12-02",
        supersedes_sha256=previous["event_sha256"],
    )
    corporate_manifest(tmp_path, [revision], "revision")
    actions, _, _ = e._corporate(tmp_path, TARGET, CUTOFF, [])
    assert len(actions) == 1 and actions[0]["effective_date"] == "2026-12-02"
    assert actions[0]["event_revision"] == 2


def test_explicit_cancellation_requires_predecessor_and_timely_original(tmp_path):
    corporate_manifest(
        tmp_path,
        [transfer_event(event_id="event-1")],
        "first",
        completed_at=TARGET + "T07:30:00+09:00",
    )
    previous = e._corporate(tmp_path, TARGET, CUTOFF, [])[0][0]
    cancellation = dict(
        event_id="event-1",
        revision=2,
        code="72030",
        effective_date=TARGET,
        source_index=0,
        supersedes_sha256=previous["event_sha256"],
    )
    folder, meta = corporate_manifest(tmp_path, [], "cancel", cancellations=[cancellation])
    assert e._corporate(tmp_path, TARGET, CUTOFF, [])[0] == []
    meta["completed_at"] = TARGET + "T08:15:01+09:00"
    (folder / "manifest.json").write_text(json.dumps(meta), encoding="utf-8")
    assert len(e._corporate(tmp_path, TARGET, CUTOFF, [])[0]) == 1


def test_corporate_revision_without_matching_predecessor_is_not_accepted(tmp_path):
    corporate_manifest(
        tmp_path,
        [transfer_event(event_id="event-1")],
        "first",
        completed_at=TARGET + "T07:30:00+09:00",
    )
    corporate_manifest(
        tmp_path,
        [transfer_event(event_id="event-1", revision=2, supersedes_sha256="0" * 64)],
        "revision",
    )
    with pytest.raises(ValueError, match="explicit_predecessor"):
        e._corporate(tmp_path, TARGET, CUTOFF, [])


def test_unresolved_event_can_only_be_resolved_by_explicit_revision(tmp_path):
    unresolved = dict(
        code="72030",
        effective_date=TARGET,
        source_index=0,
        reason="ratio_pending",
        event_id="event-1",
    )
    corporate_manifest(
        tmp_path, [], "first", unresolved=[unresolved], completed_at=TARGET + "T07:30:00+09:00"
    )
    refs = []
    assert e._corporate(tmp_path, TARGET, CUTOFF, refs)[1] == {"72030"}
    predecessor = next(
        r["event_sha256"] for r in refs if r.get("dataset") == "plan_e_corporate_event"
    )
    corporate_manifest(
        tmp_path,
        [transfer_event(event_id="event-1", revision=2, supersedes_sha256=predecessor)],
        "resolved",
    )
    actions, remaining, _ = e._corporate(tmp_path, TARGET, CUTOFF, [])
    assert len(actions) == 1 and not remaining


def test_financial_archive_internal_scope_hole_is_not_a_true_empty_day(monkeypatch, tmp_path):
    monkeypatch.setattr(e, "bulk", lambda *a: [pd.DataFrame([disclosure()])[e.FIN_COLUMNS]])
    source = SimpleNamespace(
        parts=[
            ("/fins/summary", "2026-11-10", "2026-11-10"),
            ("/fins/summary", "2026-11-12", "2026-11-12"),
        ],
        receipts={},
        calendar=lambda *a: ["2026-11-10", "2026-11-11", "2026-11-12"],
    )
    with pytest.raises(ValueError, match="receipt_gaps:2026-11-11"):
        e._financials(tmp_path, source, "2026-11-12", CUTOFF, [])


def test_new_listing_without_published_statement_is_ineligible_with_complete_archive(
    monkeypatch, tmp_path
):
    prepare_fixture(monkeypatch)
    f = market(("72030", "67580"))
    monkeypatch.setattr(e.shared, "_features", lambda *a: f)
    monkeypatch.setattr(e, "_v_universe", lambda *a: f)
    monkeypatch.setattr(
        e.shared, "_credit", lambda *a: (credit(tuple(f.Code)), credit(tuple(f.Code)))
    )
    out = e.prepare(tmp_path, SIGNAL, TARGET, CUTOFF, state(), CFG)
    assert out["v_ready"]
    assert [o["code"] for o in out["v_orders"]] == ["72030"]
    unknown = next(r for r in out["v_candidate_audit"] if r["code"] == "67580")
    assert unknown["action"] == "no_eligible_statement_in_complete_archive"
    assert not unknown["disclosure_cutoff_ok"]


def test_held_financial_snapshot_disappearance_is_unconfirmed_not_forced_sell(
    monkeypatch, tmp_path
):
    prepare_fixture(monkeypatch)
    monkeypatch.setattr(e.shared, "_credit", lambda *a: (credit(), credit()))
    monkeypatch.setattr(e, "_financials", lambda *a: pd.DataFrame([disclosure(Code="67580")]))
    out = e.prepare(
        tmp_path, SIGNAL, TARGET, CUTOFF, state([dict(strategy="V", code="72030")]), CFG
    )
    assert not out["v_ready"] and not out["v_sell"] and not out["v_orders"]
    assert any("held_financial_snapshot_missing" in r["reason"] for r in out["errors"])


def test_actual_nonpositive_financial_condition_allows_rank_exit(monkeypatch, tmp_path):
    prepare_fixture(monkeypatch)
    monkeypatch.setattr(e.shared, "_credit", lambda *a: (credit(), credit()))
    monkeypatch.setattr(e, "_financials", lambda *a: pd.DataFrame([disclosure(OP=-1.0)]))
    out = e.prepare(
        tmp_path, SIGNAL, TARGET, CUTOFF, state([dict(strategy="V", code="72030")]), CFG
    )
    assert out["v_ready"] and out["v_sell"] == ["72030"]
    assert out["v_audit"][0]["action"] == "DROP_SELL"


def test_jpx_missing_never_converts_held_v_to_zero_candidate_sale(monkeypatch, tmp_path):
    prepare_fixture(monkeypatch)
    monkeypatch.setattr(e.shared, "_credit", lambda *a: (credit(), credit()))

    def missing(*a):
        raise ValueError("no_timely_jpx_public_receipt")

    monkeypatch.setattr(e.shared, "_public", missing)
    out = e.prepare(
        tmp_path, SIGNAL, TARGET, CUTOFF, state([dict(strategy="V", code="72030")]), CFG
    )
    assert not out["v_ready"] and not out["v_sell"] and not out["v_orders"]


def test_effective_today_corporate_manifest_excludes_d_and_v_new_entries(monkeypatch, tmp_path):
    prepare_fixture(monkeypatch)
    monkeypatch.setattr(e.shared, "_credit", lambda *a: (credit(), credit()))
    action = transfer_event()
    monkeypatch.setattr(e, "_corporate", lambda *a: ([action], set(), "verified_receipt"))
    out = e.prepare(tmp_path, SIGNAL, TARGET, CUTOFF, state(), CFG)
    assert out["d_ready"] and not out["d_orders"]
    assert out["gate"]["d_raw_signal_count"] == 1
    assert out["gate"]["d_excluded_by_corp_action"] == 1
    assert out["v_ready"] and not out["v_orders"]
    assert out["v_candidate_audit"][0]["action"] == "corporate_action_new_entry_excluded"


def test_known_future_corporate_event_does_not_change_today_new_entry_rules(monkeypatch, tmp_path):
    prepare_fixture(monkeypatch)
    monkeypatch.setattr(e.shared, "_credit", lambda *a: (credit(), credit()))
    action = transfer_event(effective_date="2026-12-02")
    monkeypatch.setattr(e, "_corporate", lambda *a: ([action], set(), "verified_receipt"))
    out = e.prepare(tmp_path, SIGNAL, TARGET, CUTOFF, state(), CFG)
    assert len(out["d_orders"]) == 1 and len(out["v_orders"]) == 1
    assert out["gate"]["d_excluded_by_corp_action"] == 0


def test_manifest_entry_exclusion_does_not_turn_existing_v_keep_into_rank_exit(
    monkeypatch, tmp_path
):
    prepare_fixture(monkeypatch)
    monkeypatch.setattr(e.shared, "_credit", lambda *a: (credit(), credit()))
    monkeypatch.setattr(e, "_corporate", lambda *a: ([transfer_event()], set(), "verified_receipt"))
    out = e.prepare(
        tmp_path, SIGNAL, TARGET, CUTOFF, state([dict(strategy="V", code="72030")]), CFG
    )
    assert out["v_ready"] and not out["v_sell"]
    assert out["v_audit"][0]["action"] == "KEEP"


def test_explicit_unresolved_today_event_excludes_new_entries_without_guessing_ratio(
    monkeypatch, tmp_path
):
    prepare_fixture(monkeypatch)
    monkeypatch.setattr(e.shared, "_credit", lambda *a: (credit(), credit()))
    monkeypatch.setattr(e, "_corporate", lambda *a: ([], {"72030"}, "verified_receipt"))
    out = e.prepare(tmp_path, SIGNAL, TARGET, CUTOFF, state(), CFG)
    assert not out["d_orders"] and not out["v_orders"]
    assert out["corporate_excluded_codes"] == ["72030"]
    assert out["gate"]["d_excluded_by_corp_action"] == 1
