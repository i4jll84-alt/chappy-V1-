import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from trading_system import kabu_study
from trading_system.research import c500_mufg as board
from trading_system.research import plan_b_v21 as v21
from trading_system.research import plan_c500, v21_runtime
from trading_system.research.swing_forward import read, signature, write

DAY = "2026-11-30"
CODE = "12340"


def at(clock):
    return f"{DAY}T{clock}+09:00"


def sample(project, clock, *, bid=999, ask=1002, qty=100, low=1000, **changes):
    when = at(clock)
    data = dict(
        Symbol=CODE[:4],
        Exchange=1,
        CurrentPrice=low,
        CurrentPriceTime=when,
        OpeningPrice=1000,
        OpeningPriceTime=at("09:00:00"),
        LowPrice=low,
        LowPriceTime=when,
        Buy1=dict(Price=bid, Qty=qty, Time=when, Sign="0101"),
        Sell1=dict(Price=ask, Qty=qty, Time=when, Sign="0101"),
    )
    data.update(changes)
    stamp = datetime.fromisoformat(when).astimezone(UTC).isoformat()
    folder = project / "data/mufg-panel"
    folder.mkdir(parents=True, exist_ok=True)
    record = dict(
        http_status=200,
        code=CODE[:4],
        operation="board",
        read_started_at=stamp,
        read_completed_at=stamp,
        outcome="ok",
        reason=None,
    )
    with closing(sqlite3.connect(folder / "research.sqlite")) as db:
        kabu_study.tables(db)
        kabu_study.store_sample(db, record, json.dumps(data).encode())


def instruction(label="買い#1(指値・寄付)", threshold=1010):
    return {
        "区分": label,
        "コード5桁": CODE,
        "株数": 200,
        "注文ID": "paper1",
        "指値または逆指値": threshold,
    }


def test_real_collector_to_native_ledger_via_c500_daily_entry_point(tmp_path, monkeypatch):
    engine = v21_runtime.engine_root(Path(__file__).resolve().parents[1])
    if not (engine / "daily_runner.py").is_file():
        pytest.skip("local verified V21 engine is not installed")
    monkeypatch.setattr(v21_runtime, "engine_root", lambda _: engine)
    books = tmp_path / "data/plan-forward/accounts"
    daily_book, book = books / "C500", books / "C500M"
    start, capital = "2026-11-27", 5_000_000
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    native = v21_runtime.initial_native(tmp_path, scratch, capital)
    prev = dict(
        native=native,
        account=v21.snapshot(native, capital, {}, 0, start),
        strategy=plan_c500.VERSION,
    )
    previous_hash = signature(prev)
    write(book / "initial.json", prev)
    write(daily_book / "initial.json", prev)
    native["pending_orders"].append(
        dict(
            order_id="paper1",
            code5=CODE,
            disp_code=CODE[:4],
            name="test",
            selection_date=start,
            target_trade_date=DAY,
            selection_close=1000,
            selection_atr14=5,
            limit_price=1010,
            ordered_shares=200,
            remaining_shares=200,
            filled_shares=0,
            status="OPEN",
            sector33_code="0050",
        )
    )
    decision = dict(
        strategy=plan_c500.VERSION,
        target=DAY,
        status="ready",
        cutoff=at("08:00:00"),
        recorded_at=at("08:00:01"),
        previous_sha256=previous_hash,
        orders=[instruction()],
        native=native,
        picks=[dict(code=CODE, sector33_code="0050")],
    )
    folder = book / "sessions" / DAY
    write(folder / "decision.json", decision)
    daily_folder = daily_book / "sessions" / DAY
    write(daily_folder / "decision.json", decision)

    def window(project, signal, now):
        if signal != start:
            raise ValueError("end of fixture")
        return [start], DAY

    monkeypatch.setattr(v21_runtime, "session_window", window)
    bars = {CODE: [dict(AdjFactor=1, O=1000, H=1004, L=986, C=999)]}
    monkeypatch.setattr(v21, "dated_inputs", lambda *args: (bars, {}, []))
    now = datetime.fromisoformat(at("22:00:00"))

    def advance(ledger):
        return plan_c500.advance(
            tmp_path,
            ledger,
            start=start,
            capital=capital,
            now=now,
            **plan_c500.account_options({"id": ledger.name}),
        )

    assert advance(book)["status"] == "needs_review"
    assert not (folder / "close.json").exists()
    assert advance(daily_book)["execution_model"] == "daily_bar_v1"
    daily_close = read(daily_folder / "close.json")
    assert daily_close["execution_model"] == "daily_bar_v1"
    assert "broker_observations" not in daily_close
    assert [(e["side"], e["shares"], e["price"]) for e in daily_close["modeled_executions"]] == [
        ("BUY", 200, 1001),
        ("SELL", 200, 990.009),
    ]
    sample(tmp_path, "09:00:03")
    sample(tmp_path, "10:00:02", bid=985, ask=987, low=986, qty=200)
    for _ in range(2):
        got = advance(book)
        advance(daily_book)
        assert read(daily_folder / "close.json") == daily_close
        assert got["capital_allocation"]["operating_cap"] == 8_500_000
        assert got["capital_allocation"]["operating_capital"] == got["nav"]
        assert got["execution_model"] == board.MODEL
        assert got["last_broker_session"] == DAY
        assert got["broker_symbols_requested"] == got["broker_symbols_observed"] == 1
        close = read(folder / "close.json")
        executions = close["modeled_executions"]
        assert [(x["side"], x["shares"], x["price"]) for x in executions] == [
            ("BUY", 100, 1002),
            ("SELL", 100, 985),
        ]
        assert close["account"]["cash"] == pytest.approx(
            5_000_000 - 1700 - sum(f["fee"] for f in close["fees"])
        )
        assert close["account"]["positions"] == {}
        assert len(close["broker_observations"]["1234"]["sha256"]) == 64
        assert [r["sample_id"] for r in close["execution_evidence"][CODE]] == [1, 2]
        assert close["previous_sha256"] == previous_hash
        if _ == 0:
            original = (folder / "close.json").read_bytes()
        else:
            assert (folder / "close.json").read_bytes() == original


