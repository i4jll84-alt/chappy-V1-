import json
import sqlite3
from datetime import datetime
from decimal import Decimal as D

from trading_system import paper_market as market
from trading_system import paper_monitor as monitor

NOW = datetime(2026, 12, 1, 9, 15, tzinfo=market.JST)


def holding(key="A", **changes):
    row = dict(
        plan=key,
        code="123A0",
        shares=D(100),
        entry_price=D(1000),
        entry_date="2026-11-27",
        acquisition_cost=D(100050),
        holding_date="2026-11-30",
        current_price=D(999),
        price_date="2026-11-30",
        name="銘柄",
        note="",
    )
    return {**row, **changes}


def test_price_and_fee_inclusive_profit_have_separate_bases():
    price = market.Quote(D("1010.5"), NOW, "楽天RSS")
    a, b = holding(), holding("B", shares=D(200), entry_price=D(1020), acquisition_cost=D(204050))
    feeds = {"123A0": price}
    assert market.latest_quote(a, feeds) == price
    diff, net, pct = market.valuation(a, price)
    assert (diff, net) == (D("10.5"), D(1000))
    assert pct == net / D(100050) * 100
    assert market.valuation(b, price)[:2] == (D("-9.5"), D(-1950))
    split = holding(note="分割・併合あり（取得時価格）")
    assert market.valuation(split, price) == (None, net, pct)
    states = {
        "A": (1, "2026-11-30"),
        "B": (1, "2026-11-30"),
        "C500": (0, "2026-11-30"),
        "C500M": (None, None),
    }
    totals = market.account_totals(states, [a, b], feeds, NOW)
    assert totals["A"] == (net, pct, 1)
    assert totals["B"][0] == D(-1950)
    assert totals["C500"] == (0, None, 0)
    assert totals["C500M"] == (None, None, 0)
    close = market.latest_quote(a)
    assert market.price_status(close, NOW) == "保存終値"
    assert market.account_totals(states, [a, b], {"123A0": close}, NOW)["A"] == (None, None, 0)
    assert market.valuation(holding(holding_date="2026-12-01"), close) == (None, None, None)


def test_quotes_accept_market_time_only_and_label_stale():
    payload = {
        "123A0": ["2026/12/01", "09:14:59", 1010.5],
        "34560": ["2026/12/01", "09:16:00", 200],
        "56780": ["2026/12/01", "08:50:00", 300],
        "67890": ["2026/12/01", "09:10:00", 400],
        "bad": ["2026/12/01", "09:00:00", 500],
    }
    quotes = market.rss_quotes(payload, NOW)
    assert set(quotes) == {"123A0", "67890"}
    assert market.price_status(quotes["123A0"], NOW) == "直近約定"
    assert market.price_status(quotes["67890"], NOW) == "90秒超・最終約定"
    assert market.price_status(quotes["123A0"], NOW.replace(hour=12, minute=0)) == "昼休み"


def test_board_checks_both_market_and_receipt_times(tmp_path):
    root = tmp_path / "data/rss-panel"
    root.mkdir(parents=True)
    with sqlite3.connect(root / "research.sqlite") as db:
        db.execute(
            "CREATE TABLE rakuten_board_samples ("
            "id INTEGER PRIMARY KEY,symbol,known_at,fields_json)"
        )
        for code, minute, received in (("123A", 13, 14), ("3456", 16, 14), ("5678", 14, 18)):
            fields = {
                "銘柄コード": code,
                "市場コード": "T",
                "現在日付": "2026-12-01",
                "現在値": 100,
                "現在値詳細時刻": f"09:{minute}:00",
                "_capture": dict(
                    requested_symbol=code + ".T",
                    formula_verified=True,
                    excel_ready=True,
                    calculation_done=True,
                    error_fields=[],
                ),
            }
            db.execute(
                "INSERT INTO rakuten_board_samples VALUES(NULL,?,?,?)",
                (code, f"2026-12-01T00:{received}:00+00:00", json.dumps(fields)),
            )
    result = market.board_quotes(tmp_path, ["123A0", "34560", "56780"], NOW)
    assert set(result) == {"123A0"}
    assert result["123A0"].source == "楽天RSS保存値"
    new = market.Quote(D(110), NOW, "楽天RSS")
    assert market.latest_quote(holding(), result, {"123A0": new}) == new


def test_legacy_mufg_database_is_not_an_active_holdings_fallback(tmp_path):
    root = tmp_path / "data/mufg-panel"
    root.mkdir(parents=True)
    with sqlite3.connect(root / "research.sqlite") as db:
        db.execute("CREATE TABLE samples (id INTEGER PRIMARY KEY,symbol,price)")
        db.execute("INSERT INTO samples VALUES(1,'123A',9999)")
    assert market.board_quotes(tmp_path, ["123A0"], NOW) == {}


