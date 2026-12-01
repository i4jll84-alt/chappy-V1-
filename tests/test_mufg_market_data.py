"""Reconstruct and audit retained broker observations without any transport."""

import json
from datetime import datetime, timedelta

import pytest

from trading_system.brokers.market_data import run
from trading_system.storage.market_data import MarketDataStore


class Clock:
    def __init__(self, value="2026-10-29T10:00:00+09:00"):
        self.value = datetime.fromisoformat(value)

    def now(self):
        return self.value

    def sleep(self, seconds):
        self.value += timedelta(seconds=seconds)


def board(clock):
    value = {
        "Symbol": "7203",
        "Exchange": 1,
        "CurrentPrice": 100,
        "CurrentPriceTime": clock.now().isoformat(),
    }
    for index in range(1, 11):
        value[f"Buy{index}"] = {"Price": 100 - index, "Qty": 100.0}
        value[f"Sell{index}"] = {"Price": 100 + index, "Qty": 200.0}
    return value


def test_transaction_failure_retains_raw_and_recovers_checkpoint(tmp_path):
    store = MarketDataStore(tmp_path)
    actual_db = store.db

    class FailCheckpoint:
        def execute(self, sql, *args):
            if sql.startswith("INSERT INTO checkpoints"):
                raise RuntimeError("disk failure")
            return actual_db.execute(sql, *args)

    store.db = FailCheckpoint()
    record, raw = observation(Clock())
    with pytest.raises(RuntimeError):
        store.save("a" * 32, 1, record, raw)
    assert actual_db.execute("SELECT count(*) FROM observations").fetchone()[0] == 0
    assert len(list((tmp_path / "raw").glob("*/*.json"))) == 1
    store.db = actual_db
    store.recover()
    assert store.audit()["observations"] == 1
    assert store.db.execute("SELECT sample FROM checkpoints").fetchone()[0] == 1
    store.close()


def test_raw_tampering_and_identity_rewrite_are_rejected(tmp_path):
    store = MarketDataStore(tmp_path)
    record, raw = observation(Clock())
    run_id = "b" * 32
    store.save(run_id, 1, record, raw)
    with pytest.raises(ValueError, match="conflict"):
        store.save(run_id, 1, record, b"changed")
    path = next((tmp_path / "raw").glob("*/*.json"))
    content = json.loads(path.read_bytes())
    content["record"]["accepted"] = True
    path.write_text(json.dumps(content))
    with pytest.raises(ValueError, match="content_mismatch"):
        store.export()
    store.close()


@pytest.mark.parametrize(
    "field,value",
    [("relation", "identical"), ("broker", "rakuten"), ("code", "9999"), ("operation", "token")],
)
def test_catalog_metadata_corruption_prevents_publication(tmp_path, field, value):
    store = MarketDataStore(tmp_path)
    record, raw = observation(Clock())
    store.save("c" * 32, 1, record, raw)
    store.db.execute(f"UPDATE observations SET {field}=?", [value])
    with pytest.raises(ValueError, match="content_mismatch"):
        store.export()
    assert not (tmp_path / "parquet" / "current.json").exists()
    store.close()


def test_offline_recovery_does_not_synthesize_old_session_completion(tmp_path):
    store = MarketDataStore(tmp_path)
    record, raw = observation(Clock())
    store.save("d" * 32, 1, record, raw)
    store.close()
    clock = Clock("2026-10-29T17:00:00+09:00")
    result = run(
        tmp_path, lambda: pytest.fail("Recovery contacted API"), clock=clock.now, sleep=clock.sleep
    )
    assert result["normal_exit"] and result["final_export"]["observations"] == 1
    assert not (tmp_path / "sessions" / (("d" * 32) + ".json")).exists()


def observation(clock):
    stamp = clock.now().isoformat()
    record = dict(
        broker="mufg_esmart",
        code="7203",
        operation="board",
        read_started_at=stamp,
        read_completed_at=stamp,
        issues=[],
        real_execution_enabled=False,
        order_requests=0,
        accepted=False,
    )
    return record, json.dumps(board(clock), indent=2).encode()
