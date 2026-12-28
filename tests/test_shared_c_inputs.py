"""Information timing and research-formula regressions for shared C inputs."""

import hashlib
import io
import json
from datetime import datetime, timedelta

import httpx
import numpy as np
import pandas as pd
import pytest

from trading_system.research import shared_c_inputs as inputs

SIGNAL = "2026-12-02"
TARGET = "2026-12-03"
CUTOFF = datetime.fromisoformat(TARGET + "T08:15:00+09:00")


def market(split=False):
    days = pd.bdate_range(end=SIGNAL, periods=200).strftime("%Y-%m-%d").tolist()
    frame = pd.DataFrame(
        dict(
            Date=days,
            Code="72030",
            O=1000.0,
            H=1010.0,
            L=990.0,
            C=1000.0,
            Vo=100.0,
            Va=100000.0,
            AdjFactor=1.0,
            ExRT="",
            UL=0.0,
            LL=0.0,
        )
    )
    if split:
        frame.loc[199, ["O", "H", "L", "C", "AdjFactor"]] *= 0.5
        frame.loc[199, "Vo"] *= 2
    master = pd.DataFrame([dict(Code="72030", Date=SIGNAL, ProdCat="011", Mkt="0111", S33="3050")])
    return days, frame, master


def workbook(rows=(), publication=SIGNAL):
    data = [
        ["2026/12/2公表分"],
        ["対象期間：2026/12/2～2026/12/16"],
        [],
        [
            "基準日",
            "（実質上）基準日",
            "権利落日\n（普通取引）",
            "権利落日\n(その他の取引)",
            "銘柄コード",
            "銘柄略称",
            "市場",
            "備考",
            "更新フラグ",
        ],
        *[
            [
                pd.Timestamp(TARGET),
                pd.Timestamp(TARGET),
                pd.Timestamp(day),
                pd.Timestamp(TARGET),
                code,
                "テスト",
                "プライム市場",
                note,
                None,
            ]
            for day, code, note in rows
        ],
    ]
    data[0] = [f"{int(publication[:4])}/{int(publication[5:7])}/{int(publication[8:])}公表分"]
    out = io.BytesIO()
    pd.DataFrame(data).to_excel(out, index=False, header=False)
    return out.getvalue()


def designation(end="-", current=False):
    fields = ["2026/11/27", "テスト", "7203", "プライム"]
    fields += ["詳細", "備考"] if current else [end, "監理銘柄指定", "備考"]
    header = "指定年月日" + ("" if current else "解除年月日")
    return (
        header + "<table><tr>" + "".join(f"<td>{x}</td>" for x in fields) + "</tr></table>"
    ).encode()


def public_fixture(project, *, released=False, observed=None, rows=()):
    folder = project / inputs.PUBLIC / "fixture"
    folder.mkdir(parents=True)
    observed = observed or CUTOFF - timedelta(hours=1)
    files = [
        (
            "supervision-history",
            inputs.SUPERVISION + "01.html",
            designation(TARGET.replace("-", "/") if released else "-"),
        ),
        ("supervision-current", inputs.SUPERVISION + "index.html", designation(current=True)),
        (
            "ex-rights",
            "https://www.jpx.co.jp/listing/others/ex-rights/a/20261202.xls",
            workbook(rows),
        ),
    ]
    sources = []
    for i, (label, url, body) in enumerate(files):
        path = f"{i}.raw"
        (folder / path).write_bytes(body)
        sources.append(
            dict(
                label=label,
                url=url,
                path=path,
                sha256=hashlib.sha256(body).hexdigest(),
                observed_at=observed.isoformat(),
                available_at=(observed + timedelta(seconds=1)).isoformat(),
            )
        )
    manifest = folder / "manifest.json"
    manifest.write_text(
        json.dumps(
            dict(
                state="complete",
                completed_at=(observed + timedelta(seconds=2)).isoformat(),
                sources=sources,
            )
        )
    )
    return folder, sources


def test_split_features_use_signal_nominal_units_without_false_drop():
    days, bars, master = market(split=True)
    row = inputs._features(bars, days, master).iloc[0]
    assert row.Close == 500
    assert row.SMA200 == 500
    assert row.Prev_Close == 500
    assert row.Prev_Avg_Vol5 == 200
    assert row.ATR14 == pytest.approx(10)
    assert row.Ret20 == 0
    assert row.Turnover == 100000
    assert row.Avg_Turnover20 == 100000
    assert row.IsExRightsDay
    assert row.IsEligible


