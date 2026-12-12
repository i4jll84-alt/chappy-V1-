"""Point-in-time evidence from Rakuten's published Tokyo margin restrictions (read-only HTTP)."""

import hashlib
import json
import re
import sqlite3
import unicodedata
from datetime import date, datetime, time
from html.parser import HTMLParser

import httpx

from trading_system.research.daytrade_universe import calendar_days
from trading_system.storage.store import atomic_write

from ..plan_e_v2.forward import JST

URL = "https://www.rakuten-sec.co.jp/ITS/Companyfile/margin_restriction.html"


class RestrictionTable(HTMLParser):
    """Expand the row-spanned cells of the broker's six-column table."""

    def __init__(self):
        super().__init__()
        self.rows, self.pending, self.cells, self.groups = [], {}, [], set()
        self.text = None
        self.span = 1

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "tr":
            self.cells = []
        elif tag == "td" and attr.get("class") in ("ta1", "ta1g"):
            self.text = []
            self.span = int(attr.get("rowspan", 1))
            if attr.get("id"):
                self.groups.add(attr["id"])

    def handle_data(self, data):
        if self.text is not None:
            self.text.append(data)

    def handle_endtag(self, tag):
        if tag == "td" and self.text is not None:
            value = unicodedata.normalize("NFKC", "".join(self.text)).strip()
            self.cells.append((value, self.span))
            self.text = None
        elif tag == "tr" and self.cells:
            cells = iter(self.cells)
            row = []
            for col in range(6):
                item = self.pending.pop(col, None)
                if item is None:
                    item = next(cells, None)
                if item is None or item[1] < 1:
                    raise ValueError("broker_restriction_table_incomplete_row")
                value, count = item
                row.append(value)
                if count > 1:
                    self.pending[col] = value, count - 1
            if next(cells, None):
                raise ValueError("broker_restriction_table_unexpected_columns")
            self.rows.append(row)
            self.cells = []


def restriction_reason(label):
    if "増担保" in label or "保証金率" in label:
        return label
    if "一般信用" in label or "返済" in label or "現物" in label:
        return None
    if any(
        x in label
        for x in (
            "全取引停止",
            "新規買停止",
            "新規買建停止",
            "信用取引停止",
            "新規建停止",
            "新規停止",
            "買建停止",
        )
    ):
        return label
    if any(
        x in label
        for x in (
            "新規売停止",
            "貸株",
            "代用掛目",
            "品受",
            "品渡",
            "管理銘柄",
            "監理銘柄",
            "整理銘柄",
            "注意喚起",
        )
    ):
        return None
    return "要確認 " + label


def parse(raw, target):
    text = raw.decode("euc_jp")
    if "信用取引規制銘柄一覧" not in text or "</html>" not in text.lower():
        raise ValueError("broker_restriction_document_incomplete")
    asof = re.search(r"(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日\s*現在", text)
    if not asof:
        raise ValueError("broker_restriction_date_missing")
    publication = date(*map(int, asof.groups())).isoformat()
    table = RestrictionTable()
    table.feed(text)
    table.close()
    if not table.rows or table.pending or table.groups != {str(n * 1000) for n in range(1, 10)}:
        raise ValueError("broker_restriction_index_incomplete")
    blocked = {}
    for code, _, market, rule, start, end in table.rows:
        if not re.fullmatch(r"[0-9A-Z]{4,5}", code) or not rule:
            raise ValueError("broker_restriction_row_invalid")
        start = date.fromisoformat(start.replace("/", "-")).isoformat()
        end = end.strip().rstrip("※*").strip()
        if end != "-":
            end = date.fromisoformat(end.replace("/", "-")).isoformat()
        if market in ("東京", "") and start <= target and (end == "-" or target <= end):
            reason = restriction_reason(rule)
            if reason:
                blocked.setdefault(code + "0" if len(code) == 4 else code, []).append(reason)
    return publication, blocked, len(table.rows)


def folder(project, day):
    return project / "data/plan-forward/accounts/E_v3/restrictions" / day


def capture_if_due(project, day, clock):
    cutoff = datetime.combine(date.fromisoformat(day), time(8, 15), JST)
    from .. import plan_e_sor

    if plan_e_sor.active(day):
        return None
    enabled = any(
        (project / "config" / name).is_file()
        for name in ("plan-e-v3.json", "plan-e-v3-cap980.json")
    )
    if not enabled or clock() >= cutoff:
        return None
    directory = folder(project, day)
    receipt = directory / "receipt.json"
    try:
        flags, _ = calendar_days(
            project / "data/jquants", date.fromisoformat(day), clock(), future_days=0
        )
        prior = max(d for d, f in flags.items() if d < day and f in ("1", "2"))
        if receipt.is_file():
            try:
                published, _, previous = read(project, day, cutoff)
                received = datetime.fromisoformat(previous["received_at"])
                same_slot = received.replace(second=0, microsecond=0) == clock().replace(
                    second=0, microsecond=0
                )
                if prior <= published <= day and same_slot:
                    return "saved"
            except (ValueError, OSError, KeyError):
                pass
        raw = httpx.get(URL, timeout=5.0).raise_for_status().content
        arrived = clock()
        if arrived.date().isoformat() != day or arrived >= cutoff:
            return "late"
        published, _, count = parse(raw, day)
        if not prior <= published <= day:
            raise ValueError("broker_restriction_publication_stale:" + published)
        signature = hashlib.sha256(raw).hexdigest()
        directory.mkdir(parents=True, exist_ok=True)
        atomic_write(directory / (signature + ".html"), raw)
        meta = dict(
            url=URL,
            received_at=arrived.isoformat(),
            target=day,
            source_date=published,
            rows=count,
            sha256=signature,
        )
        encoded = json.dumps(meta).encode()
        version = arrived.strftime("%H%M%S%f") + ".json"
        atomic_write(directory / version, encoded)
        atomic_write(receipt, encoded)
        return "saved"
    except (httpx.HTTPError, ValueError, OSError, sqlite3.Error) as exc:
        directory.mkdir(parents=True, exist_ok=True)
        atomic_write(
            directory / "last_error.json",
            json.dumps({"reason": str(exc), "checked_at": clock().isoformat()}).encode(),
        )
        return "unavailable"


def read(project, target, cutoff):
    directory = folder(project, target)
    meta = json.loads((directory / "receipt.json").read_bytes())
    arrived = datetime.fromisoformat(meta["received_at"])
    sha = meta["sha256"]
    if (
        meta["url"] != URL
        or meta["target"] != target
        or arrived.tzinfo is None
        or arrived >= cutoff
        or arrived.astimezone(JST).date().isoformat() != target
        or not re.fullmatch("[a-f0-9]{64}", sha)
    ):
        raise ValueError("broker_restriction_receipt_invalid")
    raw = (directory / (sha + ".html")).read_bytes()
    if hashlib.sha256(raw).hexdigest() != sha:
        raise ValueError("broker_restriction_hash_mismatch")
    published, blocked, count = parse(raw, target)
    if published != meta["source_date"] or count != meta["rows"]:
        raise ValueError("broker_restriction_source_changed")
    return published, blocked, meta
