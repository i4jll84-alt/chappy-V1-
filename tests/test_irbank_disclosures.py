"""Offline contract, atomic checkpoint, full-universe and unavailable-data tests."""

import io
import json
import sqlite3
from datetime import datetime
from urllib.parse import quote

import httpx
import pytest
from pypdf import PdfWriter

from trading_system.research import irbank_disclosures as m
from trading_system.research import irbank_jsf as jsf


def document(code="7203", title="自己株式の取得状況に関するお知らせ", **changes):
    return {
        "doc_id": "S000" + code,
        "source": "edinet",
        "document_type": None,
        "title": title,
        "filing_date": "2026-11-30",
        "disclosed_at": "2026-11-30T06:00:00+00:00",
        "source_url": "https://example.invalid/official",
        "pdf_url": "https://example.invalid/must-not-fetch.pdf",
        **changes,
    }


def listing(code="7203", rows=None, cursor=None, status=200):
    if status != 200:
        return httpx.Response(status, json={"error": {"code": "not_found"}})
    if rows is None:
        rows = [document(code)]
    return httpx.Response(
        200,
        json={
            "security_code": code,
            "edinet_code": "E02144",
            "disclosures": rows,
            "next_cursor": cursor,
            "reason": {"code": "no_results", "message": "unavailable or no matching data"}
            if not rows
            else None,
        },
    )


def pdf(status=200, *, password=None):
    if status != 200:
        return httpx.Response(status, json={"error": {"code": "not_found"}})
    writer, output = PdfWriter(), io.BytesIO()
    writer.add_blank_page(width=200, height=200)
    if password is not None:
        writer.encrypt(password, algorithm="AES-256")
    writer.write(output)
    attribution = {"source_label": "金融庁 EDINET / TDnet", "license_note": "test"}
    return httpx.Response(
        200,
        content=output.getvalue(),
        headers={
            "Content-Type": "application/pdf",
            "X-Attribution": quote(json.dumps(attribution)),
        },
    )


class FakeClient:
    calls = []
    allowance = 950
    responses = None

    def __init__(self, *args):
        self.sent = 0

    def get_resource(self, endpoint, params, **kwargs):
        if self.sent >= self.allowance:
            raise jsf.Halt("run_request_limit")
        self.sent += 1
        self.calls.append((endpoint, dict(params), kwargs))
        if self.responses is not None:
            return self.responses.pop(0)
        return pdf() if endpoint.endswith("/pdf") else listing(endpoint.split("/")[1])

    def close(self):
        pass


@pytest.fixture
def setup(tmp_path, monkeypatch):
    jsf.save(tmp_path / "supplement/manifest.json", {"synthetic": True})
    manifest = {
        "mode": m.MODE,
        "codes": ["7203", "9999"],
        "start": m.START,
        "end": m.END,
        "listing_not_before": "2026-12-06T00:00:00+09:00",
    }
    m._freeze(tmp_path / "disclosures/manifest.json", manifest)
    monkeypatch.setattr(m, "prepare", lambda *_: manifest)
    monkeypatch.setattr(m, "now", lambda: datetime(2026, 12, 10, 19, tzinfo=jsf.JST))
    monkeypatch.setattr(m, "Client", FakeClient)
    monkeypatch.setattr(m, "load_key", lambda _: "synthetic-secret")
    FakeClient.calls, FakeClient.allowance, FakeClient.responses = [], 950, None
    return tmp_path, manifest


def test_resume_starts_at_pending_job_and_never_rescans_completed_pages(setup):
    root, _ = setup
    FakeClient.allowance = 1
    first = m.run(root, root)
    assert (first["state"], first["complete"], first["remaining"]) == ("stopped", 1, 1)
    second = m.run(root, root)
    assert (second["state"], second["requests_this_run"], second["complete"]) == ("complete", 1, 2)
    assert second["pages"] == 2
    assert second["pending_documents_by_phase"] == {
        "disclosure_buybacks": 2,
        "disclosure_offerings": 0,
        "disclosure_warrants": 0,
        "disclosure_gemini": 0,
    }
    third = m.run(root, root)
    assert third["state"] == "complete" and third["requests_this_run"] == 0
    assert len(FakeClient.calls) == 2
    assert all(call[1] == {"from": m.START, "to": m.END, "limit": 100} for call in FakeClient.calls)


