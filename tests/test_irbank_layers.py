import hashlib
import json
import sqlite3
from pathlib import Path
from unittest.mock import Mock

import duckdb
import httpx
import pytest

from trading_system.research import irbank_layers as layers


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def bulk(
    project,
    endpoint="/fins/summary",
    columns="DiscDate VARCHAR, Code VARCHAR, ShOutFY VARCHAR, TrShFY VARCHAR",
    values="('2026-10-01','72030','1000','10')",
):
    root = project / "data/jquants/history"
    root.mkdir(parents=True)
    path = root / "normalized/sample.parquet"
    path.parent.mkdir()
    with duckdb.connect() as db:
        db.execute("CREATE TABLE fixture(" + columns + ")")
        db.execute("INSERT INTO fixture VALUES " + values)
        db.execute("COPY fixture TO ? (FORMAT PARQUET)", [str(path)])
    with sqlite3.connect(root / "history.sqlite") as db:
        db.execute(
            "CREATE TABLE bulk_files(endpoint TEXT,state TEXT,parquet_path TEXT,"
            "parquet_sha256 TEXT,available_at TEXT)"
        )
        db.execute(
            "INSERT INTO bulk_files VALUES (?,?,?,?,?)",
            (
                endpoint,
                "complete",
                "normalized/sample.parquet",
                hashlib.sha256(path.read_bytes()).hexdigest(),
                "2026-11-01T00:00:00+00:00",
            ),
        )
    return path


def test_actual_columns_values_and_date_bounds(tmp_path):
    bulk(tmp_path)
    result = layers._bulk(tmp_path, "shares")
    assert result["status"] == "supported"
    assert result["nonempty_values"] == {"ShOutFY": 1, "TrShFY": 1}
    assert result["first_date"] == result["last_date"] == "2026-10-01"
    assert result["rows"] == result["codes"] == 1
    assert result["historical_point_in_time_verified"] is False
    assert "DiscDate" in result["query"]


def test_null_share_fields_are_partial_and_not_float(tmp_path):
    bulk(tmp_path, values="('2026-10-01','72030','1000',NULL)")
    result = layers.inventory(tmp_path)
    assert result["sources"]["shares"]["status"] == "partial"
    assert result["layers"]["2_shares"]["free_float"]["status"] == "unavailable"
    assert result["layers"]["2_shares"]["tradable_shares"]["status"] == "unavailable"
    assert (
        result["layers"]["4_short_credit"]["credit_evaluation_loss_ratio"]["status"]
        == "unavailable"
    )


def test_mismatched_catalog_columns_are_not_claimed_usable(tmp_path):
    bulk(tmp_path, columns="DiscDate VARCHAR, Code VARCHAR", values="('2026-10-01','72030')")
    result = layers._bulk(tmp_path, "shares")
    assert result["status"] == "unavailable"
    assert result["missing_columns"] == ["ShOutFY", "TrShFY"]


def test_local_inventory_never_calls_http_and_missing_sources_do_not_block(tmp_path, monkeypatch):
    monkeypatch.setattr(httpx.Client, "request", Mock(side_effect=AssertionError("HTTP forbidden")))
    result = layers.run(tmp_path, tmp_path / "archive", 0)
    assert result["state"] == "complete"
    assert result["requests_this_run"] == result["data_requests_this_run"] == 0
    assert result["coverage_complete"] is False
    assert result["sources"]["unavailable"] == len(layers.SPECS) + 4
    assert Path(result["inventory_path"]).is_file()


def test_profiles_resume_until_source_metadata_changes(tmp_path, monkeypatch):
    path = bulk(tmp_path)
    first = layers.inventory(tmp_path, tmp_path / "cache")
    original = layers._bulk
    stub = Mock(wraps=original)
    monkeypatch.setattr(layers, "_bulk", stub)
    again = layers.inventory(tmp_path, tmp_path / "cache")
    assert again["sources"]["shares"] == first["sources"]["shares"]
    assert not any(call.args[1] == "shares" for call in stub.call_args_list)
    path.touch()
    layers.inventory(tmp_path, tmp_path / "cache")
    assert any(call.args[1] == "shares" for call in stub.call_args_list)


