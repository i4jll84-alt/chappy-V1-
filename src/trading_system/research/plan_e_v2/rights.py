"""Non-binding evidence for JPX 備考「その他」. Never supplies execution actions."""

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import timedelta

from ..shared_c_inputs import _stamp

# A title may describe a different ex-date, amendment or cancellation. Keep
# all matching notices in the review window, including conflicting kinds.
TITLES = {
    "shareholder_subscription": re.compile(r"株主割当(?:て)?(?:による新株式発行|増資)"),
    "free_share_allotment": re.compile(r"株式(?:の)?無償割当"),
    "subscription_rights_allotment": re.compile(r"新株予約権(?:[（(]非上場[）)])?(?:の)?無償割当"),
}


def disclosure_hints(project, code, cutoff):
    """Read only locally received TDnet listings. An absent hint proves nothing."""
    path = project / "data/irbank_jsf/disclosures/archive.sqlite"
    symbol = code[:4]
    hints = []
    try:
        if not path.is_file():
            return dict(status="archive_unavailable", hints=[])
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)
        ) as db:
            rows = db.execute(
                "SELECT body, receipt FROM pages WHERE code=? "
                "AND error IS NULL ORDER BY request_id",
                (symbol,),
            )
            for body, raw in rows:
                receipt = json.loads(raw)
                available = _stamp(receipt["available_as_of"])
                if available > cutoff:
                    continue
                observed = _stamp(receipt["retrieved_at"])
                if (
                    observed > available
                    or receipt["http_status"] != 200
                    or receipt["request"]["endpoint"] != f"securities/{symbol}/disclosures"
                    or hashlib.sha256(body).hexdigest() != receipt["sha256"]
                ):
                    raise ValueError("invalid_receipt")
                page = json.loads(body)
                if page["security_code"] != symbol:
                    raise ValueError("wrong_symbol")
                for row in page["disclosures"]:
                    if row["source"] != "tdnet":
                        continue
                    title = re.sub(r"\s", "", row["title"])
                    kinds = [kind for kind, pattern in TITLES.items() if pattern.search(title)]
                    if not kinds:
                        continue
                    disclosed = _stamp(row["disclosed_at"])
                    if cutoff - timedelta(days=180) <= disclosed <= observed:
                        hints.append(
                            dict(
                                kinds=kinds,
                                doc_id=row["doc_id"],
                                title=row["title"],
                                disclosed_at=disclosed.isoformat(),
                                available_at=available.isoformat(),
                                sha256=receipt["sha256"],
                            )
                        )
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
        return dict(status="archive_unverified", hints=[])
    return dict(status="title_only" if hints else "no_match", hints=hints)
