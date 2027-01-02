"""Verified daily J-Quants bulk files for the Plan F paper screen."""

import ast
import csv
import gzip
import hashlib
import io
import json
import re
import zlib
from datetime import date, datetime, timedelta

ENDPOINTS = {"summary": "/fins/summary", "margin-alert": "/markets/margin-alert"}
BULK_URL = "https://api.jquants.com/v2/bulk/get"
ARCHIVES = ("data/research/public-supply-20261205", "data/jquants/plan-f-inputs")
SUMMARY = (
    "DiscDate Code DiscTime DiscNo DocType CurPerType CurFYSt CurFYEn NxtFYSt NxtFYEn "
    "OP FOP FOP2Q NxFOP NxFOP2Q"
).split()
REASONS = ("RestrictedByJSF", "Restricted", "UnclearOrSecOnAlert")


class MissingInput(ValueError):
    """Insufficient evidence for a paper decision at the supplied cutoff."""


def names(kind, day):
    stamp = date.fromisoformat(day).strftime("%Y%m%d")
    ep = endpoint(kind).lstrip("/")
    return f"jq-{kind}-{stamp}", f"{ep}/live/{ep.replace('/', '_')}_{stamp}.csv.gz"


def endpoint(kind):
    # Preserve Plan F's two input kinds and refresh loop.
    return "/fins/earnings-date" if kind == "earnings-date" else ENDPOINTS[kind]


def timestamp(value):
    instant = datetime.fromisoformat(value)
    if instant.utcoffset() is None:
        raise ValueError("missing timezone")
    return instant


def restriction(row):
    flags = ast.literal_eval(row["PubReason"])
    if not isinstance(flags, dict) or any(str(flags.get(k)) not in ("0", "1") for k in REASONS):
        raise ValueError("invalid restriction flags")
    code = row["TSEMrgnRegCls"]
    if code not in ("001", "002", "003", "004", "005", "101"):
        raise ValueError("unknown regulation class")
    return code in ("003", "004", "005", "101") or any(str(flags[k]) == "1" for k in REASONS)


def parse_day(raw, kind, day):
    is_fin = kind == "summary"
    fields = SUMMARY if is_fin else ["PubDate", "Code", "TSEMrgnRegCls", "PubReason"]
    if kind == "earnings-date":
        fields = ["PubDate", "Code", "SchDate", "FQName", "FYE"]
    reader = csv.DictReader(io.StringIO(gzip.decompress(raw).decode("utf-8-sig")), strict=True)
    header = reader.fieldnames or []
    if set(fields) - set(header) or len(header) != len(set(header)):
        raise ValueError("schema")
    rows, seen = [], set()
    for row in reader:
        if None in row or None in row.values() or row[fields[0]] != day:
            raise ValueError("incomplete row or wrong date")
        if not re.fullmatch("[0-9A-Z]{5}", row["Code"]):
            raise ValueError("invalid code")
        if kind == "earnings-date":
            if row["SchDate"] and date.fromisoformat(row["SchDate"]) < date.fromisoformat(day):
                raise ValueError("scheduled date precedes publication")
            rows.append({k: row[k] for k in fields})
            continue
        identity = row["DiscNo"] if is_fin else row["Code"]
        if not identity or identity in seen:
            raise ValueError("duplicate or missing identity")
        seen.add(identity)
        if is_fin:
            datetime.strptime(row["DiscTime"], "%H:%M:%S" if len(row["DiscTime"]) == 8 else "%H:%M")
            if not row["DocType"]:
                raise ValueError("missing type")
        else:
            restriction(row)
        rows.append(row if is_fin else {k: row[k] for k in fields})
    if kind == "margin-alert" and not rows:
        raise ValueError("empty restrictions")
    return rows


def _latest(project, kind, day, cutoff, *, archives=None):
    name, key = names(kind, day)
    versions = []
    for folder in ARCHIVES if archives is None else archives:
        root = project / folder
        for path in sorted((root / "receipts" / name).glob("*.json")):
            doc = json.loads(path.read_bytes())
            observed = timestamp(doc["downloaded_at"])
            if observed > cutoff:
                continue
            available = observed + timedelta(seconds=1)
            if "available_at" in doc:
                available = max(available, timestamp(doc["available_at"]))
            if available > cutoff:
                continue
            modified = timestamp(doc["last_modified"])
            digest = doc["sha256"]
            if (
                modified > observed
                or doc.get("url", doc.get("source")) != BULK_URL
                or doc["endpoint"] != endpoint(kind)
                or doc["object_key"] != key
                or not re.fullmatch("[a-f0-9]{64}", digest)
                or doc["file"] != f"raw/{name}/{digest}.csv.gz"
            ):
                raise ValueError("receipt mismatch")
            versions.append((modified, available, digest, root, doc, path))
    if not versions:
        return None
    latest = max(v[0] for v in versions)
    current = [v for v in versions if v[0] == latest]
    if len({v[2] for v in current}) != 1:
        raise ValueError("conflicting bulk versions")
    modified, available, digest, root, doc, path = min(current, key=lambda v: v[1])
    raw = (root / doc["file"]).read_bytes()
    if len(raw) != doc["bytes"] or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("raw digest")
    rows = parse_day(raw, kind, day)
    if doc.get("rows", len(rows)) != len(rows):
        raise ValueError("row count")
    return rows, {
        "date": day,
        "endpoint": endpoint(kind),
        "sha256": digest,
        "receipt": path.relative_to(project).as_posix(),
        "rows": len(rows),
        "observed_at": doc["downloaded_at"],
        "available_at": available.isoformat(),
        "last_modified": modified.isoformat(),
    }


def daily(project, kind, day, cutoff, *, required=True, archives=None):
    label = "決算予定" if kind == "earnings-date" else "決算" if kind == "summary" else "信用規制"
    try:
        result = _latest(project, kind, day, cutoff, archives=archives)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        SyntaxError,
        csv.Error,
        EOFError,
        zlib.error,
    ) as exc:
        raise MissingInput(f"{label} {day} 原本検証エラー") from exc
    if result is None and required:
        raise MissingInput(f"{label} {day} 利用可能な日次原本なし")
    return result