@pytest.mark.parametrize(
    ("clock", "override"),
    [
        ("09:01:01", {}),
        ("09:00:05", {"Buy1": {"Time": at("08:59:59"), "Sign": "0101", "Price": 990, "Qty": 100}}),
        ("09:00:05", {"Buy1": {"Time": at("09:00:06"), "Sign": "0101", "Price": 990, "Qty": 100}}),
        (
            "09:00:05",
            {"Sell1": {"Time": at("09:00:01"), "Sign": "0102", "Price": 1000, "Qty": 100}},
        ),
        ("09:00:05", {"Buy1": {"Time": at("09:00:01"), "Sign": "0101", "Price": 1015, "Qty": 100}}),
    ],
)
def test_first_event_with_missing_or_stale_book_never_uses_later_book(tmp_path, clock, override):
    sample(tmp_path, clock, **override)
    sample(tmp_path, "09:01:20")
    with pytest.raises(ValueError, match="event_book_unavailable"):
        board.order(tmp_path, DAY, instruction(), dict(O=1000, L=995), 5, 2)


def test_missing_capture_and_unobserved_stop_hold_the_account(tmp_path):
    with pytest.raises(ValueError, match="data_unavailable"):
        board.order(tmp_path, DAY, instruction(), dict(O=1000, L=980), 5, 2)
    sample(tmp_path, "09:00:30")
    with pytest.raises(ValueError, match="stop_unresolved"):
        board.order(tmp_path, DAY, instruction(), dict(O=1000, L=980), 5, 2)
    with pytest.raises(ValueError, match="exit_depth_insufficient"):
        board.order(tmp_path, DAY, instruction("売り(成行・寄付)"), dict(O=1000, L=980), None, 2)
    assert (
        board.order(tmp_path, DAY, instruction(threshold=1001), dict(O=1000, L=990), 5, 2)[0] == []
    )


def test_c500_watchlist_keeps_shared_panel_and_records_every_omission(tmp_path):
    base = [str(i) for i in range(1000, 1031)]
    assert board.capture_list(tmp_path, DAY, base) == (base, [], False)
    wanted = [*range(1031, 1052), 1000]
    decision = dict(
        strategy=plan_c500.VERSION,
        target=DAY,
        native=dict(positions=[]),
        ranked=[dict(code=f"{i}0") for i in wanted],
    )
    source = tmp_path / "data/plan-forward/accounts"
    write(source / "C500/sessions" / DAY / "decision.json", decision)
    assert board.capture_list(tmp_path, DAY, base) == (base, [], False)
    write(source / "C500M/sessions" / DAY / "decision.json", decision)
    allowed, omitted, frozen = board.capture_list(tmp_path, DAY, base)
    assert frozen and allowed == [str(i) for i in range(1000, 1050)]
    assert omitted == ["1050", "1051"]


