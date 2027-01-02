"""Offline tests using temporary accounts and synthetic exchange evidence only."""

import ast
import gzip
import hashlib
import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from datetime import timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from trading_system import candidate_preview, morning_readiness, plan_forward, plan_holdings
from trading_system.research import plan_a_r4, plan_f_sources
from trading_system.research import plan_e_sor as sor
from trading_system.research.plan_a_r4 import (
    account,
    base,
    boards,
    bridge,
    forward,
    report,
    risk,
    signal,
    sources,
)
from trading_system.research.plan_a_r4.base import (
    KEY,
    START,
    VERSION,
    read,
    root,
    save,
    seal,
    stamp,
)

SIGNAL = "2026-12-30"
DAY = START
NEXT = "2027-01-05"
CODE = "12340"
CFG = dict(
    hold_limit=5,
    slot_frac=0.12,  # Synthetic 600,000 yen slot to exercise partial fills on 500 shares.
    adv_frac=0.01,
    risk_frac=0.03,
    fee=0.001,
    slip=0.001,
    sl_mult=2,
    rr=3,
    vol_part=0.05,
    max_hold=6,
    lot=100,
    max_per_sector=2,
    policy_sha256="fixture",
    earnings_days=3,
    revision_fill=2,
    roe_fill=8,
    window=3,
    atr_window=3,
    min_price=100,
    min_adv=500,
    trend_window=4,
    trend_min=3,
    min_dv=0.05,
    max_dv=1.5,
    min_roe=0.03,
    min_clv=0.25,
    min_rv=1,
    min_hv=0.001,
    max_hv=0.5,
)


def proposal(code=CODE, score=0.1, sector="1234"):
    return dict(
        code=code,
        name="試験銘柄",
        sector=sector,
        score=score,
        exclusions=[],
        close=1000,
        atr=10,
        adv=10**9,
    )


def sample_inputs(rows=None, day=DAY, previous=SIGNAL):
    return dict(
        target=day,
        signal=previous,
        following=NEXT,
        signals=rows or [],
        company=dict(supervised=[], rights=[], other=[], delisting={}),
    )


def bar(**kwargs):
    return dict(
        dict(O=1000, H=1010, L=990, C=1001, Vo=100000, UL="0", LL="0", AdjFactor=1), **kwargs
    )


def moment(h, m=0, s=0, day=DAY):
    return stamp(day, h, m) + timedelta(seconds=s)


def quote(
    h=9,
    m=0,
    *,
    px=1000,
    bid=999,
    depth=100,
    volume=6000,
    opening=1000,
    open_hour=9,
    sign="0101",
    low=None,
    day=DAY,
):
    event = moment(h, m, day=day)
    received = event + timedelta(milliseconds=20)
    book = dict(
        Symbol=CODE[:4],
        Exchange=1,
        OpeningPrice=opening,
        OpeningPriceTime=moment(open_hour, 30 if open_hour == 12 else 0, day=day).isoformat(),
        CurrentPrice=px,
        CurrentPriceTime=event.isoformat(),
        TradingVolume=volume,
        TradingVolumeTime=event.isoformat(),
        Buy1=dict(Price=bid, Qty=depth, Sign=sign, Time=event.isoformat()),
        Sell1=dict(Price=bid + 2, Qty=100, Time=event.isoformat(), Sign=sign),
    )
    if low is not None:
        book.update(LowPrice=low, LowPriceTime=event.isoformat())
    return received, book, dict(known_at=received.isoformat(), sample_id=h * 60 + m)


def held(**kwargs):
    state = risk.initial()
    pos = dict(
        code=CODE,
        sector="1234",
        shares=500,
        entry_date="2026-12-20",
        entry_price=1000,
        mark=1000,
        cost=501000,
        stop=980,
        target=1060,
        age=1,
        paper_reserved_qty=0,
        deferred=None,
    )
    pos.update(kwargs)
    state.update(positions={CODE: pos}, cash=base.INITIAL - pos["cost"], last_mark=SIGNAL)
    return state


def paper(state, *, buys=False, before=None, actions=None):
    data = sample_inputs([proposal()] if buys else [])
    if actions:
        data["company"].update(actions)
    doc = dict(
        data,
        **risk.decide(data, state, CFG),
        recorded_at=(before or moment(8, 17)).isoformat(),
        status="ready",
        version=VERSION,
        prospective=True,
        paper_only=True,
        previous=seal(state),
    )
    gate = None
    if buys:
        row = doc["orders"][0]
        gate = dict(
            target=DAY,
            decision=seal(doc),
            recorded_at=moment(8, 55).isoformat(),
            approved={
                CODE: dict(code=CODE, limit=1001, qty=row["order_qty"], group="10000", upper=1300)
            },
            denied={},
        )
    return doc, gate


def replay(state, rows, prices=None, *, actions=None):
    doc, gate = paper(state, buys=not state["positions"], actions=actions)
    return account.replay(
        Path("."), state, doc, gate, {CODE: prices or bar()}, CFG, reader=lambda *_: rows
    )


@pytest.fixture
def verified(monkeypatch):
    monkeypatch.setattr(sor, "check", lambda *_: moment(8, 51).isoformat())


