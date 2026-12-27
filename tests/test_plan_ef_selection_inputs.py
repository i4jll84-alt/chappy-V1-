"""Synthetic receipts only. No external requests or real account state."""

import csv
import gzip
import io
import json
from datetime import datetime, timedelta

import pytest

from trading_system import plan_dashboard, plan_forward, plan_jsf_schedule
from trading_system.research import plan_e_quarter_data as quarter
from trading_system.research import plan_f_refresh as refresh
from trading_system.research import plan_f_sources as source

DAY = "2026-11-30"
AT = datetime.fromisoformat("2026-12-01T08:00:00+09:00")
READY = AT + timedelta(seconds=1)


def summary(day=DAY, no="01"):
    return dict(
        DiscDate=day,
        Code="12340",
        DiscNo=no,
        DiscTime="14:50:00",
        DocType="FinancialStatements",
        OP="110",
    )


def alert(day=DAY, flag="0"):
    flags = {k: "0" for k in source.REASONS}
    flags["RestrictedByJSF"] = flag
    return dict(PubDate=day, Code="12340", PubReason=json.dumps(flags), TSEMrgnRegCls="001")


def compress(kind, rows):
    out = io.StringIO()
    fields = source.SUMMARY if kind == "summary" else list(alert())
    w = csv.DictWriter(out, fields)
    w.writeheader()
    w.writerows(rows)
    return gzip.compress(out.getvalue().encode(), mtime=0)


class Fake:
    def __init__(self, files):
        self.files = files
        self.keys = []
        self.closed = False

    def entry(self, key):
        return dict(
            Key=key, LastModified=(AT - timedelta(hours=6)).isoformat(), Size=len(self.files[key])
        )

    def get(self, endpoint, params):
        assert endpoint == "/bulk/list"
        return {
            "data": [self.entry(k) for k in self.files if k.startswith(params["endpoint"][1:])]
        }, b""

    def download(self, key, path):
        self.keys.append(key)
        path.write_bytes(self.files[key])

    def close(self):
        self.closed = True


def install(project, rows, kind="summary", when=AT, modified=None):
    key = source.names(kind, DAY)[1]
    client = Fake({key: compress(kind, rows)})
    item = client.entry(key)
    if modified:
        item["LastModified"] = modified.isoformat()
    refresh.save_object(project / source.ARCHIVES[-1], client, kind, DAY, item, lambda: when)


def test_empty_only_after_observation_and_hash(tmp_path):
    install(tmp_path, [])
    with pytest.raises(source.MissingInput):
        source.daily(tmp_path, "summary", DAY, AT)
    rows, ref = source.daily(tmp_path, "summary", DAY, READY)
    assert not rows and ref["rows"] == 0
    raw = next(tmp_path.rglob("*.csv.gz"))
    raw.write_bytes(raw.read_bytes() + b"x")
    with pytest.raises(source.MissingInput, match="原本検証"):
        source.daily(tmp_path, "summary", DAY, READY)


def test_correction_is_not_retroactive(tmp_path):
    install(tmp_path, [summary()])
    later = AT + timedelta(minutes=5)
    install(tmp_path, [summary(), summary(no="02")], when=later, modified=AT)
    assert len(source.daily(tmp_path, "summary", DAY, READY)[0]) == 1
    assert len(source.daily(tmp_path, "summary", DAY, later + timedelta(seconds=1))[0]) == 2
    assert len(list(tmp_path.rglob("*.csv.gz"))) == 2


def test_bad_receipt_cannot_substitute_another_endpoint(tmp_path):
    install(tmp_path, [summary()])
    path = next(tmp_path.rglob("*.json"))
    doc = json.loads(path.read_bytes())
    for change in (
        dict(endpoint="/misfiled"),
        dict(rows=3),
        dict(file="../../file"),
        dict(downloaded_at="2026-12-01T08:00:00"),
    ):
        path.write_text(json.dumps(dict(doc, **change)))
        with pytest.raises(source.MissingInput):
            source.daily(tmp_path, "summary", DAY, READY)


@pytest.mark.parametrize(
    "kind,rows",
    [
        ("summary", [summary(), summary()]),
        ("summary", [summary("2026-11-27")]),
        ("margin-alert", []),
        ("margin-alert", [alert(), alert()]),
        ("margin-alert", [alert(flag="unknown")]),
        ("margin-alert", [alert("2026-11-27")]),
    ],
)
def test_invalid_daily_files(kind, rows):
    with pytest.raises(ValueError):
        source.parse_day(compress(kind, rows), kind, DAY)


def test_flags_and_missing_are_distinct(tmp_path):
    assert not source.restriction(alert())
    assert source.restriction(alert(flag="1"))
    assert source.restriction(dict(alert(), TSEMrgnRegCls="003"))
    with pytest.raises(source.MissingInput, match="信用規制"):
        source.daily(tmp_path, "margin-alert", DAY, READY)


def test_morning_fetch_missing_only(tmp_path, monkeypatch):
    dates = [(AT - timedelta(days=n)).date().isoformat() for n in range(12)]
    monkeypatch.setattr(refresh, "calendar_days", lambda *args: (dict.fromkeys(dates, "1"), []))
    files = {}
    for kind, n, fn in (("summary", 11, summary), ("margin-alert", 6, alert)):
        for day in dates[1 : n + 1]:
            key = source.names(kind, day)[1]
            files[key] = compress(kind, [fn(day)])
    fake = Fake(files)
    install(tmp_path, [summary()], when=AT - timedelta(minutes=2))
    result = refresh.collect(tmp_path, lambda: AT, lambda p: fake)
    assert result["state"] == "checked" and len(result["saved"]) == 16, result["failures"]
    assert fake.closed and source.names("summary", DAY)[1] not in fake.keys
    result = refresh.collect(tmp_path, lambda: READY, lambda p: pytest.fail("unexpected fetch"))
    assert result["saved"] == [] and not result["failures"]


