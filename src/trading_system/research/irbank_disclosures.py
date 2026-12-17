"""Frozen disclosure inventory and quota-accounted PDFs; never historical PIT evidence.

SQLite keeps original response bytes, receipts, document index, and pagination
checkpoints in one transaction. Resumption selects an indexed pending job rather
than rescanning all archived pages. A 404 means unavailable, never no event.
"""

import hashlib
import io
import json
import re
import sqlite3
from datetime import date, datetime, time, timedelta
from importlib import import_module
from pathlib import Path
from urllib.parse import unquote

from pypdf import PdfReader
from pypdf.errors import PyPdfError

from trading_system.brokers.locking import single_writer
from trading_system.research.irbank_jsf import JST, Client, Halt, load_key, now, save
from trading_system.research.irbank_supplement import _freeze, _pinned
from trading_system.research.irbank_supplement import read_manifest as supplement
from trading_system.research.irbank_universe import sha

START, END = "2016-12-05", "2026-12-04"
MODE = "fixed_disclosures_v1"
PHASES = (
    "disclosure_list",
    "disclosure_buybacks",
    "disclosure_offerings",
    "disclosure_warrants",
    "disclosure_gemini",
)
DOC_ID = re.compile(r"(?:S[0-9A-Z]{7}|[0-9]{14})\Z")
DOCS = {
    "list": "https://docs.irbank.net/reference/disclosures/get-security-disclosures",
    "pdf": "https://docs.irbank.net/reference/disclosures/get-disclosure-pdf",
    "detail": "https://docs.irbank.net/reference/disclosures/get-disclosure-document",
    "quota": "https://docs.irbank.net/guides/errors-and-limits",
}