@pytest.fixture
def book(tmp_path, monkeypatch):
    save(tmp_path / base.CONFIG, dict(enabled=True))
    monkeypatch.setattr(forward, "settings", lambda _: CFG)
    monkeypatch.setattr(report, "settings", lambda _: CFG)
    monkeypatch.setattr(forward, "calendar", lambda *_: [DAY, NEXT, "2027-01-06", "2027-01-07"])
    monkeypatch.setattr(sources, "sessions", lambda *_: (None, [SIGNAL], [DAY, NEXT]))
    monkeypatch.setattr(sources, "company_guards", lambda *_: sample_inputs()["company"])
    monkeypatch.setattr(account, "bars_for", lambda *_: ({CODE: bar()}, []))
    result = forward.prepare(
        tmp_path, clock=lambda: stamp("2027-01-02", 20), selector=lambda *a, **kw: sample_inputs()
    )
    assert result["preview_count"] == 0 and result["sessions"] == 0
    return tmp_path


def test_spec_paper_guard_and_private_parameters(tmp_path):
    conf = read(Path(__file__).resolve().parents[1] / base.CONFIG)
    assert seal(conf) == base.CONFIG_HASH
    assert conf["version"] == VERSION
    assert conf["capital"] == base.INITIAL == 5_000_000
    assert conf["paper_only"] and not conf["live_orders"] and not conf["margin"]
    assert conf["fee"] == conf["slip"] == 0.001
    assert KEY != "A" and START == "2027-01-04"
    save(tmp_path / base.CONFIG, conf)
    save(tmp_path / base.POLICY, CFG)
    with pytest.raises(ValueError, match="frozen_policy"):
        base.settings(tmp_path)
    save(tmp_path / base.CONFIG, dict(conf, live_orders=True))
    with pytest.raises(ValueError, match="configuration_changed"):
        base.settings(tmp_path)
    save(tmp_path / base.CONFIG, dict(conf, capital=10_000_000))
    with pytest.raises(ValueError, match="configuration_changed"):
        base.settings(tmp_path)
    for path in Path(base.__file__).parent.glob("*.py"):
        parsed = ast.parse(path.read_text(encoding="utf-8"))
        assert not [
            node
            for node in ast.walk(parsed)
            if isinstance(node, ast.Attribute)
            and node.attr in ("post", "delete", "send_order", "cancel_order", "put", "patch")
        ]
        assert not any(
            word in path.read_text(encoding="utf8").lower()
            for word in ("/sendorder", "/cancelorder", "/wallet", "/positions")
        )


def test_filing_fy_roll_unknown_and_split_guard():
    dates = pd.Index([f"2026-12-{i:02d}" for i in range(10, 19)])
    factor = pd.DataFrame(1.0, index=dates, columns=[CODE])
    factor.iloc[4, 0] = 0.5
    f = pd.DataFrame(
        [
            {k: "" for k in signal.FIN_FIELDS}
            | dict(
                Code=CODE,
                DiscDate=dates[i],
                DiscTime="15:30:00",
                DiscNo=str(i),
                Eq=1000,
                FNP=70,
                NxFNp=90,
                CurPerType=t,
                FDivAnn=d,
                NxFDivAnn=n,
            )
            for i, t, d, n in [
                (0, "1Q", 20, ""),
                (1, "FY", 20, 22),
                (4, "2Q", 27, ""),
                (5, "FY", 30, ""),
            ]
        ]
    )
    dv, roe = signal.filing_events(signal.disclosures(f), factor)
    assert list(dv.DiscNo) == ["1", "5"]
    assert dv.iloc[0].revision == pytest.approx(0.1)
    assert list(roe.roe) == pytest.approx([0.07, 0.09, 0.07, 0.09])
    m = signal.matrix(dv, "revision", factor, 2)
    assert pd.isna(m.iloc[4, 0]) and m.iloc[3, 0] == pytest.approx(0.1)
    # No future filing or split can affect the earlier prefix.
    earlier, _ = signal.filing_events(signal.disclosures(f.iloc[:2]), factor.iloc[:4])
    assert dv.iloc[0].revision == earlier.iloc[0].revision


def test_prices_lagged_median_and_population_volatility():
    px = pd.DataFrame({CODE: [105.0, 104.0, 100.0, 102.0, 101.0, 105.0]})
    vol = pd.DataFrame({CODE: [10, 20, 30, 10000, 20, 60]})
    f = signal.features(dict(H=px + 1, L=px - 2, C=px, Vo=vol, Va=vol * px), px * 0 + 1, CFG)
    assert f["rv"].iloc[-1, 0] == pytest.approx(2)
    assert f["hv"].iloc[-1, 0] == pytest.approx(
        np.std(np.diff(np.log([100.0, 102.0, 101.0, 105.0])))
    )
    assert f["clv"].iloc[-1, 0] == pytest.approx(2 / 3)
    assert f["prior"].iloc[-1, 0] == 101
    raw = pd.DataFrame({CODE: [2.0, 4.0, 6.0, np.nan, 10.0, 11.0, 12.0]})
    assert signal.atr(raw, 3).iloc[-1, 0] == pytest.approx(11)


