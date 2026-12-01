import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime

import pytest

from trading_system.research import c500_rakuten as rss

DAY = "2026-12-02"
CODE = "12340"


def at(clock):
    return f"{DAY}T{clock}+09:00"


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def policy(project, value="observed_non_special"):
    write(
        project / "config/forward-plans.json",
        dict(rakuten_board=dict(ordinary_quote_policy=value), plans=[]),
    )


def sample(project, clock="09:00:03", *, qty=100, bid=999, ask=1002, low=1000, **changes):
    fields = {
        "銘柄コード": "1234",
        "市場コード": "T",
        "市場名称": "東証",
        "現在日付": DAY,
        "現在値": low,
        "現在値詳細時刻": clock,
        "現在値フラグ": "",
        "始値": 1000,
        "始値詳細時刻": "09:00:00",
        "安値": low,
        "安値詳細時刻": clock,
        "最良買気配値": bid,
        "最良売気配値": ask,
        "最良買気配数量": qty,
        "最良売気配数量": qty,
        "最良買気配詳細時刻": clock,
        "最良売気配詳細時刻": clock,
        "特別買気配フラグ": "",
        "特別売気配フラグ": "",
        "_capture": dict(
            formula_verified=True,
            excel_ready=True,
            calculation_done=True,
            requested_symbol="1234.T",
            error_fields=[],
            quote_condition_coverage="special_only",
        ),
    }
    fields.update(changes)
    folder = project / "data/rss-panel"
    folder.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(folder / "research.sqlite")) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS rakuten_board_samples("
            "id INTEGER PRIMARY KEY, symbol TEXT, known_at TEXT, fields_json TEXT)"
        )
        db.execute(
            "INSERT INTO rakuten_board_samples(symbol,known_at,fields_json) VALUES(?,?,?)",
            (
                "1234",
                datetime.fromisoformat(at(clock)).astimezone(UTC).isoformat(),
                json.dumps(fields),
            ),
        )
        db.commit()


def instruction(label="買い#1(指値・寄付)", threshold=1010):
    return {
        "区分": label,
        "コード5桁": CODE,
        "株数": 200,
        "注文ID": "paper1",
        "指値または逆指値": threshold,
    }


def run(project, label="買い#1(指値・寄付)", threshold=1010, low=995, **kwargs):
    return rss.order(
        project, DAY, instruction(label, threshold), dict(O=1000, L=low), 5, 2, **kwargs
    )


def test_strict_default_counts_receipt_but_never_assumes_ordinary_quote(tmp_path):
    sample(tmp_path)
    with pytest.raises(ValueError, match="c500_rakuten_quote_condition_unverified"):
        run(tmp_path)
    got = rss.coverage(tmp_path, dict(target=DAY, native=dict(positions=[dict(code5=CODE)])))
    assert got["1234"]["sample_id"] == 1
    assert got["1234"]["source"] == rss.MODEL
    assert got["1234"]["issue"] == "quote_condition_unverified"
    assert got["1234"]["qualified"] is False


def test_approved_policy_partial_fill_and_post_buy_stop_share_engine(tmp_path):
    policy(tmp_path)
    sample(tmp_path)
    sample(tmp_path, "10:00:02", bid=985, ask=987, low=986, qty=200)
    fills, proof = run(tmp_path, low=986)
    assert [(f[0], f[1], f[2]) for f in fills] == [("BUY", 1002, 100), ("SELL", 985, 100)]
    assert [p["sample_id"] for p in proof] == [1, 2]
    assert all(p["source"] == rss.MODEL and p["ordinary_condition"] == "unverified" for p in proof)
    assert all(p["quote_condition_coverage"] == "special_only" for p in proof)
    assert all(len(p["sha256"]) == 64 for p in proof)
    assert "Sign" not in proof[0]
    got = rss.coverage(
        tmp_path, dict(target=DAY, picks=[dict(code=CODE)], native=dict(positions=[]))
    )
    assert got["1234"]["qualified"] is True


@pytest.mark.parametrize(
    "changes",
    [
        {"現在日付": "2026-12-01"},
        {"始値詳細時刻": "09:00"},
        {"始値詳細時刻": "09:00:04"},
    ],
)
def test_missing_previous_day_or_unproven_event_never_fills(tmp_path, changes):
    policy(tmp_path)
    sample(tmp_path, **changes)
    with pytest.raises(ValueError, match="c500_rakuten_open_missing"):
        run(tmp_path)