def test_revalidate_encrypted_archive_and_resume_without_refetch(setup, monkeypatch):
    root, _ = setup
    assert m.run(root, root)["state"] == "complete"
    original = m.validate_pdf

    def reject_encrypted(response):
        raise m.Halt("disclosures_pdf_unreadable")

    monkeypatch.setattr(m, "validate_pdf", reject_encrypted)
    FakeClient.responses = [pdf(password="")]
    FakeClient.allowance = 1
    rejected = m.run(root, root, phase=m.PHASES[1])
    assert rejected["quarantined"] == 1 and rejected["remaining"] == 1
    doc_id = FakeClient.calls[-1][0].split("/")[1]
    with sqlite3.connect(root / "disclosures/archive.sqlite") as db:
        body, old_receipt = db.execute(
            "SELECT body,receipt FROM bodies WHERE doc_id=?", (doc_id,)
        ).fetchone()
        db.execute(
            "UPDATE meta SET value=? WHERE key=?",
            (
                json.dumps({"count": 3, "error": "disclosures_pdf_unreadable", "item": doc_id}),
                "failure_streak:" + m.PHASES[1],
            ),
        )
    monkeypatch.setattr(m, "validate_pdf", original)
    FakeClient.responses = [pdf(password="")]
    resumed = m.run(root, root, phase=m.PHASES[1])
    assert resumed["state"] == "complete" and resumed["revalidated"] == 1
    assert resumed["valid_complete"] == 2 and resumed["requests_this_run"] == 1
    assert FakeClient.calls[-1][0] != FakeClient.calls[-2][0]
    with sqlite3.connect(root / "disclosures/archive.sqlite") as db:
        actual, new_receipt = db.execute(
            "SELECT body,receipt FROM bodies WHERE doc_id=?", (doc_id,)
        ).fetchone()
        audit = db.execute(
            "SELECT original_receipt FROM pdf_revalidations WHERE doc_id=?", (doc_id,)
        ).fetchone()
    assert actual == body and audit == (old_receipt,)
    assert json.loads(new_receipt)["retrieved_at"] == json.loads(old_receipt)["retrieved_at"]
    repeat = m.run(root, root, phase=m.PHASES[1])
    assert repeat["revalidated"] == 0 and repeat["requests_this_run"] == 0


def test_pdf_requires_readable_pages_and_attribution_even_with_empty_password():
    assert m.validate_pdf(pdf(password=""))["license_note"] == "test"
    with pytest.raises(m.Halt, match="disclosures_pdf_unreadable"):
        m.validate_pdf(pdf(password="fixture requires a password"))
    response = pdf(password="")
    del response.headers["x-attribution"]
    with pytest.raises(m.Halt, match="disclosures_pdf_attribution_missing"):
        m.validate_pdf(response)


def test_cursor_resume_preserves_conditions_and_validates_cross_page_order(setup):
    root, _ = setup
    FakeClient.allowance = 1
    FakeClient.responses = [listing(cursor="opaque/cursor+1")]
    assert m.run(root, root)["remaining"] == 2
    FakeClient.allowance = 2
    FakeClient.responses = [
        listing("9999"),
        listing(rows=[document(doc_id="S0009998", disclosed_at="2026-11-29T06:00:00Z")]),
    ]
    report = m.run(root, root)
    assert report["complete"] == 2 and report["state"] == "complete"
    assert FakeClient.calls[2][1] == {
        "from": m.START,
        "to": m.END,
        "limit": 100,
        "cursor": "opaque/cursor+1",
    }


def test_pdf_bytes_receipt_attribution_and_shared_client_route(setup):
    root, _ = setup
    assert m.run(root, root)["state"] == "complete"
    result = m.run(root, root, phase=m.PHASES[1])
    assert (result["state"], result["complete"], result["requests_this_run"]) == ("complete", 2, 2)
    assert all(
        c[0].startswith("disclosures/S") and c[0].endswith("/pdf") for c in FakeClient.calls[2:]
    )
    with sqlite3.connect(root / "disclosures/archive.sqlite") as db:
        raw, raw_receipt = db.execute("SELECT body,receipt FROM bodies LIMIT 1").fetchone()
    receipt = json.loads(raw_receipt)
    assert raw.startswith(b"%PDF-")
    assert (
        receipt["source"] == "edinet"
        and receipt["attribution"]["source_label"] == "金融庁 EDINET / TDnet"
    )
    assert receipt["provider_disclosed_at"] != receipt["retrieved_at"]
    assert receipt["available_as_of"] == receipt["retrieved_at"]
    assert receipt["historical_availability_verified"] is False
    assert m.run(root, root, phase=m.PHASES[1])["requests_this_run"] == 0