def test_published_undetermined_date_and_future_record():
    raw = gzip.compress(("PubDate,Code,SchDate,FQName,FYE\n2026-12-30,12340,,1Q,0331\n").encode())
    rows = plan_f_sources.parse_day(raw, "earnings-date", SIGNAL)
    schedule = pd.DataFrame(rows + [dict(rows[0], PubDate=DAY, SchDate="2027-05-10")])
    f = pd.DataFrame([dict(Code=CODE, CurPerType="1Q", DiscDate="2026-01-01")])
    assert sources.earnings_guard(schedule, f, SIGNAL, [DAY, NEXT, "2027-01-06"], CFG) == {CODE}
    assert not sources.earnings_guard(schedule, f, DAY, [NEXT, "2027-01-06", "2027-01-07"], CFG)
    with pytest.raises(ValueError):
        plan_f_sources.parse_day(raw, "earnings-date", DAY)


def test_five_million_opening_balance_and_lot_limits(book):
    row = forward.snapshot(book)
    assert row["status"] == "waiting_first_gate"
    assert row["cash"] == row["nav"] == row["peak"] == 5_000_000
    assert row["capital"] == row["initial_capital"] == 5_000_000
    assert row["sessions"] == row["closed"] == row["reserved_cash"] == row["realized"] == 0
    assert not row["positions"] and row["max_drawdown_pct"] == 0
    terms = read(root(book) / "enrollment.json")
    assert terms["spec"] == base.SPEC and terms["config_hash"] == base.CONFIG_HASH
    cfg = dict(CFG, slot_frac=0.06)
    signals = [proposal(), dict(proposal("55550"), close=3000)]
    decision = risk.decide(sample_inputs(signals), risk.initial(), cfg)
    assert [order["order_qty"] for order in decision["orders"]] == [200]
    assert decision["reserved_cash"] == pytest.approx(300_000)
    assert [(r["code"], r["reason"]) for r in decision["rejected"]] == [
        ("55550", "LOT_OR_CAP_SHORTAGE")
    ]
    save(root(book) / "status.json", dict(row, capital=10_000_000))
    assert forward.snapshot(book)["status"] == "needs_review"


def test_rank_caps_risk_and_cash():
    candidates = [proposal(str(i) + "0", 0.10 + i / 100000, "one") for i in range(1000, 1005)]
    doc = risk.decide(sample_inputs(candidates), risk.initial(), CFG)
    assert [r["code"] for r in doc["orders"]] == ["10040", "10030"]
    assert {r["reason"] for r in doc["rejected"]} == {"SECTOR_CAP"}
    assert doc["reserved_cash"] <= 2 * CFG["slot_frac"] * base.INITIAL + 0.0001
    state = held(age=5)
    state["cash"] = 999
    deny = risk.decide(sample_inputs([proposal("99990")]), state, CFG)
    assert not deny["orders"] and deny["exits"][0]["deadline"] == "time"
    assert deny["rejected"][0]["reason"] == "cash_limit"


def test_buy_requires_gate_and_normal_auction(verified):
    previous = risk.initial()
    doc, _ = paper(previous, buys=True)
    absent = account.replay(
        Path("."), previous, doc, None, {CODE: bar()}, CFG, reader=lambda *_: pytest.fail("no gate")
    )
    assert absent["state"]["cash"] == base.INITIAL and absent["state"]["missed"] == 1
    result = replay(previous, [quote(depth=100, volume=6000), quote(9, 5, px=1001)])
    pos = result["state"]["positions"][CODE]
    assert pos["shares"] == 300 and result["orders"][0]["expired_qty"] == 200
    assert pos["cost"] == pytest.approx(300600)
    assert result["state"]["nav"] == pytest.approx(base.INITIAL - 300)
    assert result["reference_prices"][CODE]["09:05"]["price"] == 1001
    assert result["audit"]["max_diff_yen"] < 0.01
    assert not previous["positions"]


def test_reject_special_first_quote_later_normal_not_replacement(verified):
    result = replay(risk.initial(), [quote(sign="0103"), quote()])
    assert result["orders"][0]["fill_status"] == "PENDING_BOARD"
    assert not result["state"]["positions"]
    assert result["state"]["halt_active"] and result["state"]["reserved_cash"] > 0


def test_upper_locked_and_tiny_auction(verified):
    for quotes, prices in [
        ([quote(px=1300, opening=1300)], bar(O=1300, H=1300, L=1300, C=1300, UL=1)),
        ([quote(volume=500)], bar()),
    ]:
        result = replay(risk.initial(), quotes, prices)
        assert not result["state"]["positions"] and not result["state"]["reviews"]


def test_no_retroactive_gate_or_creation(verified):
    state = risk.initial()
    doc, gate = paper(state, buys=True, before=moment(9))
    with pytest.raises(ValueError, match="decision"):
        account.guard(state, doc, gate)
    doc, gate = paper(state, buys=True)
    gate["recorded_at"] = moment(9).isoformat()
    with pytest.raises(ValueError, match="gate"):
        account.guard(state, doc, gate)


