"""Synthetic local snapshots only. No user records, live APIs or broker calls."""

import hashlib
import json
import runpy
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/v1_stock_mcp.py"
DAY = "2026-12-21"
CUT = DAY + "T16:00:00+09:00"


@pytest.fixture
def api(tmp_path):
    module = runpy.run_path(str(SCRIPT))
    module["invoke"].__globals__["DATA"] = tmp_path
    return module


def save(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(obj).encode()
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def test_protocol_and_rejection():
    calls = [
        ("initialize", {"protocolVersion": "2025-06-18"}),
        ("notifications/initialized", {}),
        ("tools/list", {}),
        ("tools/call", {"name": "write", "arguments": {}}),
        ("ping", {}),
    ]
    lines = []
    for i, (method, params) in enumerate(calls):
        msg = dict(jsonrpc="2.0", method=method, params=params)
        if i != 1:
            msg["id"] = i
        lines.append(json.dumps(msg))
    proc = subprocess.run(
        [sys.executable, "-I", "-B", SCRIPT],
        input="\n".join(lines) + "\n",
        capture_output=True,
        text=True,
        check=True,
        timeout=12,
    )
    init, listed, rejected, ping = [json.loads(x)["result"] for x in proc.stdout.splitlines()]
    assert init["protocolVersion"] == "2025-06-18" and ping == {}
    assert len(listed["tools"]) == 9 and rejected["isError"]
    for t in listed["tools"]:
        assert t["annotations"]["readOnlyHint"]
        assert t["inputSchema"]["additionalProperties"] is False


@pytest.mark.parametrize(
    "tool,args",
    [
        ("get_plan_status", {"sql": "anything"}),
        ("get_trade_history", dict(account="X", start=DAY, end=DAY)),
        ("get_market_snapshot", dict(code="7203", date=DAY, as_of=DAY + "T16:00")),
        ("get_supply_demand", dict(code="../x", date=DAY)),
        ("get_data_coverage", dict(start=DAY, end="2030-01-01")),
        ("get_data_coverage", dict(start=DAY, end="2026-02-29")),
        ("audit_backtest", {"study": "../bad"}),
        ("audit_backtest", {"study": "con"}),
        ("get_orderbook", dict(source="fake", code="7203", as_of=CUT)),
    ],
)
def test_reject_invalid_before_io(api, args, tool, tmp_path):
    with pytest.raises(ValueError):
        api["invoke"](tool, args)
    assert not list(tmp_path.iterdir())


def test_links_rejected(api, tmp_path):
    linked = tmp_path / "irbank_jsf/1301.json"
    save(tmp_path / "secret", dict(code="1301", days={}))
    linked.parent.mkdir()
    linked.hardlink_to(tmp_path / "secret")
    with pytest.raises(ValueError):
        api["invoke"]("get_supply_demand", dict(code="1301", date=DAY))


def test_receipt_boundary_and_corruption(api, tmp_path):
    root = tmp_path / "jquants/daily-snapshots" / DAY
    gen = root / "20261221T070000Z-abcde123"
    page = gen / "page-001.json"
    digest = save(page, dict(data=[dict(Date=DAY, Code="123A0", O=1000, H=1010, L=980, C=990)]))
    save(
        gen / "manifest.json",
        dict(
            params=dict(date=DAY),
            state="verified",
            rows=1,
            pages=[
                dict(
                    file=page.name,
                    rows=1,
                    sha256=digest,
                    has_next=False,
                    observed_at=CUT,
                    available_at=CUT,
                )
            ],
        ),
    )
    save(
        root / "last_collection.json",
        dict(
            state="complete",
            daily_rows=1,
            date=DAY,
            completed_at=CUT,
            daily_manifest=str(gen / "manifest.json"),
        ),
    )
    args = dict(code="123A", date=DAY, as_of=CUT)
    call = api["invoke"]
    assert call("get_market_snapshot", args)["open_close_pct"] == -1
    assert call("get_market_snapshot", dict(args, as_of=DAY + "T15:59:59+09:00")) == {
        "status": "not_available_as_of"
    }
    assert call("get_data_coverage", dict(start=DAY, end="2026-12-22"))["days_to_check"] == [
        "2026-12-22"
    ]
    save(page, {})
    with pytest.raises(ValueError):
        call("get_market_snapshot", args)


def test_status_stop_and_missing(api, tmp_path):
    base = tmp_path / "plan-forward/accounts/E_v2"
    save(base / "batch-status.json", dict(status="saved", d_candidates=0, secret="hidden"))
    (base / "STOP").touch()
    rows = api["invoke"]("get_plan_status", {})["plans"]
    assert rows["E"]["stop_file"] and rows["E"]["d_candidates"] == 0
    assert rows["E_v3"]["status"] == "missing_or_invalid"
    assert "hidden" not in json.dumps(rows) and len(rows) == 5


@pytest.mark.parametrize("source", ["sor", "mufg", "rss"])
def test_board_latest_before_cutoff_and_read_only(api, tmp_path, source):
    name = api["BOOKS"][source] + "/research.sqlite"
    db = tmp_path / name
    db.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db)) as con, con:
        if source == "rss":
            con.execute("CREATE TABLE rakuten_board_samples(id,symbol,known_at,fields_json)")
            con.execute(
                "INSERT INTO rakuten_board_samples VALUES(1,'7203',?,?)",
                (
                    DAY + "T07:00:00+00:00",
                    json.dumps(
                        {
                            "最良買気配値": 99,
                            "最良売気配値": 101,
                            "最良買気配数量": 100,
                            "最良売気配数量": 100,
                        }
                    ),
                ),
            )
        else:
            con.execute("CREATE TABLE samples(id,symbol,known_at,operation,quality)")
            con.execute("CREATE TABLE levels(sample,side,depth,price,quantity)")
            for index, t in enumerate(["15:59:59", "16:00:00", "16:00:01"]):
                con.execute(
                    "INSERT INTO samples VALUES(?,'7203',?,'board','observed_book')",
                    (index, DAY + "T" + t + "+09:00"),
                )
                if index != 1:
                    con.executemany(
                        "INSERT INTO levels VALUES(?,?,1,?,100)",
                        [(index, "Buy", 99), (index, "Sell", 101)],
                    )
    before = db.read_bytes()
    out = api["invoke"]("get_orderbook", dict(code="7203", as_of=CUT, source=source))
    assert out["age_seconds"] == 0 and not out["execution_verified"]
    if source == "rss":
        assert out["spread_bps"] == 200
    else:
        assert out["status"] == "incomplete_or_crossed" and out["spread_bps"] is None
    with api["database"](name) as conn, pytest.raises(sqlite3.OperationalError):
        conn.execute("CREATE TABLE forbidden(x)")
    assert db.read_bytes() == before and list(db.parent.iterdir()) == [db]