def test_collector_requests_c500_alongside_shared_panel_with_a_single_token(tmp_path):
    import httpx

    from trading_system.brokers.mufg_esmart.market_data import Client

    now = datetime.fromisoformat(at("08:30:00"))
    base = ["7203", *[str(i) for i in range(1000, 1030)]]
    write(tmp_path / "data/rss-panel/panel.json", dict(version=1, symbols=[s + ".T" for s in base]))
    write(
        tmp_path / "data/plan-forward/accounts/C500M/sessions" / DAY / "decision.json",
        dict(
            strategy=plan_c500.VERSION,
            target=DAY,
            native=dict(positions=[]),
            ranked=[dict(code=CODE)],
        ),
    )
    requested = []

    def backend(req):
        requested.append((req.method, req.url.path))
        if req.url.path.endswith("/token"):
            return httpx.Response(200, json=dict(ResultCode=0, Token="fixture-token"))
        return httpx.Response(200, json=dict(Symbol=req.url.path.split("/")[-1][:4], Exchange=1))

    kabu_study.run(
        tmp_path,
        int(now.timestamp() * 1e9),
        "none",
        one_pass=True,
        clock=lambda: now,
        sleep=lambda _: None,
        prompt=lambda *_, **kw: "fixture1",
        listener_ready=lambda: True,
        client_factory=lambda password, **kw: Client(
            password, transport_factory=lambda: httpx.MockTransport(backend), **kw
        ),
    )
    assert requested == [
        ("POST", "/kabusapi/token"),
        *[("GET", f"/kabusapi/board/{s}@1") for s in [*base, CODE[:4]]],
    ]
    status = read(tmp_path / "data/mufg-panel/status.json")
    assert status["target_symbols"] == status["board_reads"] == 32
    assert not status["c500_capacity_omissions"]


@pytest.mark.parametrize(("rate", "expected_stop"), [(0.20, 800.8), (0.10, 900.9)])
def test_hard_floor_daily_cash_and_following_gap(tmp_path, rate, expected_stop):
    project = Path(__file__).resolve().parents[1]
    if not (v21_runtime.engine_root(project) / "daily_runner.py").is_file():
        pytest.skip("verified local reference engine unavailable")
    cap = 3_000_000
    native = v21_runtime.initial_native(project, tmp_path, cap)
    previous = dict(account=v21.snapshot(native, cap, {}, 0, "2026-11-27"))
    native["pending_orders"].append(
        dict(
            order_id="paper1",
            code5=CODE,
            disp_code=CODE[:4],
            name="test",
            selection_date="2026-11-27",
            target_trade_date=DAY,
            selection_close=1000,
            selection_atr14=180,
            limit_price=1010,
            ordered_shares=200,
            remaining_shares=200,
            filled_shares=0,
            status="OPEN",
        )
    )
    d = dict(target=DAY, native=native, orders=[instruction()], hard_stop_loss_pct=rate)
    bar = dict(AdjFactor=1, O=1000, H=1010, L=expected_stop, C=1003)
    result = v21.simulate(project, tmp_path, d, cap, {CODE: bar}, previous, False)
    sold = round(expected_stop * 0.999, 4)
    assert [x["price"] for x in result["modeled_executions"]] == [1001, sold]
    assert result["trades"][0]["exit_reason"] == f"stop_loss_hard_{rate * 100:g}pct"
    fees = sum(round(10 + px * 200 * 0.0005, 4) for px in (1001, sold))
    assert sum(f["fee"] for f in result["fees"]) == pytest.approx(fees, abs=0.0001)
    assert result["account"]["cash"] == pytest.approx(cap + 200 * (sold - 1001) - fees, abs=0.0002)
    carry = v21.simulate(
        project, tmp_path, d, cap, {CODE: dict(bar, L=expected_stop + 1)}, previous, False
    )
    pos = carry["native"]["positions"][0]
    assert pos["stop_price"] == pos["hard_stop"] == expected_stop and pos["atr_stop_price"] == 641
    assert (
        plan_c500.capital_allocation(carry["account"]["nav"], carry["account"]["cash"])[
            "available_for_buys"
        ]
        == carry["account"]["cash"]
    )
    from trading_system.research import v21_stops

    row = instruction("保有継続(逆指値設定)", 641)
    pos["stop_price"] = pos["atr_stop_price"]
    v21_stops.apply_positions(carry["native"], [row], rate)
    assert row["指値または逆指値"] == expected_stop
    next_day = dict(
        target="2026-12-01", native=carry["native"], orders=[row], hard_stop_loss_pct=rate
    )
    close = v21.simulate(
        project, tmp_path, next_day, cap, {CODE: dict(bar, O=760, L=750, C=770)}, carry, False
    )
    assert close["trades"][0]["exit_price"] == 759.24
    assert close["trades"][0]["exit_reason"] == result["trades"][0]["exit_reason"]
    pos["stop_price"] = 1011
    v21_stops.apply_positions(carry["native"], [row], rate)
    assert row["指値または逆指値"] == 1011 and row["stop_reason"] == "stop_loss_atr"