@pytest.mark.parametrize(
    "changes",
    [
        {"特別買気配フラグ": "S"},
        {"特別売気配フラグ": None},
        {"特別買気配フラグ": {"_excel_error": 2042, "text": "#N/A"}},
        {"特別売気配フラグ": "K"},
        {"最良売気配数量": "100"},
        {"最良買気配詳細時刻": "08:59:59"},
        {"最良買気配詳細時刻": "09:00:04"},
        {"最良買気配値": 1003},
    ],
)
def test_nonordinary_invalid_or_stale_book_is_never_a_fill(tmp_path, changes):
    policy(tmp_path)
    sample(tmp_path, **changes)
    with pytest.raises(ValueError, match="c500_rakuten_event_book_unavailable"):
        run(tmp_path)


@pytest.mark.parametrize(
    "changes",
    [
        {"銘柄コード": "5678"},
        {"市場コード": "JNX"},
        {"_capture": dict(requested_symbol="1234.JNX")},
    ],
)
def test_raw_identity_and_actual_requested_market_must_match(tmp_path, changes):
    policy(tmp_path)
    sample(tmp_path, **changes)
    with pytest.raises(ValueError, match="c500_rakuten_board_identity"):
        run(tmp_path)


def test_no_flags_and_excel_unready_are_not_known_blank(tmp_path):
    policy(tmp_path)
    sample(
        tmp_path,
        _capture=dict(
            formula_verified=True,
            excel_ready=False,
            calculation_done=False,
            requested_symbol="1234.T",
            error_fields=[],
        ),
    )
    with pytest.raises(ValueError, match="snapshot_unverified"):
        run(tmp_path)
    with closing(sqlite3.connect(tmp_path / "data/rss-panel/research.sqlite")) as db:
        data = json.loads(db.execute("SELECT fields_json FROM rakuten_board_samples").fetchone()[0])
        del data["特別買気配フラグ"]
        data["_capture"].update(excel_ready=True, calculation_done=True)
        db.execute("UPDATE rakuten_board_samples SET fields_json=?", (json.dumps(data),))
        db.commit()
    with pytest.raises(ValueError, match="event_book_unavailable"):
        run(tmp_path)


def test_depth_no_fill_and_unresolved_are_explicit(tmp_path):
    policy(tmp_path)
    with pytest.raises(ValueError, match="data_unavailable"):
        run(tmp_path)
    sample(tmp_path)
    assert run(tmp_path, threshold=1001)[1][0]["outcome"] == "ask_above_limit"
    with pytest.raises(ValueError, match="exit_depth_insufficient"):
        run(tmp_path, label="売り(成行・寄付)")
    with pytest.raises(ValueError, match="stop_unresolved"):
        run(tmp_path, low=980)
    fills, proof = run(tmp_path)
    assert fills[0][2] == 100 and proof[-1]["outcome"] == "stop_not_reached"


def test_post_buy_running_low_and_fixed_floor(tmp_path):
    policy(tmp_path)
    sample(tmp_path, low=890)
    sample(tmp_path, "09:00:10", low=910, 安値=890, 安値詳細時刻="09:00:01")
    sample(tmp_path, "09:00:30", bid=898, ask=901, low=900)
    fills, proof = rss.order(
        tmp_path, DAY, instruction(), dict(O=1000, L=890), 180, 2, hard_stop_loss_pct=0.10
    )
    assert [(f[0], f[1], f[2]) for f in fills] == [("BUY", 1002, 100), ("SELL", 898, 100)]
    assert [p["sample_id"] for p in proof] == [1, 3]


def test_jst_query_includes_utc_previous_date_and_excludes_adjacent_day(tmp_path):
    policy(tmp_path)
    sample(tmp_path)
    with closing(sqlite3.connect(tmp_path / "data/rss-panel/research.sqlite")) as db:
        row = db.execute("SELECT symbol,fields_json FROM rakuten_board_samples").fetchone()
        for timestamp in ("2026-12-01T23:59:59+09:00", "2026-12-03T09:00:00+09:00"):
            db.execute(
                "INSERT INTO rakuten_board_samples(symbol,known_at,fields_json) VALUES(?,?,?)",
                (row[0], timestamp, row[1]),
            )
        db.commit()
    assert [ref["sample_id"] for _, _, ref in rss.snapshots(tmp_path, DAY, CODE)] == [1]