def test_book_mixed_offsets_and_day_boundary(api, tmp_path):
    db = tmp_path / api["BOOKS"]["mufg"] / "research.sqlite"
    db.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executescript("""
            CREATE TABLE samples(id,symbol,known_at,operation,quality);
            CREATE TABLE levels(sample,side,depth,price,quantity);
        """)
        for i, stamp in enumerate(
            [
                "2026-12-20T14:59:59.999999+00:00",
                "2026-12-20T15:00:01.000000+00:00",
                DAY + "T15:59:59+09:00",
                DAY + "T07:00:00.000000+00:00",
                DAY + "T07:00:00.000001+00:00",
            ]
        ):
            conn.execute(
                "INSERT INTO samples VALUES(?,'7203',?,'board','observed_book')", (i, stamp)
            )
            conn.executemany(
                "INSERT INTO levels VALUES(?,?,1,?,1)", [(i, "Buy", 100 - i), (i, "Sell", 100 + i)]
            )

    def book(at):
        return api["invoke"]("get_orderbook", dict(source="mufg", code="7203", as_of=at))

    assert book(DAY + "T00:00:00+09:00") == dict(status="missing")
    assert book(DAY + "T00:00:01+09:00")["spread_bps"] == 200
    assert book(DAY + "T06:59:59Z")["spread_bps"] == 400
    assert book(CUT)["spread_bps"] == 600
    assert book(DAY + "T16:00:00.000001+09:00")["spread_bps"] == 800


def test_disclosure_no_document_content(api, tmp_path):
    db = tmp_path / "irbank_jsf/disclosures/archive.sqlite"
    db.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executescript("""CREATE TABLE document_codes(doc_id,code);
          CREATE TABLE documents(doc_id,state,metadata);
          CREATE TABLE bodies(doc_id,receipt);
          INSERT INTO document_codes VALUES(1,'1301');""")
        conn.execute(
            "INSERT INTO documents VALUES(1,'pending',?)",
            (json.dumps(dict(filing_date=DAY, title="secret")),),
        )
    out = api["invoke"]("get_disclosures", dict(code="1301", date=DAY))
    assert out["by_state"] == {"pending": 1} and "secret" not in json.dumps(out)
    save(
        tmp_path / "irbank_jsf/1301.json",
        dict(code="1301", days={DAY: dict(date=DAY, loan_balance=100, stock_loan_balance=0)}),
    )
    out = api["invoke"]("get_supply_demand", dict(code="1301", date=DAY))
    assert out["net_balance"] == 100 and out["loan_to_stock_ratio"] is None
    assert out["usable_as_of"] is None