def test_missing_delisted_and_empty_are_separate_and_not_no_event(setup):
    root, _ = setup
    FakeClient.responses = [listing(rows=[]), listing("9999", status=404)]
    report = m.run(root, root)
    assert report["complete"] == 2 and report["empty"] == 1 and report["unavailable"] == 1
    assert (
        report["coverage_complete"] is False and report["historical_availability_verified"] is False
    )


def test_missing_pdf_archived_once_and_remains_explicitly_unavailable(setup):
    root, _ = setup
    m.run(root, root)
    FakeClient.responses = [pdf(404), pdf()]
    report = m.run(root, root, phase=m.PHASES[1])
    assert report["state"] == "complete" and report["unavailable"] == 1
    with sqlite3.connect(root / "disclosures/archive.sqlite") as db:
        receipts = [json.loads(r[0]) for r in db.execute("SELECT receipt FROM bodies")]
    assert any(r["missing_reason"] == "pdf_not_archived_or_unavailable" for r in receipts)
    assert m.run(root, root, phase=m.PHASES[1])["requests_this_run"] == 0


def test_shared_issuer_document_is_deduplicated_but_both_codes_retained(setup):
    root, _ = setup
    same = document()
    FakeClient.responses = [listing(rows=[same]), listing("9999", rows=[same])]
    assert m.run(root, root)["unique_documents"] == 1
    FakeClient.responses = None
    report = m.run(root, root, phase=m.PHASES[1])
    assert report["requests_this_run"] == 1 and report["complete"] == 1
    with sqlite3.connect(root / "disclosures/archive.sqlite") as db:
        assert db.execute("SELECT count(*) FROM document_codes").fetchone()[0] == 2


def test_tdnet_receipt_separates_regulatory_time_embargo_and_actual_local_receipt(setup):
    root, _ = setup
    same = document(doc_id="20261130000001", source="tdnet", source_url=None)
    FakeClient.responses = [listing(rows=[same]), listing("9999", rows=[])]
    m.run(root, root)
    FakeClient.responses = None
    assert m.run(root, root, phase=m.PHASES[1])["complete"] == 1
    with sqlite3.connect(root / "disclosures/archive.sqlite") as db:
        receipt = json.loads(db.execute("SELECT receipt FROM bodies").fetchone()[0])
    assert receipt["source"] == "tdnet"
    assert receipt["provider_disclosed_at"] == "2026-11-30T06:00:00+00:00"
    assert receipt["provider_earliest_redistribution_at"] == "2026-12-01T06:00:00+00:00"
    assert receipt["provider_earliest_is_actual_availability"] is False
    assert receipt["available_as_of"] == "2026-12-10T19:00:00+09:00"


def test_pdf_invalid_original_quarantined_and_next_target_succeeds(setup):
    root, _ = setup
    m.run(root, root)
    FakeClient.responses = [httpx.Response(200, content=b"<html>unexpected</html>"), pdf()]
    first = m.run(root, root, phase=m.PHASES[1])
    assert first["state"] == "complete" and first["quarantined"] == 1
    assert first["valid_complete"] == 1 and first["empty"] == 0
    assert first["archive_complete"] is False and first["phase_attempts_complete"] is True
    calls = len(FakeClient.calls)
    assert m.run(root, root, phase=m.PHASES[1])["quarantined"] == 1
    assert len(FakeClient.calls) == calls


