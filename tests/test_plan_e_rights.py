"""PIT and evidence tests for the optional local TDnet title review."""

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

import pytest

from trading_system.research.plan_e_v2.rights import disclosure_hints

CUTOFF = datetime.fromisoformat("2026-12-01T08:15:00+09:00")


def listing(project, *, delay=0, code="7203", corrupt=False):
    folder = project / "data/irbank_jsf/disclosures"
    folder.mkdir(parents=True)
    rows = [
        dict(
            source="tdnet",
            doc_id=str(i),
            title=title,
            disclosed_at=(CUTOFF - timedelta(days=days)).isoformat(),
        )
        for i, (days, title) in enumerate(
            [
                (1, "株式の無償割当てについて"),
                (2, "（訂正）新株予約権（非上場）の無償割当について"),
                (3, "配当のお知らせ"),
                (120, "株主割当による新株式発行に関するお知らせ"),
                (200, "株式無償割当"),
                (-1, "株式無償割当"),
            ]
        )
    ]
    body = json.dumps(dict(security_code=code, disclosures=rows)).encode()
    receipt = dict(
        http_status=200,
        request=dict(endpoint="securities/7203/disclosures"),
        sha256="incorrect" if corrupt else hashlib.sha256(body).hexdigest(),
        retrieved_at=CUTOFF.isoformat(),
        available_as_of=(CUTOFF + timedelta(seconds=delay)).isoformat(),
    )
    with closing(sqlite3.connect(folder / "archive.sqlite")) as db:
        db.execute("CREATE TABLE pages(code, request_id, body, receipt, error)")
        db.execute("INSERT INTO pages VALUES ('7203',1,?,?,NULL)", (body, json.dumps(receipt)))
        db.commit()


def test_title_hints_do_not_select_one_kind_or_assume_an_ex_date(tmp_path):
    listing(tmp_path)
    review = disclosure_hints(tmp_path, "72030", CUTOFF)
    assert review["status"] == "title_only"
    assert [r["kinds"] for r in review["hints"]] == [
        ["free_share_allotment"],
        ["subscription_rights_allotment"],
        ["shareholder_subscription"],
    ]
    assert all(r["sha256"] and "ratio" not in r for r in review["hints"])


@pytest.mark.parametrize(
    "args", [dict(delay=1), dict(delay=-1), dict(code="1111"), dict(corrupt=True)]
)
def test_late_invalid_or_unavailable_listing_gives_no_hint(tmp_path, args):
    assert not disclosure_hints(tmp_path, "72030", CUTOFF)["hints"]
    listing(tmp_path, **args)
    assert not disclosure_hints(tmp_path, "72030", CUTOFF)["hints"]
