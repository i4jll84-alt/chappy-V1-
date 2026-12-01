import hashlib
from datetime import datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

from trading_system import plan_jsf_schedule as schedule
from trading_system.plan_forward import read, save
from trading_system.research import forward_jsf as policy
from trading_system.research import v21_jsf

DAY = "2026-12-02"
DATES = ["2026-11-30", "2026-12-01"]


def clock(t):
    return datetime.fromisoformat(DAY + "T" + t + "+09:00")


def test_archive_deadline_and_revision_cutoff(tmp_path):
    def archive(folder, t):
        path = folder / DATES[1] / "manifest.json"
        stamp = clock(t)
        save(
            path,
            dict(
                date=DATES[1],
                observed_at=(stamp - timedelta(seconds=1)).isoformat(),
                available_at=stamp.isoformat(),
            ),
        )
        return path

    root = tmp_path / "data/swing-forward/credit"
    archive(root, "07:46:00")
    with pytest.raises(ValueError, match="no_timely"):
        policy.latest_source(tmp_path, DAY, DATES[1], clock("07:45:00"))
    revision = archive(policy.journal(tmp_path, DAY) / "0800/credit", "08:15:00")
    archive(policy.journal(tmp_path, DAY) / "0814/credit", "08:15:00.000001")
    chosen = policy.latest_source(tmp_path, DAY, DATES[1], clock("08:15:00"))
    assert tmp_path / chosen["manifest"] == revision


@pytest.mark.parametrize(("n", "status"), [(499, "READ_ERROR"), (500, "OK")])
def test_join_threshold_on_both_days(tmp_path, monkeypatch, n, status):
    codes = list(map(str, range(502)))
    hist = pd.DataFrame(
        [(d, c, 100.0 if i < 500 else float("inf")) for d in DATES for i, c in enumerate(codes)],
        columns=["date", "code5", "close"],
    )
    sources = {}
    for d in DATES:
        p = tmp_path / d / "manifest.json"
        save(p, {})
        sources[d] = ({"sha256": hashlib.sha256(p.read_bytes()).hexdigest()}, p)

    def parse(raw, d):
        balances = [1.0 if d == DATES[0] or i < n else float("nan") for i in range(502)]
        return pd.DataFrame(dict(code5=codes, jsf_net_balance=balances)), "OK"

    r = SimpleNamespace(
        jsf_evidence=dict(verified=False, joined_counts={}),
        jsf_days=DATES,
        jsf_inputs=sources,
        late_close_days=set(),
        jsf_asof=clock("08:15:00"),
        cfg=SimpleNamespace(min_valid_jsf_symbols=500),
        _parse_single_jsf_df=parse,
    )
    monkeypatch.setattr(v21_jsf, "read_archive_day", lambda *args: None)
    out, actual = v21_jsf.morning_credit(r, hist, DATES, DAY)
    assert actual == status and r.jsf_evidence["joined_counts"] == dict(
        zip(DATES, [500, n], strict=True)
    )
    assert out.jsf_net_balance.isna().all() == (n == 499)


def test_weekly_report_counts_recovered_session_once_and_discloses_missing(tmp_path, monkeypatch):
    config = dict(
        fetch_times=["07:45", "08:00", "08:14"], observation_start=DAY, observation_end=DAY
    )
    monkeypatch.setattr(schedule, "calendar_days", lambda *a, **k: ({DAY: "1"}, []))
    monkeypatch.setattr(schedule, "active", lambda *a: ["B", "B_SL20", "C500"])
    path = policy.journal(tmp_path, DAY) / "0745/attempt.json"
    save(path, dict(before={DATES[0]: 600, DATES[1]: "no_receipt"}))
    for key in ("B", "B_SL20"):
        save(
            schedule.decision_path(tmp_path, key, DAY),
            dict(
                status="ready",
                credit_ready=True,
                recorded_at=clock("08:02:00").isoformat(),
                jsf_evidence=dict(verified=True, retry_count=1),
                picks=[],
            ),
        )
    schedule.observe(tmp_path, clock("09:05:00"), config)
    report = read(tmp_path / "data/plan-forward/jsf/observation.json")
    assert report["recovered_days"] == 1
    weekly = next(iter(report["weekly"].values()))
    assert weekly["B"]["no_buy_rate"] == 1 and weekly["B"]["jsf_block_rate"] == 0
    assert weekly["C500"]["missing"] == 1 and weekly["C500"]["no_buy_rate"] is None