def test_stop_minimum_slip_once_and_same_day_sell(verified):
    result = replay(
        risk.initial(), [quote(), quote(9, 1, px=980, bid=976, depth=400, low=980)], bar(L=970)
    )
    buy, sell = result["orders"]
    assert sell["slip_yen"] == 0 and sell["exec_price"] == 976
    assert buy["filled_qty"] == sell["filled_qty"] == 300
    assert result["state"]["positions"] == {} and result["state"]["closed"] == 1
    assert result["state"]["nav"] == pytest.approx(base.INITIAL + sell["net_pnl"])


def test_target_requires_strict_crossing(verified):
    exact = replay(held(), [], bar(H=1060))
    assert not exact["orders"]
    done = replay(held(), [quote(), quote(10, px=1061, bid=1060)], bar(H=1061))
    assert done["orders"][0]["exec_price"] == 1060
    missing = replay(held(), [quote()], bar(H=1061))
    assert missing["state"]["positions"][CODE]["paper_reserved_qty"] == 500
    assert missing["state"]["halt_active"]


def test_deferred_open_ignores_residual_depth_and_blocks_duplicate(verified):
    locked = replay(held(), [], bar(O=900, L=900, H=900, C=900, LL=1))
    assert locked["state"]["positions"][CODE]["deferred"] == "locked_stop"
    state = held(deferred="locked_stop")
    done = replay(state, [quote(depth=100)], bar(L=950))
    assert len(done["orders"]) == 1
    assert done["orders"][0]["filled_qty"] == 500 and done["orders"][0]["exec_price"] == 1000
    assert done["orders"][0]["slip_yen"] == pytest.approx(500)
    pending = replay(state, [quote(volume=200)], bar(L=950))
    assert pending["orders"][0]["fill_status"] == "PENDING_BOARD"
    assert pending["state"]["positions"][CODE]["paper_reserved_qty"] == 500
    repeated = held(deferred="locked_stop", paper_reserved_qty=500)
    result = replay(repeated, [quote()])
    assert not result["orders"] and result["state"]["closed"] == 0


def test_expiry_releases_only_for_a_subsequent_proven_exit(verified):
    rows = [
        quote(12, 30, open_hour=12),
        quote(13, px=975, bid=975, low=975, depth=900, open_hour=12),
    ]
    result = replay(held(deferred="locked_stop"), rows, bar(L=975))
    assert [o["fill_status"] for o in result["orders"]] == ["PAPER_EXPIRED", "FILLED"]
    assert result["orders"][1]["reason"] == "stop"
    assert result["state"]["closed"] == 1


def test_maturity_timed_exit_and_missing_close(verified):
    t = held(age=5)
    result = replay(t, [quote(), quote(15, 30, px=1001)])
    assert result["orders"][0]["reason"] == "time" and not result["state"]["positions"]
    no_auction = replay(t, [quote()])
    assert no_auction["state"]["halt_active"] and no_auction["state"]["positions"]


def test_split_and_unknown_action(verified):
    result = replay(
        held(), [], bar(O=500, H=505, L=495, C=500, AdjFactor=0.5), actions={"rights": [CODE]}
    )
    pos = result["state"]["positions"][CODE]
    assert (pos["shares"], pos["target"], pos["stop"]) == (1000, 530, 490)
    assert result["state"]["nav"] == pytest.approx(base.INITIAL - 1000)
    bad = replay(held(), [], bar(AdjFactor=0.73))
    assert bad["state"]["halt_active"] and bad["state"]["reviews"]
    pending = held(paper_reserved_qty=200)
    risk.split(pending["positions"][CODE], 0.5)
    assert pending["positions"][CODE]["paper_reserved_qty"] == 400


def test_no_cash_recycling_and_reconcile_tamper(verified):
    state = held(deferred="locked_stop")
    doc, _ = paper(state)
    data = replay(state, [quote()])
    broken = deepcopy(data["state"])
    broken["cash"] += 0.01
    with pytest.raises(ValueError, match="imbalance"):
        account.reconcile(state, broken, doc, data["orders"], data["evidence"], {}, CFG)
    data["orders"][0]["commission_yen"] += 4
    with pytest.raises(ValueError, match="charge"):
        account.reconcile(state, data["state"], doc, data["orders"], data["evidence"], {}, CFG)