def test_candles_keep_gaps_reject_conflicts_and_exclude_future():
    def bar(day, clock, close):
        return [day, clock, 100, 105, 98, close]

    rows = [
        bar("2026/11/30", "15:30", 101),
        bar("2026/12/01", "09:00", 102),
        bar("2026/12/01", "09:05", 103),
        bar("2026/12/01", "09:05", 104),
        bar("2026/12/01", "09:10", 101),
        bar("2026/12/01", "09:11", 102),
        bar("2026/12/01", "09:15", 106),
        bar("2026/12/01", "09:20", 102),
    ]
    assert [b[0].minute for b in market.candles(rows, "5M", NOW)] == [0, 10]
    rows.extend([bar("2026/12/01", "12:00", 102), bar("2026/12/01", "12:30", 104)])
    bars = market.candles(rows, "15M", NOW.replace(hour=13))
    assert [b[0].strftime("%H:%M") for b in bars] == ["09:00", "12:30"]


def test_only_booked_fills_are_displayed(tmp_path):
    from datetime import timedelta

    day = NOW.date().isoformat()
    before = NOW - timedelta(seconds=1)
    a = {"date": day, "code": "123A0", "shares": "100", "price": "321.5"}
    b = {"exec_date": day, "code": "123A0", "shares": 100, "price": 322}
    for key, records, expected in (
        (
            "A",
            {"events": [dict(a, action=k) for k in ("BUY", "SKIP", "SELL_TIME", "WRITEOFF")]},
            ["買い約定", "売り約定"],
        ),
        (
            "B",
            {"modeled_executions": [dict(b, side="BUY"), dict(b, side="SELL")]},
            ["買い約定", "売り約定"],
        ),
        ("C500", {"modeled_executions": []}, []),
        ("C500M", {"modeled_executions": [dict(b, side="BUY")]}, ["買い約定"]),
    ):
        root = tmp_path / "data/plan-forward/accounts" / key / "sessions" / day
        root.mkdir(parents=True)
        (root / "decision.json").write_text(json.dumps({"orders": [dict(b, side="BUY")]}))
        assert market.session_fills(tmp_path, key, day, NOW) is None
        close = dict(target=day, account={"last_mark": day}, recorded_at=NOW.isoformat(), **records)
        (root / "close.json").write_text(json.dumps(close))
        assert market.session_fills(tmp_path, key, day, before) is None
        assert [r[1] for r in market.session_fills(tmp_path, key, day, NOW)] == expected
    assert market.entry_status(holding(), NOW) == "買い約定 11/27"
    for row in (
        holding(entry_date=None),
        holding(entry_date=day),
        holding(shares=0),
        holding(entry_price=None),
    ):
        assert market.entry_status(row, NOW) == "未確認"


def test_monitor_switches_account_and_clears_previous_symbol_and_period(tmp_path, monkeypatch):
    from trading_system.tk_startup import create_window

    monkeypatch.setattr(monitor.MonitorWorker, "start", lambda self: None)
    root = create_window(monitor.tk)
    try:
        view = monitor.Monitor(root, tmp_path)
        rows = [holding(), holding("B", code="34560")]
        bars = market.candles([["2026/12/01", "09:00", 100, 105, 98, 104]], "5M", NOW)
        view.data = dict(
            rows=rows,
            states={
                "A": (1, "2026-11-30"),
                "B": (1, "2026-11-30"),
                "C500": (0, "2026-11-30"),
                "C500M": (None, None),
            },
            fills={
                "A": [("123A", "買い約定", 100, 1000)],
                "B": [("3456", "売り約定", 100, 1250)],
                "C500": [],
                "C500M": None,
            },
            prices={"34560": market.Quote(D(1100), NOW, "楽天RSS")},
            feed=None,
            subscribed=0,
            issue="",
            now=NOW,
            selected=("123A0", "5M"),
            bars=bars,
        )
        view.render()
        root.update()
        assert len(view.table.get_children()) == 2
        assert view.points and view.worker.selection == ("123A0", "5M")
        assert view.table.set("A/123A0", "fill") == "買い約定 11/27"
        assert len(view.fills.get_children()) == 2
        root.tk.call(view.table.heading("source", "command"))
        assert view.table.get_children() == ("A/123A0", "B/34560")
        view.sort_button.focus_force()
        root.update()
        view.sort_button.event_generate("<Down>")
        root.update()
        assert view.source_descending is True
        assert view.table.get_children() == ("B/34560", "A/123A0")
        assert view.table.selection() == ("A/123A0",)
        view.render()
        assert view.table.get_children() == ("B/34560", "A/123A0")
        view.sort_button.event_generate("<Up>")
        root.update()
        assert view.table.get_children() == ("A/123A0", "B/34560")
        view.period.set("15M")
        view.select()
        assert not view.points
        view.account.set("B")
        view.render()
        assert view.worker.selection == ("34560", "15M")
        assert view.fills.item(view.fills.get_children()[0], "values")[3] == "売り約定"
        assert not view.points
        view.account.set("C500")
        view.render()
        assert "0件" in view.fill_note.get()
        assert "保有なし" in view.title.get() and not view.table.get_children()
        view.account.set("C500M")
        view.render()
        assert "記録未確認" in view.fill_note.get()
        assert "ご確認" in view.title.get()
    finally:
        root.destroy()