def test_union_prioritizes_both_accounts_before_all_ranked_without_cap(tmp_path):
    keys = ["C500R", "C500R_SL10"]
    write(
        tmp_path / "config/forward-plans.json",
        dict(
            plans=[
                dict(id=k, adapter="plan_c500", stage="active", execution_model=rss.MODEL)
                for k in keys
            ]
        ),
    )
    for key, held in zip(keys, ["12340", "56780"], strict=True):
        write(
            tmp_path / "data/plan-forward/accounts" / key / "sessions" / DAY / "decision.json",
            dict(
                target=DAY,
                strategy="c500-topix25-sector3-v1",
                native=dict(positions=[dict(code5=held)]),
                orders=[{"コード5桁": "72030"}],
                ranked=[dict(code=f"{i}0") for i in range(2000, 2070)],
            ),
        )
    codes = rss.capture_codes(tmp_path, DAY)
    assert codes[:3] == ["1234", "7203", "5678"]
    assert len(codes) == 73 and codes[-1] == "2069" and rss.enabled(tmp_path)


def test_empty_orders_still_retain_per_symbol_capture_absence(tmp_path):
    got = rss.coverage(
        tmp_path, dict(target=DAY, native=dict(positions=[]), ranked=[dict(code=CODE)], orders=[])
    )
    assert got["1234"]["qualified"] is False
    assert got["1234"]["source"] == rss.MODEL
    assert "data_unavailable" in got["1234"]["issue"]


@pytest.mark.parametrize("flag", ["H", "L"])
def test_current_price_high_low_flag_is_audit_only(tmp_path, flag):
    policy(tmp_path)
    sample(tmp_path, 現在値フラグ=flag)
    fills, proof = run(tmp_path)
    assert fills[0][0] == "BUY" and proof[0]["current_price_flag"] == flag


def test_policy_is_read_once_for_order_and_its_evidence(tmp_path, monkeypatch):
    sample(tmp_path)
    sample(tmp_path, "09:00:10")
    calls = []

    def get_policy(_):
        calls.append(1)
        return "observed_non_special" if len(calls) == 1 else "strict"

    monkeypatch.setattr(rss, "quote_policy", get_policy)
    fills, proof = run(tmp_path)
    assert len(calls) == 1 and fills[0][0] == "BUY"
    assert all(p["ordinary_quote_policy"] == "observed_non_special" for p in proof)


def test_historical_cancelled_and_other_day_pending_orders_are_not_targets(tmp_path):
    decision = dict(
        target=DAY,
        native=dict(
            positions=[],
            pending_orders=[
                dict(code5="56780", target_trade_date="2026-12-01", status="OPEN"),
                dict(code5="90120", target_trade_date=DAY, status="CANCELLED"),
                dict(code5=CODE, target_trade_date=DAY, status="OPEN"),
            ],
        ),
    )
    assert rss.watch_codes(decision) == ["1234"]


@pytest.mark.parametrize("raw", [1234, 1234.0])
def test_exact_numeric_raw_identity_is_supported_without_bool_coercion(tmp_path, raw):
    policy(tmp_path)
    sample(tmp_path, 銘柄コード=raw)
    assert run(tmp_path)[0][0][0] == "BUY"


def test_rebound_subscription_is_not_usable_until_next_poll(tmp_path):
    policy(tmp_path)
    sample(
        tmp_path,
        _capture=dict(
            formula_verified=True,
            excel_ready=True,
            calculation_done=True,
            requested_symbol="1234.T",
            error_fields=[],
            subscription_changed=True,
        ),
    )
    with pytest.raises(ValueError, match="snapshot_unverified"):
        run(tmp_path)