def test_fallback_runs_after_jsf_and_is_isolated(tmp_path, monkeypatch):
    calls = []

    def failed(*args):
        calls.append("fallback")
        raise OSError("unavailable")

    monkeypatch.setattr(plan_jsf_schedule, "_scheduled", lambda *a: calls.append("jsf") or "frozen")
    monkeypatch.setattr(refresh, "scheduled", failed)
    for minute in (0, 14):
        assert plan_jsf_schedule.scheduled(tmp_path, lambda: AT.replace(minute=minute)) == "frozen"
    assert calls == ["jsf", "fallback", "jsf"]


def test_stop_disables_supplement(tmp_path, monkeypatch):
    root = refresh.plan_f_report.root(tmp_path)
    (root / "sessions").mkdir(parents=True)
    (root / "STOP").touch()
    monkeypatch.setattr(refresh, "collect", lambda *a: pytest.fail("STOP ignored"))
    assert refresh.scheduled(tmp_path, lambda: AT) is None


def test_quarter_receipt_must_be_timely_and_preserve_ids(tmp_path, monkeypatch):
    cutoff = AT - timedelta(hours=10)
    install(tmp_path, [summary()])
    with pytest.raises(ValueError, match="pending"):
        quarter.checked_rows(tmp_path, DAY, DAY, cutoff, [], [])
    folder = tmp_path / quarter.ARCHIVE / "receipts"
    folder.mkdir(parents=True)
    rec = dict(date=DAY, completed_at=cutoff.isoformat())
    (folder / (DAY + ".json")).write_text(json.dumps(rec))

    def pages(root, rec, kind, key, asof, refs):
        refs.append(dict(observed_at=(cutoff - timedelta(seconds=2)).isoformat()))
        return [summary()]

    monkeypatch.setattr(quarter, "market_pages", pages)
    assert quarter.checked_rows(tmp_path, DAY, DAY, cutoff, [], []) == [summary()]
    with pytest.raises(ValueError, match="mismatch"):
        quarter.checked_rows(tmp_path, DAY, DAY, cutoff, [summary(no="02")], [])
    with pytest.raises(ValueError, match="time"):
        quarter.checked_rows(tmp_path, DAY, DAY, cutoff - timedelta(seconds=1), [], [])


def test_waiting_missing_and_confirmed_zero_are_distinct():
    item = dict(adapter="plan_f", status="waiting_inputs", capital=5000000)
    assert "判定待ち" in plan_dashboard.account_line(item)[0]
    pending = dict(item, coverage_ok=False)
    assert "入力不足" in plan_dashboard.account_line(pending)[0]
    assert plan_forward.summary_status({"F": pending}) == "attention"
    ready = dict(item, status="waiting_close", decision_status="ready", coverage_ok=True, picks=[])
    assert "候補0" in plan_dashboard.account_line(ready)[0]
    assert "日証金" in plan_dashboard.account_line(dict(ready, coverage_ok=False))[0]


def test_cash_first_guard_is_visible_even_without_individual_rejections(tmp_path):
    from trading_system.research.plan_e_cash_first import store

    root = tmp_path / "data/plan-forward"
    key = "E_cash_first"
    path = store.roots(tmp_path)[0] / "sessions" / DAY / "decision.json"
    path.parent.mkdir(parents=True)
    doc = dict(
        target=DAY,
        config_hash=store.CONFIG_HASH,
        recorded_at=DAY + "T08:15:01+09:00",
        d_ready=True,
        v_ready=True,
        d_orders=[],
        v_orders=[],
        prospective=True,
        gate=dict(
            jsf_ready_at_0815=True,
            regime_headwind=True,
            d_raw_signal_count=3,
            v_rebalance_day=False,
        ),
    )
    path.write_text(json.dumps(doc))
    row, err = plan_dashboard.plan_e_morning(root, DAY, key)
    assert not err
    label = row["plans"][key]["source_note"]
    assert "D一次候補 3" in label and "新規買い停止" in label and "入替対象日外" in label


def test_evening_only_on_rebalance_close_and_only_once(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from trading_system import market_financial, settings
    from trading_system.data_sources import jquants
    from trading_system.research import daytrade_universe as universe

    now = AT - timedelta(hours=10)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(quarter, "datetime", Clock)
    monkeypatch.setattr(quarter, "sleep", lambda _: None)
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "plan-e-v2.json").write_text(json.dumps({"v": {"months": [2, 5, 8, 11]}}))
    (cfg / "stage1.toml").write_text('plan = "standard"')
    days = {DAY: "1", "2026-12-01": "1"}
    monkeypatch.setattr(universe, "calendar_days", lambda *a: (days, []))
    monkeypatch.setattr(
        settings, "api_key", lambda: SimpleNamespace(get_secret_value=lambda: "mock")
    )
    client = MagicMock()
    monkeypatch.setattr(jquants, "JQuantsClient", client)
    ingest = MagicMock(return_value=dict(state="complete", rows_received=1, job_id="one"))
    monkeypatch.setattr(market_financial, "ingest_market_financial", ingest)
    now = now.replace(day=27)
    days["2026-11-27"] = "1"
    quarter.capture(tmp_path)
    assert not client.called
    now = now.replace(day=30)
    for _ in range(2):
        quarter.capture(tmp_path)
    assert ingest.call_count == 1 and ingest.call_args.args[3] == {"date": DAY}
    assert (tmp_path / quarter.ARCHIVE / "receipts" / f"{DAY}.json").exists()