@pytest.mark.parametrize("direction,expected", [(1, 100), (-1, 0)])
def test_simple_rsi_extremes_and_sample_bollinger(direction, expected):
    days, bars, master = market()
    bars["C"] = 1000 + direction * np.arange(200)
    bars["O"] = bars.C
    bars["H"], bars["L"] = bars.C + 10, bars.C - 10
    row = inputs._features(bars, days, master).iloc[0]
    prior = bars.C.iloc[-21:-1]
    assert row.RSI5 == expected
    assert row.Prev_BB_Lower2 == pytest.approx(prior.mean() - 2 * prior.std(ddof=1))


def test_missing_recent_close_stays_missing_in_required_indicators():
    days, bars, master = market()
    bars.loc[195, "C"] = np.nan
    row = inputs._features(bars, days, master).iloc[0]
    assert row.IsEligible
    assert pd.isna(row.SMA5)
    assert pd.isna(row.SMA20)
    assert pd.isna(row.SMA200)
    assert "PriceHistoryComplete21" not in row


@pytest.mark.parametrize("field,offset", [("O", 195), ("O", 199 - 20), ("Vo", 199 - 25)])
def test_unused_historical_fields_do_not_add_universe_exclusions(field, offset):
    days, bars, master = market()
    baseline = inputs._features(bars, days, master).iloc[0]
    bars.loc[offset, field] = np.nan
    actual = inputs._features(bars, days, master).iloc[0]
    assert actual.IsEligible
    pd.testing.assert_series_equal(actual, baseline)


def test_ex_rights_reads_explicit_date_and_separates_dividends():
    body = workbook(
        [
            (TARGET, "72030", "分割"),
            (TARGET, "67580", "配当"),
            (TARGET, "281A0", "新株予約権無償割当"),
            (SIGNAL, "83060", "併合"),
            (TARGET, "11110", "株主優待"),
            (TARGET, "11120", "現金配当・株主優待・総会"),
            (TARGET, "11130", "併合"),
        ]
    )
    assert inputs._ex_rights(body, TARGET, SIGNAL) == {"72030", "281A0", "11130"}
    with pytest.raises(ValueError, match="publication_mismatch"):
        inputs._ex_rights(body, TARGET, "2026-12-01")
    with pytest.raises(ValueError, match="outside_coverage"):
        inputs._ex_rights(body, "2026-12-17", SIGNAL)


def test_supervision_release_boundary_and_current_do_not_resurrect_history(tmp_path):
    public_fixture(tmp_path, released=True)
    blocked, ex = inputs._public(tmp_path, SIGNAL, TARGET, CUTOFF, [])
    assert blocked == set()
    assert ex == set()


def test_public_raw_tampering_is_rejected(tmp_path):
    folder, _ = public_fixture(tmp_path)
    (folder / "0.raw").write_bytes(b"changed")
    with pytest.raises(ValueError, match="入力原本の検証失敗"):
        inputs._public(tmp_path, SIGNAL, TARGET, CUTOFF, [])


def test_late_public_receipt_cannot_repair_morning(tmp_path):
    public_fixture(tmp_path, observed=CUTOFF + timedelta(seconds=1))
    with pytest.raises(ValueError, match="no_timely_jpx"):
        inputs._public(tmp_path, SIGNAL, TARGET, CUTOFF, [])