def test_partial_packet_and_missing_history(api, tmp_path):
    base = tmp_path / "forward-reports"
    uid = "f" * 64
    f = base / "runs" / DAY / uid / "packet.json"
    digest = save(
        f,
        dict(
            asof=DAY,
            status="partial",
            active_plan_ids=["F"],
            plans={
                "F": dict(
                    id="F",
                    start=DAY,
                    history_status="complete",
                    next_plan_status="unavailable",
                    closed_trades=[dict(exit_date=DAY, net=-100), dict(exit_date=DAY, net=10)],
                )
            },
        ),
    )
    save(
        base / "latest.json",
        dict(asof=DAY, status="partial", publication_id=uid, packet_sha256=digest),
    )
    call = api["invoke"]
    assert call("compare_strategies", {})["plans"]["E"]["status"] == "not_in_packet"
    assert call("get_trade_history", dict(account="F", start=DAY, end=DAY))["net_yen"] == -90
    assert (
        call("get_trade_history", dict(account="E", start=DAY, end=DAY))["status"]
        == "history_unavailable"
    )
    save(f, {})
    with pytest.raises(ValueError):
        call("compare_strategies", {})


@pytest.fixture
def study():
    return dict(
        study="test_holm",
        alpha=0.05,
        candidate_ids=["a", "b", "c"],
        preregistered=True,
        holdout_reused=False,
        point_in_time_verified=True,
        all_periods_included=True,
        trials=[
            dict(
                id=k,
                status="complete",
                slippage_bps_per_side=10,
                fees_once=True,
                margin_interest="once",
                paired_out_of_sample=True,
                serial_dependence_accounted=True,
                p_value=p,
            )
            for k, p in [("c", 0.027), ("a", 0.01), ("b", 0.026)]
        ],
    )


def test_audit_stops_at_first_non_rejection(api, tmp_path, study):
    target = tmp_path / "offline-verification/stock-audit/test_holm.json"
    digest = save(target, study)
    out = api["invoke"]("audit_backtest", dict(study="test_holm"))
    assert out["status"] == "summary_checked" and out["holm_rejections"] == 1
    assert hashlib.sha256(target.read_bytes()).hexdigest() == digest
    study["trials"][2]["p_value"] = 0.025
    assert api["audit_study"](study)["holm_rejections"] == 3
    study["study"] = "wrong_id"
    save(target, study)
    with pytest.raises(ValueError):
        api["invoke"]("audit_backtest", dict(study="test_holm"))


def test_audit_incomplete_family(api, study):
    trials = study["trials"]
    trials.pop()
    trials[0]["status"] = "stopped"
    trials.append(trials[1])
    trials.append(dict(trials[1], id="other"))
    out = api["audit_study"](study)
    assert out["flags"] == dict(incomplete=1, missing=1, extra_or_duplicate=2)
    assert out["holm_rejections"] is None


@pytest.mark.parametrize(
    ("field", "value", "issue"),
    [
        ("fees_once", False, "costs_unverified"),
        ("slippage_bps_per_side", 0, "costs_unverified"),
        ("margin_interest", None, "costs_unverified"),
        ("serial_dependence_accounted", False, "test_design_unverified"),
        ("paired_out_of_sample", None, "test_design_unverified"),
        ("p_value", None, "unusable_p_value"),
        ("p_value", True, "unusable_p_value"),
        ("p_value", 1.01, "unusable_p_value"),
        ("p_value", float("nan"), "unusable_p_value"),
        ("all_periods_included", False, "coverage_unverified"),
        ("holdout_reused", True, "exploratory_or_unknown"),
        ("preregistered", None, "exploratory_or_unknown"),
        ("point_in_time_verified", False, "point_in_time_unverified"),
    ],
)
def test_audit_withhold_count(api, study, field, value, issue):
    (study if field in study else study["trials"][0])[field] = value
    out = api["audit_study"](study)
    assert out["status"] == "review_required" and out["flags"] == {issue: 1}
    assert out["holm_rejections"] is None


def test_audit_example(api):
    doc = SCRIPT.parents[1] / ".agents/skills/jp-research-audit/references/manifest.md"
    data = json.loads(doc.read_text(encoding="utf-8").split("```json")[1].split("```")[0])
    assert api["audit_study"](data)["holm_rejections"] == 0


def test_session_launcher_limits(api):
    import tomllib

    launcher = runpy.run_path(str(SCRIPT.with_name("start_stock_codex.py")))
    for enabled in (False, True):
        args = launcher["overrides"](enabled)
        assert set(args[::2]) == {"-c"}
        cfg = tomllib.loads("\n".join(args[1::2]))["mcp_servers"]
        assert set(cfg) == {"v1_stock", "jquants"}
        assert all(v["default_tools_approval_mode"] == "prompt" for v in cfg.values())
        assert set(cfg["v1_stock"]["enabled_tools"]) == set(api["TOOLS"])
        assert cfg["v1_stock"]["args"][-1] == str(SCRIPT)
        assert cfg["jquants"]["enabled"] is enabled
        assert cfg["jquants"]["url"] == "https://mcp.jquants.com/mcp"
        assert len(cfg["jquants"]["enabled_tools"]) == 4