def test_live_excel_value2_date_and_detailed_second_fraction(tmp_path):
    from datetime import date

    policy(tmp_path)
    serial = (date.fromisoformat(DAY) - date(1899, 12, 30)).days
    sample(
        tmp_path,
        現在日付=serial,
        始値詳細時刻=9 / 24,
        現在値詳細時刻=(9 * 3600 + 3) / 86400,
        最良買気配詳細時刻=(9 * 3600 + 3) / 86400,
        最良売気配詳細時刻=(9 * 3600 + 3) / 86400,
    )
    assert run(tmp_path)[0][0][0] == "BUY"


def test_invalid_raw_receipt_still_has_auditable_coverage(tmp_path):
    sample(tmp_path)
    with closing(sqlite3.connect(tmp_path / "data/rss-panel/research.sqlite")) as db:
        db.execute("UPDATE rakuten_board_samples SET fields_json='invalid JSON'")
        db.commit()
    got = rss.coverage(tmp_path, dict(target=DAY, picks=[dict(code=CODE)]))["1234"]
    assert got["sample_id"] == 1 and got["qualified"] is False
    assert "data_unavailable" in got["issue"]


def test_live_single_space_special_flags_are_documented_blanks(tmp_path):
    policy(tmp_path)
    sample(tmp_path, 銘柄コード=1234, 特別買気配フラグ=" ", 特別売気配フラグ=" ")
    fills, proof = run(tmp_path)
    assert fills[0][0] == "BUY"
    assert proof[0]["special_quote_flags"] == {"特別買気配フラグ": " ", "特別売気配フラグ": " "}


@pytest.mark.parametrize("error_key", ["特別売気配フラグ", "最良売気配数量", "最良買気配詳細時刻"])
def test_first_valid_open_with_bad_book_is_never_replaced_by_later_book(tmp_path, error_key):
    policy(tmp_path)
    sample(
        tmp_path,
        _capture=dict(
            formula_verified=True,
            excel_ready=True,
            calculation_done=True,
            requested_symbol="1234.T",
            error_fields=[error_key],
        ),
    )
    sample(tmp_path, "09:00:10", bid=999, ask=1001)
    with pytest.raises(ValueError, match="c500_rakuten_event_book_unavailable"):
        run(tmp_path)
    first = next(rss.snapshots(tmp_path, DAY, CODE))[1]
    assert rss.shared.receipt(first, "OpeningPrice", datetime.fromisoformat(at("09:00:03")), DAY)


def test_held_stop_with_missing_open_is_not_skipped_to_recovery(tmp_path):
    policy(tmp_path)
    sample(tmp_path, "10:00:00", low=980, 始値=None, 始値詳細時刻=None)
    sample(tmp_path, "10:00:10", low=995)
    with pytest.raises(ValueError, match="c500_rakuten_stop_event_open_unverified"):
        run(tmp_path, label="保有継続(逆指値設定)", threshold=990, low=980)


@pytest.mark.parametrize("error_key", ["現在日付", "銘柄コード", "市場コード"])
def test_contradictory_trust_errors_cannot_disappear_from_replay(tmp_path, error_key):
    policy(tmp_path)
    sample(
        tmp_path,
        _capture=dict(
            formula_verified=True,
            excel_ready=True,
            calculation_done=True,
            requested_symbol="1234.T",
            error_fields=[error_key],
        ),
    )
    sample(tmp_path, "09:00:10")
    with pytest.raises(ValueError, match="(market_date_unverified|board_identity)"):
        run(tmp_path)


def test_delayed_open_without_a_trade_can_wait_for_first_actual_open(tmp_path):
    policy(tmp_path)
    sample(
        tmp_path,
        始値=None,
        始値詳細時刻=None,
        安値=None,
        安値詳細時刻=None,
        現在値=None,
        現在値詳細時刻=None,
    )
    sample(tmp_path, "09:00:10")
    fills, proof = run(tmp_path)
    assert fills[0][0] == "BUY" and proof[0]["sample_id"] == 2


def test_unverified_current_day_event_holds_before_later_valid_capture(tmp_path):
    policy(tmp_path)
    sample(
        tmp_path,
        _capture=dict(
            formula_verified=False,
            excel_ready=True,
            calculation_done=True,
            requested_symbol="1234.T",
            error_fields=[],
        ),
    )
    sample(tmp_path, "09:00:10")
    with pytest.raises(ValueError, match="snapshot_unverified"):
        run(tmp_path)
