"""Capture lifecycle and raw board preservation, without Excel or broker access."""

import json
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from types import ModuleType
from unittest.mock import Mock

import pytest

from trading_system import research_panel as panel
from trading_system.rakuten_board_capture import BoardReader, capture_board
from trading_system.rss_stop import publish_stop

AT = datetime(2026, 12, 2, 0, 0, 0, tzinfo=UTC)


def board(codes, at=AT):
    return {
        "state": "read",
        "requested_codes": codes,
        "items": [
            {
                "symbol": code,
                "known_at": at.isoformat(),
                "fields": {
                    "銘柄コード": code,
                    "市場コード": "T",
                    "現在日付": "2026/12/02",
                    "始値詳細時刻": "09:00:00",
                    "安値詳細時刻": "09:00:00",
                    "現在値": 0,
                    "特別買気配フラグ": None,
                    "特別売気配フラグ": "",
                    "現在値フラグ": {"_excel_error": "-2146826265", "text": "#NAME?"},
                    "_capture": {
                        "formula_verified": True,
                        "excel_ready": True,
                        "quote_condition_coverage": "special_only",
                    },
                },
            }
            for code in codes
        ],
    }


def selection(monkeypatch, func):
    module = ModuleType("trading_system.research.c500_rakuten")
    module.capture_codes = func
    monkeypatch.setitem(sys.modules, module.__name__, module)


def test_raw_board_is_saved_even_when_existing_panel_is_unavailable():
    raw = board(["7203"])
    with sqlite3.connect(":memory:") as db:
        panel.initialize(db)
        result = panel.save(db, [], {"state": "unavailable", "rakuten_board": raw}, AT, AT)
        assert result["state"] == "unavailable"
        assert result["rakuten_board_samples"] == 1
        symbol, known_at, fields = db.execute(
            "SELECT symbol,known_at,fields_json FROM rakuten_board_samples"
        ).fetchone()
        assert symbol == "7203" and known_at == AT.isoformat()
        assert json.loads(fields) == raw["items"][0]["fields"]
        # No reinterpretation of zero, absent flags, or Excel errors as ordinary.
        assert json.loads(fields)["特別買気配フラグ"] is None
        assert json.loads(fields)["現在値フラグ"]["text"] == "#NAME?"
        assert db.execute("SELECT count(*) FROM quotes").fetchone() == (0,)


@pytest.mark.parametrize("defect", ["future", "naive", "wrong_symbol", "duplicate", "field_array"])
def test_malformed_or_impossible_time_is_raw_frame_only(defect):
    raw = board(["7203"])
    if defect == "future":
        raw["items"][0]["known_at"] = (AT + timedelta(seconds=1)).isoformat()
    elif defect == "naive":
        raw["items"][0]["known_at"] = AT.replace(tzinfo=None).isoformat()
    elif defect == "wrong_symbol":
        raw["items"][0]["symbol"] = "6501"
    elif defect == "duplicate":
        raw["items"] *= 2
    else:
        raw["items"][0]["fields"] = []
    with sqlite3.connect(":memory:") as db:
        panel.initialize(db)
        data = {"state": "unavailable", "rakuten_board": raw}
        result = panel.save(db, [], data, AT, AT)
        assert result["rakuten_board_state"] == "invalid_snapshot"
        assert db.execute("SELECT count(*) FROM rakuten_board_samples").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM frames").fetchone() == (1,)


def test_target_refresh_and_retry_on_each_capture(monkeypatch, tmp_path):
    targets = [[], ["7203"], ["7203", "6501"]]
    capture_codes = Mock(side_effect=targets)
    selection(monkeypatch, capture_codes)
    reader = Mock()
    reader.sample.side_effect = [
        {"state": "idle", "items": []},
        {"state": "unavailable", "reason": "excel_unavailable", "items": []},
        board(targets[-1]),
    ]
    result = [capture_board(tmp_path, AT, reader) for _ in range(3)]
    assert capture_codes.call_count == 3
    assert all(call.args == (tmp_path, "2026-12-02") for call in capture_codes.call_args_list)
    assert [call.args[0] for call in reader.sample.call_args_list] == targets
    assert result[-1]["requested_codes"] == ["7203", "6501"]


def test_board_lifecycle_runs_in_existing_capture_and_closes_on_stop(monkeypatch, tmp_path):
    root = tmp_path / "data/rss-panel"
    root.mkdir(parents=True)
    codes = ["7203.T"] + [f"{n}.T" for n in range(1000, 1030)]
    monkeypatch.setattr(panel, "configuration", lambda _: (codes, tmp_path / "book.xlsx"))
    selection(monkeypatch, lambda *_: ["6501"])
    reader = Mock()
    reader.sample.return_value = board(["6501"])

    def old_capture(*_):
        reader.sample.assert_called_once_with(["6501"])
        publish_stop(root)
        return {"state": "unavailable", "reason": "excel_retry_later"}

    panel.run(
        root,
        int(AT.timestamp() * 1e9),
        "none",
        clock=lambda: AT,
        opener=lambda _: None,
        reader=old_capture,
        board_reader=reader,
    )
    reader.close.assert_called_once()
    with sqlite3.connect(root / "research.sqlite") as db:
        assert db.execute("SELECT symbol FROM rakuten_board_samples").fetchall() == [("6501",)]
    status = json.loads((root / "status.json").read_bytes())
    assert status["reason"] == "manual_stop"
    assert status["rakuten_board_targets"] == status["rakuten_board_samples"] == 1


def test_idle_board_never_launches_excel_or_helper(tmp_path):
    reader = BoardReader(tmp_path)
    reader._open = Mock()
    assert reader.sample([]) == {"state": "idle", "items": []}
    reader._open.assert_not_called()
    with pytest.raises(ValueError, match="invalid_rakuten_board_codes"):
        reader.sample(["7203.T"])