def test_capture_only_follows_official_link_and_retains_hashes(tmp_path):
    sheet = workbook()

    def handler(request):
        if request.url.path.endswith("index.html") and "ex-rights" in request.url.path:
            body = b'<a href="/listing/others/ex-rights/files/20261202.xls">Excel</a>'
        elif request.url.path.endswith(".xls"):
            body = sheet
        else:
            body = designation(current=request.url.path.endswith("index.html"))
        return httpx.Response(200, content=body, request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        manifest = inputs.capture_public(tmp_path, client=client)
    meta = json.loads(manifest.read_bytes())
    assert len(meta["sources"]) == 4
    for row in meta["sources"]:
        assert (
            hashlib.sha256((manifest.parent / row["path"]).read_bytes()).hexdigest()
            == row["sha256"]
        )
        assert datetime.fromisoformat(row["observed_at"]) < datetime.fromisoformat(
            row["available_at"]
        )
        assert row["source_published_at"] is None


def test_prepare_caps_all_inputs_at_0815_and_never_reads_target_bars(monkeypatch, tmp_path):
    days, bars, master = market()
    calls = []

    class Source:
        def calendar(self, first, last):
            return [SIGNAL, TARGET]

        def evidence(self):
            return []

        def table(self, name, first, last):
            calls.append((name, first, last))
            assert name == "index" and last == SIGNAL
            return pd.DataFrame(dict(Date=days[-25:], C=np.arange(25) + 1000))

    def load(project, day, cutoff):
        assert day == SIGNAL and cutoff == CUTOFF
        return Source(), days, bars, master

    def credit(project, signal, target, previous, cutoff, refs):
        assert (signal, target, previous, cutoff) == (SIGNAL, TARGET, days[-2], CUTOFF)
        a = pd.DataFrame([dict(Code="72030", MarginLoan=0.0, StockLoan=100.0, Restriction="")])
        return a, a.copy()

    monkeypatch.setattr(inputs, "_market", load)
    monkeypatch.setattr(inputs, "_credit", credit)
    monkeypatch.setattr(inputs, "_public", lambda *args: (set(), {"72030"}))
    frame, today, prev, topix_ok, ex, refs = inputs.prepare(
        tmp_path, SIGNAL, TARGET, CUTOFF + timedelta(hours=8)
    )
    assert topix_ok and ex == {"72030"}
    assert today.MarginLoan.iloc[0] == prev.MarginLoan.iloc[0] == 0
    assert frame.IsExRightsDay.all()
    assert calls == [("index", days[-25], SIGNAL)]


def test_missing_public_is_explicit_even_when_other_inputs_ready(monkeypatch, tmp_path):
    days, bars, master = market()

    class Source:
        def calendar(self, *args):
            return [SIGNAL, TARGET]

        def evidence(self):
            return []

        def table(self, *args):
            return pd.DataFrame(dict(Date=days[-25:], C=np.arange(25) + 1000))

    monkeypatch.setattr(inputs, "_market", lambda *args: (Source(), days, bars, master))
    monkeypatch.setattr(inputs, "_credit", lambda *args: (pd.DataFrame(), pd.DataFrame()))
    with pytest.raises(inputs.InputUnavailable, match="no_timely_jpx") as error:
        inputs.prepare(tmp_path, SIGNAL, TARGET, CUTOFF)
    assert error.value.reasons == ["no_timely_jpx_public_receipt"]


def test_close_evaluation_is_forbidden_in_morning(tmp_path):
    with pytest.raises(inputs.InputUnavailable, match="post_close"):
        inputs.close_frame(tmp_path, TARGET, CUTOFF, ["72030"])


def test_close_preserves_explicit_no_trade_and_factor(monkeypatch, tmp_path):
    days, bars, master = market()
    bars.loc[199, ["O", "H", "L", "C", "Vo"]] = np.nan

    class Source:
        def evidence(self):
            return [{"dataset": "test"}]

    monkeypatch.setattr(inputs, "_market", lambda *args: (Source(), days, bars, master))
    close = datetime.fromisoformat(SIGNAL + "T17:00:00+09:00")
    frame = inputs.close_frame(tmp_path, SIGNAL, close, ["72030"])
    assert frame[["Open", "High", "Low", "Close"]].isna().all().all()
    assert frame.Factor.iloc[0] == 1
    assert not frame.IsLimitDownLock.iloc[0]
    assert frame.attrs["no_trade_codes"] == ["72030"]


def test_close_rejects_partial_ohlc_and_missing_tracked_symbol(monkeypatch, tmp_path):
    days, bars, master = market()

    class Source:
        def evidence(self):
            return []

    monkeypatch.setattr(inputs, "_market", lambda *args: (Source(), days, bars, master))
    close = datetime.fromisoformat(SIGNAL + "T17:00:00+09:00")
    with pytest.raises(inputs.InputUnavailable, match="tracked_close_missing:67580"):
        inputs.close_frame(tmp_path, SIGNAL, close, ["67580"])
    bars.loc[199, "H"] = np.nan
    with pytest.raises(inputs.InputUnavailable, match="tracked_close_invalid:72030"):
        inputs.close_frame(tmp_path, SIGNAL, close, ["72030"])


@pytest.mark.parametrize("failure", [OSError("missing archive"), ValueError("invalid archive")])
def test_all_market_failures_are_explicit_ledger_holds(monkeypatch, tmp_path, failure):
    def missing(*args):
        raise failure

    monkeypatch.setattr(inputs, "_market", missing)
    with pytest.raises(inputs.InputUnavailable, match="prepare_unavailable"):
        inputs.prepare(tmp_path, SIGNAL, TARGET, CUTOFF)
    close = datetime.fromisoformat(SIGNAL + "T17:00:00+09:00")
    with pytest.raises(inputs.InputUnavailable, match="close_unavailable"):
        inputs.close_frame(tmp_path, SIGNAL, close, ["72030"])


@pytest.mark.parametrize("flag,column", [("LL", "IsLimitDownLock"), ("UL", "IsLimitUpLock")])
def test_lock_requires_daily_limit_flag_and_flat_ohlc(flag, column):
    days, bars, master = market()
    bars.loc[199, ["O", "H", "L", "C"]] = 900
    bars.loc[199, flag] = 1
    assert inputs._features(bars, days, master).iloc[0][column]
    bars.loc[199, "H"] = 901
    assert not inputs._features(bars, days, master).iloc[0][column]


def test_credit_keeps_both_balance_dates_and_as_received_status(monkeypatch, tmp_path):
    previous = "2026-12-01"
    for day in (SIGNAL, previous):
        (tmp_path / (day + ".json")).write_text(json.dumps({"hashes": {"all.csv": "test"}}))

    def source(project, target, day, cutoff):
        path = project / (day + ".json")
        return dict(
            date=day,
            observed_at=(CUTOFF - timedelta(hours=1)).isoformat(),
            available_at=(CUTOFF - timedelta(minutes=59)).isoformat(),
            manifest=path.name,
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        )

    raw = pd.DataFrame(
        [
            {
                "市場区分": "東証",
                "銘柄コード": "7203",
                "融資残高（株）": "0",
                "貸株残高（株）": "100",
                "制限措置等": "",
            }
        ]
    )
    monkeypatch.setattr(inputs.forward_jsf, "latest_source", source)
    monkeypatch.setattr(inputs.v21_jsf, "read_archive_day", lambda *args: raw.copy())
    refs = []
    today, prev = inputs._credit(tmp_path, SIGNAL, TARGET, previous, CUTOFF, refs)
    assert today.attrs["balance_date"] == SIGNAL
    assert prev.attrs["balance_date"] == previous
    assert (
        today.attrs["paired_balance_dates"]
        == prev.attrs["paired_balance_dates"]
        == [SIGNAL, previous]
    )
    assert today.attrs["receipt_cutoff"] == CUTOFF.isoformat()
    assert "preliminary_not_verified_final" in today.attrs["finality"]
    assert today.MarginLoan.iloc[0] == prev.MarginLoan.iloc[0] == 0
    assert len(refs) == 2


def test_jpx_other_quarantine_is_separate_from_explicit_actions(tmp_path):
    rows = [
        (TARGET, "83060", "その他"),
        (TARGET, "83060", "そ の 他"),
        (TARGET, "10000", "配当"),
        (TARGET, "20000", "分割・その他"),
        (TARGET, "30000", "その他／配当"),
        (SIGNAL, "40000", "その他"),
    ]
    public_fixture(tmp_path, rows=rows)
    other, refs = {}, []
    unrelated = []
    _, explicit = inputs._public(
        tmp_path, SIGNAL, TARGET, CUTOFF, refs, {"83060", "20000"}, unrelated, other
    )
    assert unrelated == [{"code": "30000", "note": "その他／配当"}]
    assert explicit == {"20000"}
    assert other == {"83060": {"その他"}, "20000": {"分割・その他"}, "30000": {"その他／配当"}}
    assert any(r["label"] == "ex-rights" and r["sha256"] for r in refs)


@pytest.mark.parametrize("note", ["その他・未確認", "その他不明", "その他／", "新分類"])
def test_opt_in_does_not_guess_additional_labels(note):
    with pytest.raises(ValueError, match="jpx_ex_rights_unknown_kind:72030"):
        inputs._ex_rights(workbook([(TARGET, "72030", note)]), TARGET, SIGNAL, {"72030"}, [], {})


@pytest.mark.parametrize("kind", ["その他", "未確認権利", "分割・その他"])
def test_unknown_public_rights_kind_is_a_hold_never_an_assumed_cancellation(kind):
    body = workbook([(TARGET, "72030", kind)])
    with pytest.raises(ValueError, match="jpx_ex_rights_unknown_kind:72030"):
        inputs._ex_rights(body, TARGET, SIGNAL)
    # A non-stock outside the declared strategy universe is not a reason to
    # block eligible ordinary stocks. Its category is not guessed either.
    unrelated = []
    assert inputs._ex_rights(body, TARGET, SIGNAL, {"67580"}, unrelated) == set()
    assert unrelated == [{"code": "72030", "note": kind}]
    with pytest.raises(ValueError, match="jpx_ex_rights_unknown_kind:72030"):
        inputs._ex_rights(body, TARGET, SIGNAL, {"72030"}, [])


@pytest.mark.parametrize(
    "kind", ["分割", "株式無償割当て", "株式併合", "ライツ・イシュー", "株式分割・配当"]
)
def test_public_rights_only_explicit_share_or_subscription_actions_cancel(kind):
    assert inputs._ex_rights(workbook([(TARGET, "72030", kind)]), TARGET, SIGNAL) == {"72030"}


@pytest.mark.parametrize(
    "exrt,expected",
    [(None, False), ("", False), ("0", False), ("1", True), ("2", True), ("3", True)],
)
def test_daily_exrt_matches_official_corporate_action_types(exrt, expected):
    days, bars, master = market()
    bars.loc[199, "ExRT"] = exrt
    assert bool(inputs._features(bars, days, master).iloc[0].IsExRightsDay) == expected


def test_unknown_daily_exrt_is_explicitly_unavailable():
    days, bars, master = market()
    bars.loc[199, "ExRT"] = "4"
    with pytest.raises(ValueError, match="unknown_jquants_ex_right_type"):
        inputs._features(bars, days, master)


def test_topix_only_missing_leaves_d_market_inputs_available(monkeypatch, tmp_path):
    days, bars, master = market()

    class Source:
        def calendar(self, *args):
            return [SIGNAL, TARGET]

        def evidence(self):
            return []

        def table(self, *args):
            raise OSError("topix page missing")

    monkeypatch.setattr(inputs, "_market", lambda *args: (Source(), days, bars, master))
    monkeypatch.setattr(inputs, "_credit", lambda *args: (pd.DataFrame(), pd.DataFrame()))
    monkeypatch.setattr(inputs, "_public", lambda *args: (set(), set()))
    frame, today, prev, topix_ok, ex, refs = inputs.prepare(tmp_path, SIGNAL, TARGET, CUTOFF)
    assert len(frame) == 1 and frame.IsEligible.all()
    assert not topix_ok
    assert refs == [
        dict(
            dataset="topix",
            state="unavailable",
            reason="topix page missing",
            signal_date=SIGNAL,
            blocked_strategy="B1-A",
            d_screen_available=True,
        )
    ]


def test_market_daily_prices_do_not_require_topix_pages(monkeypatch, tmp_path):
    rec = dict(
        completed_at=SIGNAL + "T17:00:00+09:00",
        daily_manifest=str(tmp_path / "manifest.json"),
        jobs={"master": {"job_id": "master"}},
    )
    receipt = tmp_path / "daily-snapshots" / SIGNAL / "last_collection.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text(json.dumps(rec))
    (tmp_path / "manifest.json").write_text(json.dumps({"pages": []}))
    source = object.__new__(inputs.MarketSources)
    source.root, source.cutoff, source.receipts, source.refs = tmp_path, CUTOFF, {SIGNAL: rec}, {}
    monkeypatch.setattr(
        inputs,
        "dated_inputs",
        lambda *args: ({"72030": [{"Code": "72030"}]}, {"72030": {"Code": "72030"}}, []),
    )

    def index_must_not_be_read(*args):
        raise AssertionError("TOPIX is B-only and must be read on demand")

    monkeypatch.setattr(inputs, "market_pages", index_must_not_be_read)

    class Catalog:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, *args):
            return self

        def fetchall(self):
            return []

    monkeypatch.setattr(inputs.duckdb, "connect", lambda *args, **kwargs: Catalog())
    assert set(source.daily(SIGNAL)) == {"bars", "master"}


def test_known_public_action_is_returned_even_outside_eligible_universe():
    body = workbook([(TARGET, "72030", "株式併合"), (TARGET, "67580", "その他")])
    # Eligibility only limits which unknown labels require a decision hold.
    # Known actions must remain visible for already held, now ineligible stocks.
    assert inputs._ex_rights(body, TARGET, SIGNAL, {"83060"}) == {"72030"}


def test_plan_e_reports_all_affected_codes_without_dropping_other_actions():
    notes = []
    body = workbook(
        [
            (TARGET, "72030", "その他"),
            (TARGET, "70010", "未確認"),
            (TARGET, "67580", "分割"),
            (TARGET, "61110", "その他"),
        ]
    )
    with pytest.raises(inputs.UnknownRights) as error:
        inputs._ex_rights(body, TARGET, SIGNAL, {"72030", "61110", "67580"}, notes)
    assert error.value.notes == [("72030", "その他"), ("61110", "その他")]
    assert error.value.actions == {"67580"}
    assert notes == [{"code": "70010", "note": "未確認"}]