def seed_evidence(project):
    from trading_system.kabu_study import tables

    folder = project / sor.FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(folder / "research.sqlite")) as db:
        tables(db)
        sor.schema(db)
        data = dict(
            primaryexchange={"Symbol": CODE[:4], "PrimaryExchange": 1},
            symbol=dict(
                Symbol=CODE[:4],
                Exchange=1,
                TradingUnit=100,
                PriceRangeGroup="10000",
                UpperLimit=1300,
                LowerLimit=700,
            ),
            regulations=dict(Symbol=CODE[:4], RegulationsInfo=[]),
        )
        refs = {}
        for label, raw in data.items():
            when = moment(8, 51).isoformat()
            buf = json.dumps(raw).encode()
            digest = hashlib.sha256(buf).hexdigest()
            db.execute(
                "INSERT INTO sor_responses VALUES(?,?,?,?,?,?)",
                (CODE[:4], label, when, 200, digest, buf),
            )
            refs[label] = dict(received_at=when, sha256=digest)
        db.execute(
            "INSERT INTO sor_checks VALUES(?,?,?)",
            (CODE[:4], moment(8, 52).isoformat(), json.dumps(dict(data, raw_refs=refs))),
        )
        for h, m in [(8, 54), (9, 0), (9, 5), (9, 15), (10, 0)]:
            at, board, _ = quote(h, m)
            if h == 8:
                board.update(
                    OpeningPrice=None,
                    CurrentPrice=None,
                    CurrentPriceTime=None,
                    OpeningPriceTime=None,
                )
                for side in ("Buy1", "Sell1"):
                    board[side]["Sign"] = "0107"
            db.execute(
                "INSERT INTO samples(symbol,operation,started_at,known_at,http_status,"
                "quality,raw_board_gzip) VALUES (?,?,?,?,?,?,?)",
                (
                    CODE[:4],
                    "board",
                    (at - timedelta(milliseconds=10)).isoformat(),
                    at.isoformat(),
                    200,
                    "observed_book",
                    gzip.compress(json.dumps(board).encode()),
                ),
            )
        db.commit()


def test_full_day_with_real_format_gate_and_idempotent_replay(book):
    from trading_system.research import forward_report_data

    seed_evidence(book)

    def select(*a, **kw):
        return sample_inputs([proposal()])

    assert not (root(book) / "sessions" / DAY / "decision.json").exists()
    result = forward.run(book, lambda: moment(8, 14), selector=select)
    assert result["status"] == "waiting_0815"
    result = forward.run(book, lambda: moment(8, 15), selector=select)
    assert result["candidate_count"] == 1 and result["order_count"] is None
    session = root(book) / "sessions" / DAY
    frozen = (session / "decision.json").read_bytes()
    assert bridge.watch(book, DAY, {"9999"}) == (["9999", "1234"], True)
    assert bridge.watch(book, DAY, {"9999"}, limit=1) == (["9999"], True)
    assert bridge.watch(book, DAY, {"9999"}, used={"0001"}, limit=2) == (["9999"], True)
    gate = forward.run(book, lambda: moment(8, 55), selector=lambda *_: pytest.fail("researched"))
    assert gate["order_count"] == 1 and gate["gate_errors"] == 0
    assert (session / "decision.json").read_bytes() == frozen
    assert not (session / "close.json").exists()
    result = forward.run(book, lambda: moment(18, 5))
    assert result["sessions"] == 1 and result["positions"][CODE]["shares"] == 300
    assert result["last_mark"] == DAY and result["next_entry"] == NEXT
    assert result["nav"] == pytest.approx(base.INITIAL - 300)
    assert result["status"] == "settled"
    assert plan_holdings.positions(book, KEY, result)[0]["entry_date"] == DAY
    saved = read(session / "close.json")
    assert set(saved["reference_prices"][CODE]) == {"09:05", "09:15", "10:00"}
    assert saved["audit"]["status"] == "verified"
    assert forward.run(book, lambda: moment(18, 12))["cash"] == result["cash"]
    assert forward.snapshot(book)["nav"] == result["nav"]
    reader = forward_report_data._Reader(book, moment(19, 0))
    state, trades, fees, _ = report.account(reader, base.SPEC, DAY, [])
    assert not trades and state["unrealized"] == pytest.approx(-300)
    assert sum(i["fee"] for i in fees) == pytest.approx(600)
    with closing(sqlite3.connect(root(book) / "journal.sqlite")) as db:
        assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 4


def test_preopen_absence_means_no_entry_real_ledger(book):
    result = forward.run(
        book, lambda: moment(22), selector=lambda *a, **kw: sample_inputs(day=NEXT, previous=DAY)
    )
    doc = read(root(book) / "sessions" / DAY / "decision.json")
    assert doc["status"] == "missed_preopen" and not doc["prospective"] and not doc["orders"]
    assert result["missed"] == 1 and result["nav"] == base.INITIAL
    assert not (root(book) / "sessions" / DAY / "gate.json").exists()


def test_missing_receipt_retries_without_false_zero(book):
    def missing(*a, **kw):
        raise plan_f_sources.MissingInput("原本未確認")

    at = forward.run(book, lambda: moment(8, 16), selector=missing)
    assert at["status"] == "waiting_for_inputs" and at["issue"] == "原本未確認"
    assert not (root(book) / "sessions" / DAY / "decision.json").exists()
    later = forward.run(book, lambda: moment(8, 31), selector=missing)
    assert later["status"] == "exits_only" and later["candidate_count"] is None
    assert not later["allow_entries"]