def test_board_hard_floor_uses_actual_partial_fill_and_subsequent_trade(tmp_path):
    sample(tmp_path, "09:00:05", low=890)
    sample(tmp_path, "09:00:10", low=910, LowPrice=890, LowPriceTime=at("09:00:01"))
    sample(tmp_path, "09:00:30", bid=898, ask=901, low=900)
    fills, proof = board.order(
        tmp_path, DAY, instruction(), dict(O=1000, L=890), 180, 2, hard_stop_loss_pct=0.10
    )
    assert [(f[0], f[1], f[2]) for f in fills] == [("BUY", 1002, 100), ("SELL", 898, 100)]
    assert [p["sample_id"] for p in proof] == [1, 3]
    fills, _ = board.order(tmp_path, DAY, instruction(), dict(O=1000, L=890), 180, 2)
    assert [f[0] for f in fills] == ["BUY"]


def test_capped_board_account_books_partial_fill_fees_and_exit_reason(tmp_path, monkeypatch):
    engine = v21_runtime.engine_root(Path(__file__).resolve().parents[1])
    if not (engine / "daily_runner.py").is_file():
        pytest.skip("verified local reference engine unavailable")
    monkeypatch.setattr(v21_runtime, "engine_root", lambda _: engine)
    cap = 5_000_000
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    native = v21_runtime.initial_native(tmp_path, scratch, cap)
    prev = dict(account=v21.snapshot(native, cap, {}, 0, "2026-11-27"))
    native["pending_orders"].append(
        dict(
            order_id="paper1",
            code5=CODE,
            disp_code=CODE[:4],
            name="test",
            selection_date="2026-11-27",
            target_trade_date=DAY,
            selection_close=1000,
            selection_atr14=180,
            limit_price=1010,
            ordered_shares=200,
            remaining_shares=200,
            filled_shares=0,
            status="OPEN",
        )
    )
    decision = dict(target=DAY, native=native, orders=[instruction()], hard_stop_loss_pct=0.10)
    daily = dict(AdjFactor=1, O=1000, H=1020, L=900, C=950)
    sample(tmp_path, "09:00:02", ask=1002, qty=100)
    sample(tmp_path, "10:00:00", bid=898, ask=901, low=900)
    closed = v21.simulate(
        tmp_path, scratch, decision, cap, {CODE: daily}, prev, False, broker=board
    )
    assert closed["trades"][0]["exit_reason"] == "stop_loss_hard_10pct"
    assert [(r["price"], r["shares"]) for r in closed["modeled_executions"]] == [
        (1002, 100),
        (898, 100),
    ]
    assert sum(f["fee"] for f in closed["fees"]) == pytest.approx(115)
    assert closed["account"]["cash"] == pytest.approx(cap - 10400 - 115)
    assert closed["account"]["positions"] == {}


def test_board_collector_unions_both_accounts_and_waits_for_second_decision(tmp_path):
    keys = ["C500M", "C500M_SL10"]
    cfg = {
        "plans": [
            dict(id=k, adapter="plan_c500", execution_model=board.MODEL, stage="active")
            for k in keys
        ]
    }
    write(tmp_path / "config/forward-plans.json", cfg)
    books = tmp_path / "data/plan-forward/accounts"
    for key, code in zip(keys, ["12340", "56780"], strict=True):
        write(
            books / key / "sessions" / DAY / "decision.json",
            dict(
                target=DAY,
                strategy=plan_c500.VERSION,
                native=dict(positions=[dict(code5=code)]),
                picks=[dict(code="72030")],
            ),
        )
        allowed, omitted, frozen = board.capture_list(tmp_path, DAY, ["7203"])
        assert not omitted and frozen == (key == keys[-1])
    assert allowed == ["7203", "1234", "5678"]