def test_earnings_original_hash_and_cutoff_mapping(tmp_path):
    folder = tmp_path / "data/swing-forward/earnings/2026-12-04/fixture"
    events = {"72030": [["2027-02-01", 0]]}
    write_json(folder / "events.json", events)
    write_json(
        folder / "manifest.json",
        {
            "available_at": "2026-12-04T13:00:00+00:00",
            "sources": [],
            "events_sha256": hashlib.sha256((folder / "events.json").read_bytes()).hexdigest(),
        },
    )
    result = layers._earnings(tmp_path)
    assert result["status"] == "supported"
    assert result["snapshots"][0]["companies"] == 1
    assert result["snapshots"][0]["first_scheduled_date"] == "2027-02-01"
    (folder / "events.json").write_text("{}")
    assert layers._earnings(tmp_path)["status"] == "partial"
    assert layers._earnings(tmp_path)["snapshots"] == []


def test_forward_is_bounded_and_does_not_invent_vwap(tmp_path):
    root = tmp_path / "data/research/shared-market"
    root.mkdir(parents=True)
    with sqlite3.connect(root / "2026-12-04.sqlite") as db:
        db.execute(
            "CREATE TABLE quotes(symbol TEXT,known_at TEXT,vwap REAL,day_volume REAL,"
            "trading_value REAL)"
        )
        db.execute("INSERT INTO quotes VALUES('7203','2026-12-04T00:01:00+00:00',NULL,100,NULL)")
    result = layers._forward(tmp_path)
    assert result["status"] == "partial"
    table = result["files"][0]["tables"]["quotes"]
    assert table["usable_vwap_rows"] == 0
    assert table["rows"] == table["symbols"] == 1
    assert table["first_known_at"] == "2026-12-04T00:01:00+00:00"


def test_source_path_must_stay_in_owning_archive(tmp_path):
    with pytest.raises(ValueError, match="outside_root"):
        layers._inside(tmp_path, "../outside")


def test_unknown_phase_rejected_before_inventory(tmp_path):
    with pytest.raises(ValueError, match="unknown_supply"):
        layers.run(tmp_path, tmp_path, 0, phase="trade")


def gap_inputs(tmp_path, monkeypatch, codes):
    root = tmp_path / "archive"
    write_json(root / "universe.json", {"codes": codes, "boundary_only_codes": []})
    write_json(root / "supplement/manifest.json", {"fixture": True})
    write_json(
        root / "acquisition-policy.json",
        {
            "disclosures_acquisition": {
                "enabled": True,
                "start": "2016-12-05",
                "end": "2026-12-04",
                "expected_codes": 4124,
                "authorized_at": "2026-12-05T00:20:00+09:00",
                "source_manifest_sha256": layers._digest(root / "supplement/manifest.json"),
                "priority": [
                    "jsf",
                    "disclosure_list_and_primary_documents",
                    "five_supply_layers",
                    "gemini_remaining",
                ],
            }
        },
    )
    monkeypatch.setattr(
        layers.supplement,
        "read_manifest",
        lambda root: {"jobs": {"financials": [{"id": "1111", "code": "1111"}]}},
    )
    return root


def test_share_gaps_use_observed_fiscal_years_and_include_missing_delisted_codes(
    tmp_path, monkeypatch
):
    root = gap_inputs(tmp_path, monkeypatch, ["1111", "2222", "3333", "4444"])
    bulk(
        tmp_path,
        columns="DiscDate VARCHAR, Code VARCHAR, CurFYEn VARCHAR, ShOutFY VARCHAR, TrShFY VARCHAR",
        values="('2018-05-01','22220','2018-03-31','100','10'),('2019-05-01','22220','2019-03-31','100',NULL),('2020-05-01','33330','2020-03-31','100','0')",
    )
    plan = layers.share_gap_plan(tmp_path, root)
    assert plan["schema_verified"] is True
    assert [job["code"] for job in plan["jobs"]] == ["2222", "4444"]
    assert plan["jobs"][0]["missing_observed_fiscal_years"] == [2019]
    assert plan["jobs"][1]["missing_observed_fiscal_years"] == []
    assert plan["jobs"][1]["reason"] == "no_verified_fiscal_records"
    assert plan["financial_originals"][0]["sha256"]


def test_share_gap_fiscal_schema_unknown_is_not_fabricated(tmp_path, monkeypatch):
    root = gap_inputs(tmp_path, monkeypatch, ["1111", "2222"])
    bulk(tmp_path)
    plan = layers.share_gap_plan(tmp_path, root)
    assert plan["schema_verified"] is False
    assert [job["code"] for job in plan["jobs"]] == ["2222"]
    assert plan["jobs"][0]["missing_observed_fiscal_years"] == []


