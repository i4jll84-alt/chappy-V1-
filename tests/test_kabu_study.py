"""Historical raw board storage and reconstruction use no broker transport."""

import gzip
import json
import sqlite3
from contextlib import closing

from test_research_panel import T

from trading_system import kabu_study


def test_saved_board_reader_does_not_block_live_sample_commit(tmp_path):
    path = tmp_path / "research.sqlite"
    record = {
        "http_status": 200,
        "code": "7203",
        "operation": "board",
        "read_started_at": T.isoformat(),
        "read_completed_at": T.isoformat(),
        "reason": None,
        "outcome": "ok",
    }
    raw = json.dumps(
        {
            "Symbol": "7203",
            "Exchange": 1,
            "CurrentPrice": 100,
            "CurrentPriceTime": T.isoformat(),
            "Sell1": {"Price": 101, "Qty": 200},
            "Buy1": {"Price": 99, "Qty": 100},
        }
    ).encode()
    with closing(sqlite3.connect(path, timeout=0.05)) as writer:
        kabu_study.tables(writer)
        assert kabu_study.store_sample(writer, record, raw) == "observed_book"
        with closing(sqlite3.connect(path, timeout=0.05)) as reader:
            reader.execute("BEGIN")
            assert reader.execute("SELECT count(*) FROM samples").fetchone() == (1,)
            assert kabu_study.store_sample(writer, record, raw) == "observed_book"
            assert writer.execute("SELECT count(*) FROM samples").fetchone() == (2,)
            assert reader.execute("SELECT count(*) FROM samples").fetchone() == (1,)
            reader.rollback()
            assert reader.execute("SELECT count(*) FROM samples").fetchone() == (2,)
        assert writer.execute("SELECT count(*) FROM levels").fetchone() == (4,)
        for (blob,) in writer.execute("SELECT raw_board_gzip FROM samples"):
            assert gzip.decompress(blob) == raw