def test_retry_fetches_new_revision_once_per_slot(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(schedule.v21_runtime, "native_runner", lambda *a: object())

    def fetch(root, day, *, archive):
        calls.append((day, archive))
        return "acquired"

    monkeypatch.setattr(schedule.swing_credit, "capture", fetch)
    for slot in ["07:45", "08:00", "08:14"]:
        moment = clock(slot + ":00")
        for _ in range(2):
            schedule.acquire(tmp_path, DAY, DATES, moment, slot, clock("08:15:00"), lambda: moment)
    assert len(calls) == 6
    assert len({folder for _, folder in calls}) == 3
    attempts = policy.attempts(tmp_path, DAY, clock("08:15:00"))
    assert [a["slot"] for a in attempts] == ["07:45", "08:00", "08:14"]


def test_cutoff_never_starts_new_fetch_and_advances_only_pending(tmp_path, monkeypatch):
    config = dict(fetch_times=["07:45", "08:00", "08:14"], receipt_cutoff="08:15")
    save(tmp_path / "config/forward-plans.json", dict(jsf_morning=config))
    monkeypatch.setattr(schedule, "calendar_days", lambda *a: ({d: "1" for d in [*DATES, DAY]}, []))
    monkeypatch.setattr(schedule, "active", lambda *a: ["B", "B_SL20"])
    monkeypatch.setattr(schedule, "acquire", lambda *a: pytest.fail("late acquisition"))
    p = schedule.decision_path(tmp_path, "B", DAY)
    save(p, dict(already_frozen=True))

    def due(project, *, account_ids):
        assert account_ids == ["B_SL20"]
        save(schedule.decision_path(project, "B_SL20", DAY), dict(status="exits_only"))
        return dict(status="ok", plans={"B_SL20": {"status": "waiting_close"}})

    monkeypatch.setattr(schedule, "run_due", due)
    assert schedule.scheduled(tmp_path, lambda: clock("08:15:00")) == "ok"
    assert schedule.scheduled(tmp_path, lambda: clock("08:15:01")) == "frozen"
    assert read(p) == dict(already_frozen=True)


def test_sparse_prior_credit_price_day_reaches_join_gate_but_history_stays_guarded(
    tmp_path, monkeypatch
):
    from trading_system.research import v21_runtime as rt

    days = pd.bdate_range("2026-10-28", "2026-11-30").strftime("%Y-%m-%d").tolist()
    codes = [f"{i:05}" for i in range(500)]
    seed = pd.DataFrame(
        [(d, c, 100.0) for d in days[:-2] for c in codes], columns=["date", "code5", "close"]
    )
    market = {
        c: [
            dict(
                Date=d,
                Code=c,
                O=100,
                H=101,
                L=99,
                C=None if d == days[-2] and c == codes[-1] else 100,
                Va=100000000,
                AdjFactor=1,
            )
            for d in days[-2:]
        ]
        for c in codes
    }
    monkeypatch.setattr(rt, "verified", lambda *args: b"")
    monkeypatch.setattr(rt.pd, "read_parquet", lambda *args: seed)
    monkeypatch.setattr(rt, "dated_inputs", lambda *args: (market, {}, []))
    history, _, _ = rt.market_inputs(tmp_path, days, clock("08:15:00"))
    assert history.loc[history.date == days[-2], "close"].count() == 499
    seed.loc[seed.date.eq(days[-3]) & seed.code5.eq(codes[-1]), "close"] = float("nan")
    with pytest.raises(ValueError, match="incomplete_price_window"):
        rt.market_inputs(tmp_path, days, clock("08:15:00"))