@pytest.mark.parametrize("kind", ["cycle", "duplicate", "order"])
def test_cross_page_cycle_duplicate_and_source_order_are_rejected(setup, kind):
    root, _ = setup
    FakeClient.allowance = 1
    FakeClient.responses = [listing(cursor="second")]
    m.run(root, root)
    if kind == "cycle":
        second = listing(rows=[document(doc_id="S0009998")], cursor="second")
        reason = "disclosures_pagination_not_advancing"
    elif kind == "duplicate":
        second = listing()
        reason = "disclosures_duplicate_document_across_pages"
    else:
        second = listing(rows=[document(doc_id="S0009998", disclosed_at="2026-12-01T06:00:00Z")])
        reason = "disclosures_order_invalid"
    FakeClient.allowance = 2
    FakeClient.responses = [listing("9999", rows=[]), second]
    report = m.run(root, root)
    assert report["quarantined"] == 1 and report["rows"] == 1
    assert report["state"] == "complete" and report["valid_complete"] == 1
    with sqlite3.connect(root / "disclosures/archive.sqlite") as db:
        assert db.execute("SELECT error FROM pages WHERE error IS NOT NULL").fetchone()[0] == reason


@pytest.mark.parametrize(
    "mutation,reason",
    [
        (lambda d: d.update(next_cursor="same"), "disclosures_pagination_not_advancing"),
        (
            lambda d: d["disclosures"][0].update(filing_date="2010-01-01"),
            "disclosures_date_out_of_scope",
        ),
        (lambda d: d["disclosures"][0].update(source="tdnet"), "disclosures_source_identity"),
        (lambda d: d.update(disclosures=d["disclosures"] * 2), "disclosures_duplicate_document"),
        (lambda d: d.update(security_code="9999"), "disclosures_response_identity"),
    ],
)
def test_listing_schema_rejects_identity_cursor_duplicate_and_outside_period(mutation, reason):
    data = listing().json()
    mutation(data)
    request = {"params": {"cursor": "same"}}
    with pytest.raises(jsf.Halt, match=reason):
        m.validate_listing("7203", request, 200, json.dumps(data).encode())


def test_malformed_listing_is_retained_quarantined_and_does_not_block_next_target(setup):
    root, _ = setup
    FakeClient.responses = [httpx.Response(200, content=b"not-json"), listing("9999")]
    first = m.run(root, root)
    assert first["state"] == "complete" and first["quarantined"] == 1
    assert first["valid_complete"] == 1 and first["archive_complete"] is False
    assert m.run(root, root)["requests_this_run"] == 0
    assert len(FakeClient.calls) == 2
    with sqlite3.connect(root / "disclosures/archive.sqlite") as db:
        assert (
            db.execute("SELECT body FROM pages WHERE error IS NOT NULL").fetchone()[0]
            == b"not-json"
        )


def test_three_identical_errors_on_distinct_items_stop_across_batches(setup):
    root, manifest = setup
    manifest["codes"] += ["9998", "9997"]
    jsf.save(root / "disclosures/manifest.json", manifest)
    (root / "disclosures/manifest.json.sha256").write_text(
        m.sha(root / "disclosures/manifest.json")
    )
    FakeClient.allowance = 1
    FakeClient.responses = [httpx.Response(200, content=b"not-json") for _ in range(3)]
    assert m.run(root, root)["reason"] == "run_request_limit"
    assert m.run(root, root)["reason"] == "run_request_limit"
    third = m.run(root, root)
    assert (
        third["reason"]
        == "disclosures_systemic_schema_review_required:disclosures_listing_schema_invalid"
    )
    assert third["quarantined"] == 3 and third["remaining"] == 1
    assert m.run(root, root)["requests_this_run"] == 0
    assert len(FakeClient.calls) == 3


def test_atomic_page_and_checkpoint_rollback_together(setup):
    root, manifest = setup
    archive = m.Archive(root, manifest)
    archive.db.execute(
        "CREATE TRIGGER fail_checkpoint BEFORE UPDATE ON jobs BEGIN SELECT RAISE(ABORT,'test'); END"
    )
    with pytest.raises(sqlite3.IntegrityError):
        archive.listing(FakeClient(), archive.next_listing())
    assert archive.db.execute("SELECT count(*) FROM pages").fetchone()[0] == 0
    assert archive.db.execute("SELECT count(*) FROM documents").fetchone()[0] == 0
    assert archive.next_listing()["code"] == "7203"
    archive.close()