def test_zero_day_is_confirmed_and_desktop_can_read_it(book):
    wait = forward.run(book, lambda: moment(7, 45))
    assert wait["preview_count"] == 0 and wait["preview_target"] == DAY
    assert wait["preview_at"] == stamp("2027-01-02", 20).isoformat()
    assert not wait["allow_entries"] and "candidate_count" not in wait
    r = forward.run(book, lambda: moment(8, 16), selector=lambda *_: sample_inputs())
    assert r["candidate_count"] == 0 and r["decision_status"] == "ready"
    report_view = {"plans": {}}
    plan_forward.include_plan_e(book / "data/plan-forward", report_view)
    assert list(report_view["plans"]) == [KEY]
    assert plan_forward.brief_status(report_view)["plans"][KEY]["candidate_count"] == 0
    assert bridge.morning(book, DAY, moment(8, 21), SIGNAL, morning_readiness.boards) == (
        True,
        "判定済・買い候補 0件",
    )
    comp = candidate_preview.report(book, SIGNAL, DAY, moment(8, 21), {}, {}, {})
    assert comp["accounts"][KEY]["formal"] == "判定済 0件"
    assert not comp["rows"]
    settled = forward.run(book, lambda: moment(18, 5))
    assert settled["missed"] == 0 and settled["sessions"] == 1


def test_stops_never_authorize_new_purchases(book):
    path = root(book)
    (path / "STOP").touch()
    r = forward.run(book, lambda: moment(8, 15), selector=lambda *_: pytest.fail("stopped"))
    assert r["status"] == "operator_stop" and not r["allow_entries"]
    assert not read(path / "sessions" / DAY / "decision.json")["orders"]
    assert not plan_a_r4.trigger(book, clock=lambda: stamp("2027-01-03", 8, 15))


def test_delayed_selection_cannot_retrofill(book):
    time_now = [moment(8, 16)]

    def slow(*a, **kw):
        time_now[0] = moment(9, 2)
        return sample_inputs([proposal()])

    result = forward.run(book, lambda: time_now[0], selector=slow)
    assert result["status"] == "missed_preopen" and not result["picks"]


def test_digest_and_altered_record_halt_only_new_account(book):
    with closing(sqlite3.connect(root(book) / "journal.sqlite")) as db:
        db.execute("UPDATE events SET payload=? WHERE kind='enrollment'", (b"{}",))
        db.commit()
    row = forward.scheduled(book, clock=lambda: moment(8, 17))
    assert row["status"] == "needs_review" and not row["allow_entries"]
    assert (root(book) / "HALT.json").is_file()
    assert not (book / "data/plan-forward/STOP").exists()
    assert not (book / "data/plan-forward/accounts/A").exists()


def test_wrong_broker_evidence_and_late_quote(book):
    seed_evidence(book)
    docs, _ = paper(risk.initial(), buys=True)
    permit, denied = boards.authorize(book, docs, CFG)
    assert CODE in permit and not denied
    with closing(sqlite3.connect(book / sor.FOLDER / "research.sqlite")) as db:
        db.execute("UPDATE sor_responses SET raw=? WHERE operation='regulations'", (b"{}",))
        db.commit()
    permit, denied = boards.authorize(book, docs, CFG)
    assert permit == {} and denied[CODE] == "preopen_metadata_digest"


def test_empty_and_wrong_publication_are_not_valid_candidates():
    with pytest.raises(ValueError, match="delisting_header"):
        sources.parse_delistings(b"<html></html>")
    with pytest.raises(ValueError):
        plan_f_sources.parse_day(gzip.compress(b"PubDate,Code,SchDate\n"), "earnings-date", DAY)


def test_stopped_or_missing_signals_do_not_erase_held_exits():
    state = held(deferred="locked_stop")
    state["halt_active"] = True
    act = risk.decide(sample_inputs([proposal("45550")]), state, CFG)
    assert not act["orders"] and act["exits"][0]["opening"] == "locked_stop"
    assert act["watch_codes"] == [CODE]


def test_halt_drawdown_and_nonswitching_gate():
    state = risk.initial()
    state.update(cash=base.INITIAL * 0.87, closed=30, sessions=60)
    account.finish(state, DAY, [])
    assert state["halt_active"] and state["sample_ready"] and state["paper_only"]
    assert not state["ready_for_review"]
    assert not base.SPEC["live_orders"]


def test_constituent_failure_leaves_other_plans_running(book, monkeypatch):
    monkeypatch.setattr(forward, "run", lambda *_: (_ for _ in ()).throw(RuntimeError("private")))
    out = plan_a_r4.trigger(book, clock=lambda: moment(8, 25))
    assert out["status"] == "needs_review" and "private" not in str(out)


def test_cash_ex_dates_are_optional_and_do_not_change_legacy_rights(monkeypatch):
    from trading_system.research import shared_c_inputs as public

    dates = pd.DataFrame(
        [
            ["2026/12/30公表分", None, None],
            ["2027/1/4～2027/1/7", None, None],
            ["銘柄コード", "権利落日（普通取引）", "備考"],
            [CODE, DAY, "配当"],
            ["44440", DAY, "現金配当・株式分割"],
            ["55550", NEXT, "配当"],
            ["66660", DAY, "株主優待"],
        ]
    )
    monkeypatch.setattr(pd, "read_excel", lambda *a, **kw: dates)
    cash = set()
    assert public._ex_rights(b"", DAY, SIGNAL) == {"44440"}
    assert public._ex_rights(b"", DAY, SIGNAL, cash_dividends=cash) == {"44440"}
    assert cash == {CODE, "44440"}


