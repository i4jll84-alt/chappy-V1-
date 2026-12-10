import json
from datetime import datetime
from pathlib import Path

import pytest

from trading_system.research.plan_e_v2 import store as spot_store
from trading_system.research.plan_e_v3 import inputs, restrictions, store

DAY = "2026-12-11"
PREV = "2026-12-10"
CUTOFF = datetime.fromisoformat(DAY + "T08:15:00+09:00")


def bulletin():
    rows = []
    for group in range(1, 10):
        cells = [f"{group}001", "名称", "東京", "新規売停止", "2026/12/01", "-"]
        if group == 2:
            cells[3] = "新規買停止"
        if group == 3:
            cells[3] = "増担保規制"
        if group == 4:
            cells[3:5] = ["新規買停止", "2026/12/12"]
        cells = [f'<td class="ta1" id="{group}000">{cells[0]}</td>'] + [
            f'<td class="ta1g">{s}</td>' for s in cells[1:]
        ]
        rows.append("<tr>" + "".join(cells) + "</tr>")
    return (
        "<html>信用取引規制銘柄一覧 2026年12月10日現在<table>" + "".join(rows) + "</table></html>"
    ).encode("euc_jp")


def test_immutable_broker_evidence(tmp_path, monkeypatch):
    class Page:
        content = bulletin()

        def raise_for_status(self):
            return self

    monkeypatch.setattr(restrictions, "calendar_days", lambda *a, **kw: ({PREV: "1", DAY: "1"}, []))
    (tmp_path / "config").mkdir()
    (tmp_path / "config/plan-e-v3.json").touch()
    monkeypatch.setattr(restrictions.httpx, "get", lambda *a, **kw: Page())

    def clock():
        return CUTOFF.replace(minute=10)

    assert restrictions.capture_if_due(tmp_path, DAY, clock) == "saved"
    published, excluded, receipt = restrictions.read(tmp_path, DAY, CUTOFF)
    assert published == PREV
    assert set(excluded) == {"20010", "30010"}
    Page.content = bulletin().replace("新規売停止".encode("euc_jp"), "新規買停止".encode("euc_jp"))
    assert restrictions.capture_if_due(tmp_path, DAY, lambda: CUTOFF.replace(minute=12)) == "saved"
    _, revised, receipt = restrictions.read(tmp_path, DAY, CUTOFF)
    assert "10010" in revised
    assert len(list(restrictions.folder(tmp_path, DAY).glob("*.html"))) == 2
    Page.content = bulletin().replace(b"10", b"09", 1)
    assert (
        restrictions.capture_if_due(tmp_path, DAY, lambda: CUTOFF.replace(minute=14))
        == "unavailable"
    )
    assert restrictions.read(tmp_path, DAY, CUTOFF)[2] == receipt
    assert restrictions.capture_if_due(tmp_path, DAY, lambda: CUTOFF) is None
    folder = restrictions.folder(tmp_path, DAY)
    receipt["received_at"] = CUTOFF.isoformat()
    (folder / "receipt.json").write_text(json.dumps(receipt))
    with pytest.raises(ValueError, match="invalid"):
        restrictions.read(tmp_path, DAY, CUTOFF)
    receipt["received_at"] = clock().isoformat()
    (folder / "receipt.json").write_text(json.dumps(receipt))
    (folder / (receipt["sha256"] + ".html")).write_bytes(b"changed")
    with pytest.raises(ValueError, match="hash"):
        restrictions.read(tmp_path, DAY, CUTOFF)


def test_standard_margin_classes_and_prior_day_guard(tmp_path, monkeypatch):
    config = {"margin": {"min_maint_ratio_for_new_entry": 1}}
    state = {"margin_notional": 1000, "maint_ratio": 1}
    codes = ["10010", "20010", "30010", "40010", "50010", "60010"]

    def base(*args):
        return {
            "d_orders": [{"code": x} for x in codes],
            "d_ready": True,
            "refs": [],
            "errors": [],
            "gate": {"regime_headwind": False},
            "v_orders": [{"code": "77770"}],
        }

    monkeypatch.setattr(inputs.frozen, "prepare", base)
    monkeypatch.setattr(inputs, "calendar_days", lambda *a, **kw: ({DAY: "1"}, []))
    monkeypatch.setattr(
        restrictions, "read", lambda *a: (PREV, {"30010": ["増担保"]}, {"sha256": "a" * 64})
    )
    master = {x: dict(Date=PREV, Mkt="0112", Mrgn="1") for x in codes}
    master["10010"]["Mrgn"] = "2"
    master["40010"]["Mrgn"] = "3"
    master["50010"]["Date"] = "2026-12-09"
    master["60010"]["Mkt"] = "0101"
    monkeypatch.setattr(inputs, "dated_inputs", lambda *a: ({}, master, []))
    doc = inputs.prepare(tmp_path, PREV, DAY, CUTOFF, state, config)
    assert [o["code"] for o in doc["d_orders"]] == codes[:2]
    assert doc["gate"]["d_excluded_margin"] == 4
    for prior in (0.999, None):
        doc = inputs.prepare(tmp_path, PREV, DAY, CUTOFF, dict(state, maint_ratio=prior), config)
        assert doc["gate"]["d_margin_guard"] == "prior_maintenance_below_100"
        assert doc["d_orders"] == [] and doc["v_orders"]
    monkeypatch.setattr(restrictions, "read", lambda *a: ("2026-12-09", {}, {}))
    doc = inputs.prepare(tmp_path, PREV, DAY, CUTOFF, state, config)
    assert not doc["d_ready"] and not doc["d_orders"] and doc["v_orders"]


def test_credit_ledger_identity_and_exports(tmp_path):
    cfg = store.config(Path(__file__).resolve().parents[1])
    book, out = store.roots(tmp_path)
    with store.connect(book, cfg) as db:
        assert store.get_state(db)["cash"] == 5_000_000
        assert store.get_state(db)["maint_ratio"] is None
        with pytest.raises(ValueError, match="ledger_config_mismatch"):
            spot_store.get_state(db)
        store.export_logs(db, out, cfg)
    for path, key in [
        ("fwd_account_audit_log.csv", "margin_interest_paid"),
        ("fwd_order_execution_log.csv", "cash_effect_yen"),
        ("monitor_daily.csv", "maint_ratio"),
    ]:
        assert key in (out / path).read_text(encoding="utf8").splitlines()[0].split(",")
