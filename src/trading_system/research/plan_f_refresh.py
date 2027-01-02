"""Bounded morning fallback. Never called by the paper decision engine."""

import hashlib
import json
import os
from datetime import time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from trading_system.history_download import HistoryClient, validate_rows
from trading_system.research import plan_f_report
from trading_system.research.daytrade_universe import calendar_days
from trading_system.research.plan_f_sources import (
    ARCHIVES,
    BULK_URL,
    ENDPOINTS,
    daily,
    endpoint,
    names,
    parse_day,
    timestamp,
)
from trading_system.settings import api_key
from trading_system.storage.store import atomic_write


class MorningClient(HistoryClient):
    def __init__(self, project):
        secret = api_key()
        if not secret:
            raise ValueError("J-Quants key unavailable")
        self.project = project
        self.deadline = monotonic() + 60
        super().__init__(secret.get_secret_value(), project / "data/jquants/history")
        self.api.timeout = self.files.timeout = 8

    def check_stop(self):
        super().check_stop()
        if monotonic() >= self.deadline or plan_f_report.stopped(self.project):
            raise TimeoutError("stop or time budget")

    def wait(self, seconds):
        if monotonic() + seconds >= self.deadline:
            raise TimeoutError("retry exceeds budget")
        super().wait(seconds)


def _store(path, content):
    # Keep temporary names short even when the final file carries a SHA-256 digest.
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as folder:
        temp = Path(folder) / "part"
        with temp.open("xb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)


def save_object(root, client, kind, day, entry, clock):
    name, key = names(kind, day)
    modified = timestamp(entry["LastModified"])
    if entry["Key"] != key or modified > clock():
        raise ValueError("bulk metadata")
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root) as folder:
        path = Path(folder) / "daily.csv.gz"
        client.download(key, path)
        raw = path.read_bytes()
    if len(raw) != entry["Size"]:
        raise ValueError("incorrect size")
    data = parse_day(raw, kind, day)
    digest = hashlib.sha256(raw).hexdigest()
    rel = f"raw/{name}/{digest}.csv.gz"
    target = root / rel
    if target.exists():
        if target.read_bytes() != raw:
            raise ValueError("changed local raw")
    else:
        _store(target, raw)
    observed = clock()
    doc = dict(
        url=BULK_URL,
        endpoint=endpoint(kind),
        object_key=key,
        last_modified=modified.isoformat(),
        downloaded_at=observed.isoformat(),
        available_at=(observed + timedelta(seconds=1)).isoformat(),
        file=rel,
        sha256=digest,
        bytes=len(raw),
        rows=len(data),
    )
    body = json.dumps(doc, sort_keys=True).encode()
    _store(root / "receipts" / name / (hashlib.sha256(body).hexdigest() + ".json"), body)


def collect(project, clock, client_factory=MorningClient):
    now = clock()
    days, _ = calendar_days(project / "data/jquants", now.date(), now)
    today = now.date().isoformat()
    sessions = sorted(d for d, v in days.items() if d <= today and v in ("1", "2"))
    if days[today] not in ("1", "2"):
        return {"state": "holiday"}
    if len(sessions) < 12:
        raise ValueError("short calendar")
    saved, failures = [], []
    client = None
    try:
        for kind, count in (("summary", 11), ("margin-alert", 6)):
            pending = []
            for day in reversed(sessions[-count - 1 : -1]):
                try:
                    if daily(project, kind, day, clock(), required=False) is None:
                        pending.append(day)
                except ValueError:
                    failures.append([kind, day, "invalid_local_receipt"])
            if not pending:
                continue
            try:
                if client is None:
                    client = client_factory(project)
                payload, _ = client.get("/bulk/list", {"endpoint": ENDPOINTS[kind]})
                entries, cursor = validate_rows(payload)
                if cursor:
                    raise ValueError("unexpected pagination")
            except Exception as exc:
                failures.append([kind, "list", type(exc).__name__])
                continue
            for day in pending:
                try:
                    key = names(kind, day)[1]
                    (entry,) = [item for item in entries if item["Key"] == key]
                    save_object(project / ARCHIVES[-1], client, kind, day, entry, clock)
                    saved.append([kind, day])
                except Exception as exc:
                    failures.append([kind, day, type(exc).__name__])
    finally:
        if client is not None:
            client.close()
    return {"state": "incomplete" if failures else "checked", "saved": saved, "failures": failures}


def scheduled(project, clock):
    # Isolate failures and do not include URLs, response bodies or secrets in logs.
    stamp = clock()
    if not time(8) <= stamp.time() < time(8, 6):
        return
    if not plan_f_report.present(project) or plan_f_report.stopped(project):
        return
    path = project / ARCHIVES[-1] / "checks" / stamp.strftime("%Y%m%d-%H%M%S%f.json")
    try:
        report = collect(project, clock)
    except Exception as exc:
        report = {"state": "error", "type": type(exc).__name__}
    report.update(started=stamp.isoformat(), finished=clock().isoformat())
    atomic_write(path, json.dumps(report).encode())
    return report