def test_preopen_stop_is_latched_even_if_removed_after_open(book):
    seed_evidence(book)
    forward.run(book, lambda: moment(8, 16), selector=lambda *_: sample_inputs([proposal()]))
    assert forward.run(book, lambda: moment(8, 55))["order_count"] == 1
    marker = root(book) / "STOP"
    marker.touch()
    assert forward.run(book, lambda: moment(8, 57))["order_count"] == 0
    marker.unlink()
    result = forward.run(book, lambda: moment(18))
    settled = read(root(book) / "sessions" / DAY / "close.json")
    assert settled["entry_stop"]["observed_at"] == moment(8, 57).isoformat()
    assert settled["orders"][0]["reason"] == "operator_stop"
    assert result["missed"] == 1 and not result["positions"] and result["cash"] == base.INITIAL
    assert result["status"] == "missed_preopen"
    assert forward.run(book, lambda: moment(18, 3))["cash"] == base.INITIAL


def test_stop_created_after_open_does_not_remove_valid_fill(book):
    import os

    seed_evidence(book)
    forward.run(book, lambda: moment(8, 17), selector=lambda *_: sample_inputs([proposal()]))
    forward.run(book, lambda: moment(8, 56))
    marker = root(book) / "STOP"
    marker.touch()
    after = moment(10).timestamp()
    os.utime(marker, (after, after))
    base.remember_stop(book, DAY, moment(10))
    out = forward.run(book, lambda: moment(18))
    assert out["positions"][CODE]["shares"] == 300 and out["status"] == "operator_stop"


def test_partial_board_restriction_only_allows_stop_or_close(monkeypatch):
    def restricted(project, code, at, *args):
        if at.time() == moment(9).time():
            error = boards.BoardHold("sor_broker_restriction")
            error.checked_at = moment(8, 54).isoformat()
            raise error
        return moment(8, 54).isoformat()

    monkeypatch.setattr(sor, "check", restricted)
    state = held(deferred="locked_stop")
    result = replay(state, [quote(10, px=1061)], bar(H=1061))
    assert [o["fill_status"] for o in result["orders"]] == ["PAPER_NOT_SENT"]
    assert result["state"]["positions"][CODE]["paper_reserved_qty"] == 0
    assert not result["state"]["reviews"]
    result = replay(state, [quote(10, px=975, bid=975, low=975, depth=900)], bar(L=975))
    assert [o["fill_status"] for o in result["orders"]] == ["PAPER_NOT_SENT", "FILLED"]
    assert result["state"]["closed"] == 1
    assert not result["state"]["positions"]


def test_journal_repairs_projection_and_read_only_head_rejects_stale_state(book):
    forward.run(book, lambda: moment(8, 16), selector=lambda *_: sample_inputs())
    path = root(book) / "sessions" / DAY / "decision.json"
    before = read(path)
    save(path, dict(before, orders=[proposal()]))
    forward.run(book, lambda: moment(8, 26))
    assert read(path) == before
    head_path = root(book) / "head.json"
    current = read(head_path)
    save(head_path, dict(current, seq=1))
    assert forward.snapshot(book)["status"] == "needs_review"
    save(head_path, current)
    assert forward.snapshot(book)["status"] == "waiting_close"


def test_morning_missing_is_distinct_from_real_zero_at_close(book):
    result = forward.run(book, lambda: moment(18))
    assert result["status"] == "missed_preopen" and result["missed"] == 1
    assert result["issue"] and not result["allow_entries"] and "candidate_count" not in result


def test_first_day_v1_report_includes_previous_close_and_actual_holdings(book, monkeypatch):
    from trading_system.research import forward_report_data as data
    from trading_system.research.plan_e_cash_first import report as first
    from trading_system.research.plan_e_v2 import report as e_report

    save(book / "config/forward-plans.json", dict(plans=[]))
    for module in (e_report, first):
        monkeypatch.setattr(module, "selection", lambda *_: None)
    monkeypatch.setattr(data, "_calendar", lambda *_: ([SIGNAL, DAY, NEXT], NEXT))
    monkeypatch.setattr(
        data, "_topix", lambda _, days, now: {d: 100 if d == SIGNAL else 101 for d in days}
    )
    monkeypatch.setattr(
        data, "dated_inputs", lambda *_: ({CODE: [bar(Date=DAY)]}, {CODE: dict(CoName="試験")}, [])
    )
    seed_evidence(book)
    forward.run(book, lambda: moment(8, 17), selector=lambda *_: sample_inputs([proposal()]))
    forward.run(book, lambda: moment(8, 55))
    result = forward.run(book, lambda: moment(18))
    packet = data.build_report_packet(book, DAY, now=moment(22))
    row = packet["plans"][KEY]
    assert row["status"] == "complete", row["issues"]
    assert [p["date"] for p in row["realized_curve"]] == [SIGNAL, DAY]
    assert row["realized_curve"][-1]["topix_equity"] == pytest.approx(base.INITIAL * 1.01)
    assert row["nav"] == result["nav"] and row["holdings"][0]["shares"] == 300
    assert row["unrealized_jpy"] == pytest.approx(-300)
    assert row["fees"] == pytest.approx(600)
    assert not row["planned_buys"] and not row["closed_trades"]