@pytest.mark.parametrize(
    "title,phase",
    [
        ("自己株式取得に係る事項の決定に関するお知らせ", "disclosure_buybacks"),
        ("自己株式立会外買付取引（ToSTNeT-3）による買付けの結果", "disclosure_buybacks"),
        ("（訂正）自己株式の取得状況について", "disclosure_buybacks"),
        ("第三者割当による新株式の発行に関するお知らせ", "disclosure_offerings"),
        ("株式の売出し及び新株式発行", "disclosure_offerings"),
        ("第三者割当による第10回新株予約権の発行", "disclosure_warrants"),
        ("株式報酬としての新株予約権の発行", "disclosure_warrants"),
        ("新株予約権の行使状況", "disclosure_warrants"),
        ("新株式及び新株予約権の発行", "disclosure_offerings"),
        ("資金調達に関する補足説明", "disclosure_gemini"),
        ("第三者割当による自己株式の処分", None),
        ("ストックオプションの権利確定条件の変更", None),
        ("決算短信", None),
    ],
)
def test_title_routing_is_acquisition_only_and_preserves_relevant_amendments(title, phase):
    assert m.classify(document(title=title))[0] == phase


def test_mixed_titles_keep_comparator_tags_and_single_primary_queue():
    phase, tags = m.classify(document(title="自己株式の取得及び新株予約権の発行に関するお知らせ"))
    assert phase == "disclosure_buybacks" and "mixed" in tags and "disclosure_warrants" in tags


def test_inventory_and_primary_phases_gate_body_and_gemini(setup):
    root, _ = setup
    assert m.run(root, root, phase=m.PHASES[1])["reason"] == "disclosures_inventory_pending"
    assert not FakeClient.calls
    m.run(root, root)
    assert (
        m.run(root, root, phase=m.PHASES[-1])["reason"] == "disclosures_primary_documents_pending"
    )


def test_listing_lag_wait_and_deadline_stop_before_api(setup, monkeypatch):
    root, _ = setup
    monkeypatch.setattr(m, "now", lambda: datetime(2026, 12, 5, 19, tzinfo=jsf.JST))
    assert m.run(root, root)["reason"] == "disclosures_listing_redistribution_wait"
    monkeypatch.setattr(m, "now", lambda: datetime(2026, 12, 10, 19, tzinfo=jsf.JST))
    assert m.run(root, root, deadline=m.now())["reason"] == "disclosures_run_deadline"
    assert not FakeClient.calls


@pytest.mark.parametrize("kind", ["content_type", "attribution", "corrupt"])
def test_pdf_validation_refuses_html_bad_attribution_and_corrupt_file(kind):
    response = pdf()
    headers = dict(response.headers)
    body = response.content
    if kind == "content_type":
        headers["content-type"] = "text/html"
    elif kind == "attribution":
        headers["x-attribution"] = "not-json"
    else:
        body = b"%PDF-1.7\nnot a PDF\n%%EOF"
    with pytest.raises(jsf.Halt, match="disclosures_pdf_"):
        m.validate_pdf(httpx.Response(200, headers=headers, content=body))


def test_prepare_pins_all_4124_original_codes_including_former_codes(tmp_path, monkeypatch):
    codes = [f"{i:04}" for i in range(4124)]
    jsf.save(
        tmp_path / "acquisition-policy.json",
        {
            "disclosures_acquisition": {
                "enabled": True,
                "start": m.START,
                "end": m.END,
                "expected_codes": 4124,
            }
        },
    )
    jsf.save(tmp_path / "supplement/manifest.json", {"synthetic": True})
    monkeypatch.setattr(
        m,
        "supplement",
        lambda _: {"jobs": {"weekly": [{"code": code} for code in reversed(codes)]}},
    )
    first = m.prepare(tmp_path, tmp_path)
    assert first["codes"] == codes and first["limit"] == 100
    assert first["start"] == "2016-12-05" and first["end"] == "2026-12-04"
    assert first["listing_not_before"] == "2026-12-06T00:00:00+09:00"
    assert m.prepare(tmp_path, tmp_path) == first
    jsf.save(tmp_path / "supplement/manifest.json", {"synthetic": "changed"})
    with pytest.raises(jsf.Halt, match="disclosures_manifest_changed"):
        m.prepare(tmp_path, tmp_path)