def test_share_gap_corrupt_original_fails_before_any_acquisition(tmp_path, monkeypatch):
    root = gap_inputs(tmp_path, monkeypatch, ["2222"])
    path = bulk(tmp_path)
    path.write_bytes(b"corrupt")
    with pytest.raises(layers.Halt, match="original_hash_mismatch"):
        layers.share_gap_plan(tmp_path, root)


def test_share_gap_zero_jobs_finishes_without_key_or_client(tmp_path, monkeypatch):
    root = gap_inputs(tmp_path, monkeypatch, [])
    bulk(tmp_path)
    monkeypatch.setattr(layers, "Client", Mock(side_effect=AssertionError("client forbidden")))
    result = layers.run(tmp_path, root, 950, "layer_share_gaps")
    assert result["state"] == "complete"
    assert result["jobs"] == result["remaining"] == result["requests_this_run"] == 0


def test_share_gap_plan_is_frozen_and_cached_bytes_resume_after_quota_stop(tmp_path, monkeypatch):
    root = gap_inputs(tmp_path, monkeypatch, ["2222", "4444"])
    plan = {
        "supplement_manifest_sha256": layers._digest(root / "supplement/manifest.json"),
        "universe_sha256": layers._digest(root / "universe.json"),
        "jobs": [{"id": code, "code": code} for code in ["2222", "4444"]],
    }
    make_plan = Mock(return_value=plan)
    monkeypatch.setattr(layers, "share_gap_plan", make_plan)
    calls = []

    class FakeClient:
        def __init__(self, root, key, limit):
            self.sent = 0
            self.limit = limit

        def get_resource(self, endpoint, params, code):
            if self.sent >= self.limit:
                raise layers.Halt("run_request_limit")
            self.sent += 1
            calls.append(code)
            return httpx.Response(200, json={"edinet_code": "E00001", "periods": [], "fields": []})

        def close(self):
            pass

    monkeypatch.setattr(layers, "Client", FakeClient)
    monkeypatch.setattr(layers, "load_key", lambda project: "fixture")
    first = layers.run(tmp_path, root, 1, "layer_share_gaps")
    assert first["state"] == "stopped"
    assert first["complete"] == first["remaining"] == first["requests_this_run"] == 1
    second = layers.run(tmp_path, root, 1, "layer_share_gaps")
    assert second["state"] == "complete"
    assert second["complete"] == second["empty"] == 2
    assert second["requests_this_run"] == 1
    assert calls == ["2222", "4444"]
    assert make_plan.call_count == 1
    monkeypatch.setattr(layers, "Client", Mock(side_effect=AssertionError("client forbidden")))
    third = layers.run(tmp_path, root, 1, "layer_share_gaps")
    assert third["state"] == "complete" and third["requests_this_run"] == 0
    manifest = root / "supply/share-gaps.json"
    manifest.write_bytes(manifest.read_bytes() + b" ")
    broken = layers.run(tmp_path, root, 1, "layer_share_gaps")
    assert broken["state"] == "stopped"
    assert "pin_mismatch" in broken["reason"]


def test_old_policy_cannot_directly_expand_financial_scope(tmp_path, monkeypatch):
    root = gap_inputs(tmp_path, monkeypatch, ["2222"])
    write_json(root / "acquisition-policy.json", {"max_total_requests": 41000})
    client = Mock(side_effect=AssertionError("No network"))
    monkeypatch.setattr(layers, "Client", client)
    result = layers.run(tmp_path, root, 950, "layer_share_gaps")
    assert result["state"] == "stopped"
    assert result["reason"] == "disclosures_scope_not_authorized"
    assert result["requests_this_run"] == 0
    client.assert_not_called()


def test_historical_restrictions_preserve_partial_evidence(tmp_path):
    root = tmp_path / "data/research/jsf-restriction-notices-20161117-20231031"
    root.mkdir(parents=True)
    (root / "coverage-by-year.csv").write_text(
        "年,候補のうち原本未取得,取得済PDF\n2016,719,1331\n", encoding="utf-8"
    )
    (root / "jsf-notice-events_verified-tse_partial.csv").write_text(
        "日証金通知日,銘柄コード\n2016-11-17,8070\n", encoding="utf-8"
    )
    source = layers._historical_restrictions(tmp_path)
    assert source["status"] == "partial"
    assert source["missing_candidate_originals"] == 719
    assert source["reported_acquired_pdfs"] == 1331
    assert source["event_rows"] == 1
    assert source["first_notice_date"] == "2016-11-17"