def test_launch_strip_uses_real_time_and_keeps_zero_distinct(book):
    from trading_system.research.plan_a_r4 import desktop

    def at(when, probe=lambda _: False):
        return desktop.view(book, forward.snapshot(book), when, probe)

    before = at(stamp("2027-01-03", 19))
    assert before["label"] == "開始待ち" and "暫定 0件" in before["message"] and not before["warn"]
    assert "01/04 08:15" in before["message"]
    assert at(moment(8), lambda p: p.parent == root(book))["label"] == "口座処理中"
    assert at(moment(8, 40))["warn"] and at(moment(8, 50))["label"] == "判定記録なし"
    assert not (root(book) / "sessions" / DAY / "decision.json").exists()
    forward.run(book, lambda: moment(8, 17), selector=lambda *_: sample_inputs())
    assert at(moment(9, 1))["label"] == "判定済・候補0"
    assert "板取得不要" in at(moment(9, 1))["message"]
    assert at(moment(22, 16))["warn"]
    forward.run(book, lambda: moment(18))
    assert at(moment(19))["label"] == "精算済み"
    assert "模擬買い 0件・売り 0件" in at(moment(19))["details"]
    assert at(moment(11, day="2027-01-06"))["label"] == "更新遅れ"
    (root(book) / "STOP").touch()
    assert at(moment(19))["label"] == "新規停止中"


def test_launch_strip_board_authorization_is_not_a_trade(book):
    from trading_system.research.plan_a_r4 import desktop

    seed_evidence(book)
    stage = forward.run(
        book, lambda: moment(8, 17), selector=lambda *_: sample_inputs([proposal()])
    )

    def info(h, m, active):
        return desktop.view(book, stage, moment(h, m), lambda p: active and p.parent.name == "mufg")

    assert info(8, 50, False)["label"] == "板取得要確認"
    assert info(8, 50, True)["label"] == "板照合待ち"
    assert info(9, 5, True)["label"] == "板照合なし"
    stage = forward.run(book, lambda: moment(8, 55))
    assert info(9, 5, True)["label"] == "板照合済み"
    assert "約定は引け後" in info(9, 5, True)["message"]
    assert "通過 1件" in info(9, 5, True)["details"]
    assert info(10, 0, False)["warn"]
    stage = forward.run(book, lambda: moment(18))
    assert "模擬買い 1件" in info(19, 0, False)["details"]


def test_launch_strip_fails_closed_on_missing_or_future_data(tmp_path):
    from trading_system.research.plan_a_r4 import desktop

    plan = dict(base.SPEC, checked_at=moment(10).isoformat(), status="waiting_0815")

    def check():
        return desktop.view(tmp_path, plan, moment(8), lambda _: False)

    assert check()["label"] == "未登録"
    root(tmp_path).mkdir(parents=True)
    (root(tmp_path) / "journal.sqlite").touch()
    assert check()["label"] == "時刻を確認"
    plan.update(checked_at="invalid")
    assert check()["warn"]
    plan.update(checked_at=moment(7).isoformat(), halt_active=True, max_drawdown_pct=12.1)
    assert "12%" in check()["message"]


def test_v1_both_tabs_show_a_without_launching_or_changing_ledger(book, monkeypatch):
    import tkinter as tk

    from trading_system import desktop_launcher, plan_dashboard
    from trading_system.tk_startup import create_window

    monkeypatch.setattr(plan_dashboard.PlanDashboard, "on_startup", lambda self: self.refresh())
    monkeypatch.setattr(plan_dashboard, "spawn_catchup", lambda *_: pytest.fail("no worker"))
    monkeypatch.setattr(desktop_launcher.Launcher, "refresh", lambda self: None)
    monkeypatch.setattr(plan_dashboard, "present_specs", lambda _: plan_dashboard.SPECS)
    monkeypatch.setattr(plan_dashboard, "morning_check", lambda *_: ({}, "未観測"))
    monkeypatch.setattr(plan_dashboard.PlanDashboard, "refresh_holdings", lambda *_: None)
    monkeypatch.setattr(
        plan_dashboard,
        "datetime",
        type(
            "Today", (type(moment(8)),), {"now": staticmethod(lambda tz: stamp("2027-01-03", 10))}
        ),
    )
    digest = hashlib.sha256((root(book) / "journal.sqlite").read_bytes()).hexdigest()
    window = create_window(tk)
    window.withdraw()
    window.attributes("-alpha", 0)
    launcher = desktop_launcher.Launcher(window, book)
    try:
        window.deiconify()
        window.update()
        dash = launcher.plan_dashboard
        assert dash.accounts.get_children() == (KEY,)
        assert dash.accounts.set(KEY, "state") == "開始待ち"
        assert "01/04 08:15" in dash.plan_a_button.cget("text")
        dash.plan_a_button.invoke()
        window.update()
        assert dash.detail_open and "実発注なし" in dash.detail.get()
        assert "口座更新" in dash.detail.get()
        launcher.morning_due = float("inf")
        launcher.refresh_morning()
        assert "開始待ち" in launcher.morning_vars["a"].get()
        assert digest == hashlib.sha256((root(book) / "journal.sqlite").read_bytes()).hexdigest()
    finally:
        launcher.close()