def signature(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _aware(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise Halt("disclosures_naive_source_time")
    return stamp


def classify(row):
    """Conservative title-only acquisition routing, not an event classifier.

    Corrections keep their primary queue; mixed themes are marked for later
    comparison but fetched once in the highest priority applicable queue.
    """
    title = (row.get("title") or "") + " " + (row.get("document_type") or "")
    compact = re.sub(r"[\s　]+", "", title)
    options = bool(re.search(r"ストック.?オプション|stock.?option|株式報酬", compact, re.I))
    disposal = bool(re.search(r"自己株式.{0,12}処分", compact))
    buyback = bool(re.search(r"自己株(?:式|券).{0,16}(?:取得|買付)|自社株買", compact))
    share_issue = r"新株(?:式)?(?:の)?発行|新株式.{0,20}発行|募集株式|公募増資|株式.{0,5}売出"
    offering = (
        bool(re.search(share_issue + r"|第三者割当", compact)) and not disposal and not options
    )
    warrant = bool(re.search(r"新株予約権|ワラント|ライツ.?オファリング", compact))
    if options and not re.search(r"新株予約権.{0,16}発行", compact):
        warrant = False
    # An allotment of warrants is not, by itself, an offering of ordinary shares.
    if warrant and not re.search(share_issue, compact):
        offering = False
    tags = [name for name, yes in zip(PHASES[1:4], (buyback, offering, warrant)) if yes]
    if not tags and (options or disposal):
        return None, []
    if not tags and re.search(
        r"自己株式|自社株|増資|新株|希薄化|資金調達|転換社債|有価証券届出書", compact
    ):
        tags = ["disclosure_gemini"]
    if len(tags) > 1:
        tags.append("mixed")
    if tags and options:
        tags.append("stock_option")
    if tags and re.search(r"訂正|変更|追加|補足|中止|取消", compact):
        tags.append("amendment")
    return (tags[0] if tags else None), tags


def _authorization(root):
    policy = json.loads((Path(root) / "acquisition-policy.json").read_bytes())
    auth = policy.get("disclosures_acquisition", {})
    if (
        auth.get("enabled") is not True
        or auth.get("start") != START
        or auth.get("end") != END
        or auth.get("expected_codes") != 4124
    ):
        raise Halt("disclosures_scope_not_authorized")
    return auth


def prepare(project, root):
    """Called under the shared dispatch lock. No network or outcome selection."""
    del project
    root = Path(root)
    auth = _authorization(root)
    original = supplement(root)
    codes = [job["code"] for job in original["jobs"]["weekly"]]
    if (
        len(codes) != 4124
        or len(set(codes)) != len(codes)
        or any(not re.fullmatch(r"[0-9A-Z]{4}", code) for code in codes)
    ):
        raise Halt("disclosures_original_universe_invalid")
    path = root / "disclosures/manifest.json"
    source_sha = sha(root / "supplement/manifest.json")
    if path.exists() or path.with_suffix(".json.sha256").exists():
        value = _pinned(path)
    else:
        value = {
            "mode": MODE,
            "created_at": now().isoformat(),
            "start": START,
            "end": END,
            "codes": sorted(codes),
            "codes_sha256": signature(sorted(codes)),
            "source_manifest_sha256": source_sha,
            "limit": 100,
            "listing_not_before": datetime.combine(
                date.fromisoformat(END) + timedelta(days=2), time(), JST
            ).isoformat(),
            "pdf_endpoint": "disclosures/{doc_id}/pdf",
            "publication_time_is_local_receipt": False,
            "historical_availability_verified": False,
            "selection": "Original fixed universe including delisted; no current-master filtering",
            "routing": "Title-only; buybacks, offerings, warrants, then related ambiguous Gemini",
            "docs": DOCS,
        }
        _freeze(path, value)
    if (
        value.get("mode") != MODE
        or (value.get("start"), value.get("end")) != (START, END)
        or value.get("codes") != sorted(codes)
        or value.get("codes_sha256") != signature(sorted(codes))
        or value.get("source_manifest_sha256") != source_sha
        or value.get("limit") != 100
        or value.get("listing_not_before")
        != datetime.combine(date.fromisoformat(END) + timedelta(days=2), time(), JST).isoformat()
    ):
        raise Halt("disclosures_manifest_changed")
    if auth.get("manifest_sha256") not in (None, sha(path)):
        raise Halt("disclosures_authorized_manifest_mismatch")
    return value


def validate_listing(code, request, status, body, last_stamp=None):
    if status == 404:
        return {}, [], None, last_stamp
    if status != 200:
        raise Halt("disclosures_cached_http_error")
    value = json.loads(body)
    if not isinstance(value, dict) or value.get("security_code") != code:
        raise Halt("disclosures_response_identity")
    if not re.fullmatch(r"[EG][0-9]{5}", str(value.get("edinet_code", ""))):
        raise Halt("disclosures_edinet_invalid")
    rows, cursor = value.get("disclosures"), value.get("next_cursor")
    if not isinstance(rows, list) or len(rows) > 100 or "next_cursor" not in value:
        raise Halt("disclosures_response_shape")
    if cursor is not None and (not isinstance(cursor, str) or not cursor or not rows):
        raise Halt("disclosures_cursor_invalid")
    if cursor is not None and cursor == request["params"].get("cursor"):
        raise Halt("disclosures_pagination_not_advancing")
    reason = value.get("reason")
    if not rows and (not isinstance(reason, dict) or reason.get("code") != "no_results"):
        raise Halt("disclosures_empty_reason_missing")
    if rows and reason is not None:
        raise Halt("disclosures_unexpected_empty_reason")
    ids = set()
    previous = _aware(last_stamp) if last_stamp else None
    for row in rows:
        if not isinstance(row, dict) or not DOC_ID.fullmatch(str(row.get("doc_id", ""))):
            raise Halt("disclosures_document_id_invalid")
        doc_id, source = row["doc_id"], row.get("source")
        if source not in ("edinet", "tdnet") or (doc_id.startswith("S")) != (source == "edinet"):
            raise Halt("disclosures_source_identity")
        if doc_id in ids:
            raise Halt("disclosures_duplicate_document")
        ids.add(doc_id)
        for field in ("title", "document_type", "source_url", "pdf_url"):
            if field not in row or (row[field] is not None and not isinstance(row[field], str)):
                raise Halt("disclosures_document_field_invalid")
        if "filing_date" not in row or "disclosed_at" not in row:
            raise Halt("disclosures_document_date_missing")
        if row["filing_date"] is not None:
            stamp = date.fromisoformat(row["filing_date"]).isoformat()
            if not START <= stamp <= END:
                raise Halt("disclosures_date_out_of_scope")
        if row["disclosed_at"] is not None:
            stamp = _aware(row["disclosed_at"])
            if not START <= stamp.astimezone(JST).date().isoformat() <= END:
                raise Halt("disclosures_timestamp_out_of_scope")
            if previous is not None and stamp > previous:
                raise Halt("disclosures_order_invalid")
            previous = stamp
    return value, rows, cursor, previous.isoformat() if previous else last_stamp


def validate_pdf(response):
    if response.status_code == 404:
        return None
    if response.status_code != 200:
        raise Halt("disclosures_pdf_http_error")
    return _validate_pdf_body(
        response.content,
        response.headers.get("content-type"),
        response.headers.get("x-attribution"),
    )


def _validate_pdf_body(body, content_type, header):
    if (
        (content_type or "").split(";", 1)[0].lower() != "application/pdf"
        or not body.startswith(b"%PDF-")
        or b"%%EOF" not in body[-1024:]
    ):
        raise Halt("disclosures_pdf_format_invalid")
    try:
        reader = PdfReader(io.BytesIO(body), strict=True)
        if reader.is_encrypted and not reader.decrypt(""):
            raise Halt("disclosures_pdf_unreadable")
        if not reader.pages:
            raise Halt("disclosures_pdf_unreadable")
    except (PyPdfError, ValueError, OSError) as exc:
        raise Halt("disclosures_pdf_unreadable") from exc
    try:
        attribution = json.loads(unquote(header)) if header else None
    except (ValueError, TypeError) as exc:
        raise Halt("disclosures_pdf_attribution_invalid") from exc
    if not isinstance(attribution, dict) or any(
        not isinstance(attribution.get(field), str) or not attribution[field]
        for field in ("source_label", "license_note")
    ):
        raise Halt("disclosures_pdf_attribution_missing")
    return attribution


class Archive:
    """The DB is the original-byte archive, not a disposable derived index."""

    def __init__(self, root, manifest):
        self.root = Path(root) / "disclosures"
        self.root.mkdir(parents=True, exist_ok=True)
        self.manifest = manifest
        self.pin = sha(self.root / "manifest.json")
        self.db = sqlite3.connect(self.root / "archive.sqlite")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS jobs(
              code TEXT PRIMARY KEY, cursor TEXT, last_stamp TEXT, state TEXT NOT NULL,
              pages INTEGER NOT NULL DEFAULT 0, rows INTEGER NOT NULL DEFAULT 0);
            CREATE INDEX IF NOT EXISTS jobs_breadth ON jobs(state,pages,code);
            CREATE TABLE IF NOT EXISTS pages(
              code TEXT NOT NULL, request_id TEXT NOT NULL, request TEXT NOT NULL,
              body BLOB NOT NULL, receipt TEXT NOT NULL, error TEXT,
              PRIMARY KEY(code,request_id));
            CREATE TABLE IF NOT EXISTS documents(
              doc_id TEXT PRIMARY KEY, source TEXT NOT NULL, metadata TEXT NOT NULL,
              phase TEXT, tags TEXT NOT NULL, order_key TEXT NOT NULL,
              state TEXT NOT NULL DEFAULT 'pending', not_before TEXT);
            CREATE INDEX IF NOT EXISTS documents_pending ON documents(phase,state,order_key);
            CREATE TABLE IF NOT EXISTS document_codes(
              doc_id TEXT NOT NULL, code TEXT NOT NULL, PRIMARY KEY(doc_id,code));
            CREATE TABLE IF NOT EXISTS bodies(
              doc_id TEXT PRIMARY KEY, body BLOB NOT NULL, receipt TEXT NOT NULL, error TEXT);
            CREATE TABLE IF NOT EXISTS pdf_revalidations(
              doc_id TEXT PRIMARY KEY, validated_at TEXT NOT NULL,
              original_receipt TEXT NOT NULL, original_error TEXT NOT NULL);
        """)
        old = self.db.execute("SELECT value FROM meta WHERE key='manifest'").fetchone()
        if old is None:
            if self.db.execute("SELECT count(*) FROM jobs").fetchone()[0]:
                raise Halt("disclosures_archive_manifest_missing")
            with self.db:
                self.db.execute("INSERT INTO meta VALUES('manifest',?)", (self.pin,))
                self.db.executemany(
                    "INSERT INTO jobs(code,state) VALUES(?,'pending')",
                    [(code,) for code in manifest["codes"]],
                )
        elif old[0] != self.pin:
            raise Halt("disclosures_archive_manifest_mismatch")

    def close(self):
        self.db.close()

    def _receipt(self, request, response, **extra):
        stamp = now().isoformat()
        return {
            "request": request,
            "manifest_sha256": self.pin,
            "http_status": response.status_code,
            "sha256": hashlib.sha256(response.content).hexdigest(),
            "retrieved_at": stamp,
            "available_as_of": stamp,
            "historical_availability_verified": False,
            "documentation": DOCS,
            **extra,
        }

    def next_listing(self):
        return self.db.execute(
            "SELECT * FROM jobs WHERE state='pending' ORDER BY pages,code LIMIT 1"
        ).fetchone()

    def listing(self, client, job):
        code = job["code"]
        params = {"from": START, "to": END, "limit": 100}
        if job["cursor"] is not None:
            params["cursor"] = job["cursor"]
        request = {"endpoint": f"securities/{code}/disclosures", "params": params}
        identity = signature(request)
        old = self.db.execute(
            "SELECT error FROM pages WHERE code=? AND request_id=?", (code, identity)
        ).fetchone()
        if old is not None:
            raise Halt(old["error"] or "disclosures_checkpoint_replay")
        response = client.get_resource(request["endpoint"], params, code=code)
        receipt = self._receipt(request, response, code=code, source="edinet/tdnet")
        failure = None
        try:
            _, rows, cursor, last_stamp = validate_listing(
                code, request, response.status_code, response.content, job["last_stamp"]
            )
            if cursor is not None:
                next_request = {**request, "params": {**params, "cursor": cursor}}
                if self.db.execute(
                    "SELECT 1 FROM pages WHERE code=? AND request_id=?",
                    (code, signature(next_request)),
                ).fetchone():
                    raise Halt("disclosures_cursor_cycle")
            for row in rows:
                if self.db.execute(
                    "SELECT 1 FROM document_codes WHERE doc_id=? AND code=?", (row["doc_id"], code)
                ).fetchone():
                    raise Halt("disclosures_duplicate_document_across_pages")
                old_doc = self.db.execute(
                    "SELECT metadata FROM documents WHERE doc_id=?", (row["doc_id"],)
                ).fetchone()
                if old_doc and json.loads(old_doc[0]) != row:
                    raise Halt("disclosures_document_metadata_conflict")
        except (Halt, ValueError, TypeError, KeyError) as exc:
            failure = str(exc) if isinstance(exc, Halt) else "disclosures_listing_schema_invalid"
        # Bad items retain their originals and are quarantined without blocking others.
        with self.db:
            self.db.execute(
                "INSERT INTO pages VALUES(?,?,?,?,?,?)",
                (
                    code,
                    identity,
                    json.dumps(request),
                    response.content,
                    json.dumps(receipt),
                    failure,
                ),
            )
            if failure is not None:
                self.db.execute(
                    "UPDATE jobs SET state='quarantined',pages=pages+1 WHERE code=?", (code,)
                )
            else:
                for row in rows:
                    phase, tags = classify(row)
                    disclosed = row.get("disclosed_at")
                    eligible = (
                        (_aware(disclosed) + timedelta(hours=24)).isoformat()
                        if disclosed and row["source"] == "tdnet"
                        else disclosed
                    )
                    self.db.execute(
                        "INSERT OR IGNORE INTO documents"
                        "(doc_id,source,metadata,phase,tags,order_key,not_before)"
                        " VALUES(?,?,?,?,?,?,?)",
                        (
                            row["doc_id"],
                            row["source"],
                            json.dumps(row),
                            phase,
                            json.dumps(tags),
                            hashlib.sha256(row["doc_id"].encode()).hexdigest(),
                            eligible,
                        ),
                    )
                    self.db.execute("INSERT INTO document_codes VALUES(?,?)", (row["doc_id"], code))
                self.db.execute(
                    "UPDATE jobs SET cursor=?,last_stamp=?,state=?,pages=pages+1,rows=rows+?"
                    " WHERE code=?",
                    (
                        cursor,
                        last_stamp,
                        "pending"
                        if cursor
                        else ("unavailable" if response.status_code == 404 else "complete"),
                        len(rows),
                        code,
                    ),
                )
        return failure

    def next_document(self, phase):
        return self.db.execute(
            "SELECT * FROM documents WHERE phase=? AND state='pending' ORDER BY order_key LIMIT 1",
            (phase,),
        ).fetchone()

    def document(self, client, job):
        if job["not_before"] and now() < _aware(job["not_before"]):
            raise Halt("disclosures_document_embargo_pending")
        doc_id = job["doc_id"]
        old = self.db.execute("SELECT error FROM bodies WHERE doc_id=?", (doc_id,)).fetchone()
        if old is not None:
            raise Halt(old["error"] or "disclosures_body_checkpoint_replay")
        request = {"endpoint": f"disclosures/{doc_id}/pdf", "params": {}}
        response = client.get_resource(request["endpoint"], {})
        metadata = json.loads(job["metadata"])
        failure = None
        try:
            attribution = validate_pdf(response)
        except Halt as exc:
            attribution, failure = None, str(exc)
        receipt = self._receipt(
            request,
            response,
            doc_id=doc_id,
            source=job["source"],
            provider_disclosed_at=metadata.get("disclosed_at"),
            filing_date=metadata.get("filing_date"),
            provider_earliest_redistribution_at=job["not_before"],
            provider_earliest_is_actual_availability=False,
            attribution=attribution,
            attribution_header=response.headers.get("x-attribution"),
            content_type=response.headers.get("content-type"),
            title_routing_tags=json.loads(job["tags"]),
            missing_reason="pdf_not_archived_or_unavailable"
            if response.status_code == 404
            else None,
        )
        with self.db:
            self.db.execute(
                "INSERT INTO bodies VALUES(?,?,?,?)",
                (doc_id, response.content, json.dumps(receipt), failure),
            )
            self.db.execute(
                "UPDATE documents SET state=? WHERE doc_id=?",
                (
                    "quarantined"
                    if failure
                    else ("unavailable" if response.status_code == 404 else "complete"),
                    doc_id,
                ),
            )
        return failure

    def revalidate_quarantined_pdfs(self, phase):
        """Recover verified archived PDFs without requesting or replacing the raw bytes."""
        recovered = set()
        with self.db:
            rows = self.db.execute(
                "SELECT b.doc_id,b.body,b.receipt,b.error FROM documents d "
                "JOIN bodies b USING(doc_id) WHERE d.phase=? AND d.state='quarantined' "
                "AND b.error='disclosures_pdf_unreadable'",
                (phase,),
            )
            for doc_id, body, original_receipt, error in rows:
                receipt = json.loads(original_receipt)
                if (
                    receipt.get("http_status") != 200
                    or receipt.get("doc_id") != doc_id
                    or receipt.get("manifest_sha256") != self.pin
                    or receipt.get("sha256") != hashlib.sha256(body).hexdigest()
                ):
                    raise Halt("disclosures_pdf_archive_identity_mismatch")
                try:
                    attribution = _validate_pdf_body(
                        body, receipt.get("content_type"), receipt.get("attribution_header")
                    )
                except Halt:
                    continue
                validated_at = now().isoformat()
                self.db.execute(
                    "INSERT INTO pdf_revalidations VALUES(?,?,?,?)",
                    (doc_id, validated_at, original_receipt, error),
                )
                receipt.update(attribution=attribution, revalidated_at=validated_at)
                self.db.execute(
                    "UPDATE bodies SET receipt=?,error=NULL WHERE doc_id=?",
                    (json.dumps(receipt), doc_id),
                )
                self.db.execute("UPDATE documents SET state='complete' WHERE doc_id=?", (doc_id,))
                recovered.add(doc_id)
            key = "failure_streak:" + phase
            row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            if row is not None:
                streak = json.loads(row[0])
                if streak["error"] == "disclosures_pdf_unreadable" and streak["item"] in recovered:
                    self.db.execute("DELETE FROM meta WHERE key=?", (key,))
        return len(recovered)

    def failure_streak(self, phase, failure=None, item=None):
        """Persist the systemic-error stop across batch limits and later runs."""
        key = "failure_streak:" + phase
        found = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        value = json.loads(found[0]) if found else {"count": 0, "error": None, "item": None}
        if item is not None:
            if failure is None:
                value = {"count": 0, "error": None, "item": None}
            elif value["error"] == failure and value["item"] != item:
                value = {"count": value["count"] + 1, "error": failure, "item": item}
            else:
                value = {"count": 1, "error": failure, "item": item}
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, json.dumps(value)))
        if value["count"] >= 3:
            raise Halt("disclosures_systemic_schema_review_required:" + value["error"])

    def progress(self, phase):
        table = "jobs" if phase == PHASES[0] else "documents"
        where, args = ("", ()) if table == "jobs" else (" WHERE phase=?", (phase,))
        counts = dict(
            self.db.execute(
                f"SELECT state,count(*) FROM {table}{where} GROUP BY state", args
            ).fetchall()
        )
        result = {
            "jobs": sum(counts.values()),
            "complete": counts.get("complete", 0)
            + counts.get("unavailable", 0)
            + counts.get("quarantined", 0),
            "valid_complete": counts.get("complete", 0),
            "remaining": counts.get("pending", 0),
            "unavailable": counts.get("unavailable", 0),
            "quarantined": counts.get("quarantined", 0),
            "empty": 0,
            "phase_attempts_complete": not counts.get("pending", 0),
            "archive_complete": not any(
                counts.get(k, 0) for k in ("pending", "quarantined", "unavailable")
            ),
            "coverage_complete": False,
            "historical_availability_verified": False,
        }
        if table == "jobs":
            result["rows"], result["pages"] = self.db.execute(
                "SELECT coalesce(sum(rows),0),coalesce(sum(pages),0) FROM jobs"
            ).fetchone()
            result["empty"] = self.db.execute(
                "SELECT count(*) FROM jobs WHERE state='complete' AND rows=0"
            ).fetchone()[0]
            result["unique_documents"] = self.db.execute(
                "SELECT count(*) FROM documents"
            ).fetchone()[0]
            if result["phase_attempts_complete"]:
                pending = dict(
                    self.db.execute(
                        "SELECT phase,count(*) FROM documents WHERE state='pending'"
                        " AND phase IS NOT NULL"
                        " GROUP BY phase"
                    ).fetchall()
                )
                result["pending_documents_by_phase"] = {
                    name: pending.get(name, 0) for name in PHASES[1:]
                }
        return result


def run(project, root, max_requests=950, phase="disclosure_list", deadline=None):
    """Resume one phase with the shared Client quota ledger and dispatcher lock.

    ``deadline`` is an optional aware datetime. Client still enforces its own
    request deadline/retries and authorization window before every HTTP attempt.
    """
    if phase not in PHASES:
        raise ValueError("disclosures_invalid_phase")
    if deadline is not None and deadline.utcoffset() is None:
        raise ValueError("disclosures_deadline_must_be_aware")
    root, project = Path(root), Path(project)
    report = {
        "phase": phase,
        "state": "running",
        "reason": None,
        "requests_this_run": 0,
        "complete": 0,
        "remaining": 0,
        "unavailable": 0,
        "empty": 0,
        "quarantined": 0,
        "errors": 0,
        "started_at": now().isoformat(),
    }
    archive, client = None, None
    with single_writer(root / "dispatch"):
        try:
            manifest = prepare(project, root)
            archive = Archive(root, manifest)
            if phase != PHASES[0]:
                try:
                    import_module("cryptography.hazmat.primitives.ciphers")
                except ImportError as exc:
                    raise Halt("disclosures_pdf_crypto_dependency_missing") from exc
                report["revalidated"] = archive.revalidate_quarantined_pdfs(phase)
            archive.failure_streak(phase)
            if phase == PHASES[0] and now() < _aware(manifest["listing_not_before"]):
                raise Halt("disclosures_listing_redistribution_wait")
            if phase != PHASES[0] and archive.next_listing() is not None:
                raise Halt("disclosures_inventory_pending")
            if (
                phase == PHASES[-1]
                and archive.db.execute(
                    "SELECT 1 FROM documents WHERE phase IN (?,?,?) AND state='pending' LIMIT 1",
                    PHASES[1:4],
                ).fetchone()
            ):
                raise Halt("disclosures_primary_documents_pending")
            while True:
                job = archive.next_listing() if phase == PHASES[0] else archive.next_document(phase)
                if job is None:
                    report["state"] = "complete"
                    break
                if deadline is not None and now() >= deadline:
                    raise Halt("disclosures_run_deadline")
                if client is None:
                    client = Client(root, load_key(project), max_requests)
                if phase == PHASES[0]:
                    failure = archive.listing(client, job)
                else:
                    failure = archive.document(client, job)
                report["errors"] += int(failure is not None)
                archive.failure_streak(
                    phase, failure, job["code"] if phase == PHASES[0] else job["doc_id"]
                )
        except Halt as exc:
            report.update(state="stopped", reason=str(exc))
        except (OSError, ValueError, TypeError, KeyError, sqlite3.DatabaseError) as exc:
            report.update(
                state="failed", reason="disclosures_storage_or_validation_" + type(exc).__name__
            )
            report["errors"] += 1
        finally:
            if archive:
                report.update(archive.progress(phase))
                archive.close()
            if client:
                report["requests_this_run"] = client.sent
                client.close()
            report["finished_at"] = now().isoformat()
            save(root / "disclosures/progress" / (phase + ".json"), report)
    return report
