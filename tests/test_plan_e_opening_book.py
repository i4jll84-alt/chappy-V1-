"""Paper SOR must use the first book for the opening event, never a later quote."""

from datetime import datetime, timedelta

import pytest

from trading_system.research.plan_e_v2.books import BoardHold, event_book

OPEN = datetime.fromisoformat("2026-12-14T09:00:00+09:00")
POLICY = "mufg_ordinary_book"


def tick(seq, sign="0101", *, event=OPEN, offset=0, delay=None, qty=100):
    at = event + timedelta(seconds=seq if delay is None else delay)
    stamp = (event + timedelta(seconds=offset)).isoformat()
    book = dict(
        OpeningPrice=100,
        OpeningPriceTime=event.isoformat(),
        CurrentPrice=100,
        CurrentPriceTime=event.isoformat(),
        Buy1=dict(Sign=sign, Price=99, Qty=100, Time=stamp),
        Sell1=dict(Sign=sign, Price=101, Qty=qty, Time=stamp),
    )
    return at, book, dict(sample_id=seq, known_at=at.isoformat())


def test_first_same_event_quote_after_preopen_keeps_actual_receipt_and_first_depth():
    rows = [tick(1, "0107", offset=-1), tick(2, "0107", offset=-1), tick(3), tick(4, qty=900)]
    at, _, proof, levels = event_book(rows, OPEN, 100, POLICY, "OPEN")
    assert at == rows[2][0] and proof["sample_id"] == 3
    assert proof["preopen_snapshot"] == rows[0][2] and proof["preopen_count"] == 2
    assert levels == [(99, 100), (101, 100)]
    assert "preopen_snapshot" not in rows[2][2]


@pytest.mark.parametrize("sign", ["0102", "0103", "0108", "0000", None])
def test_never_skip_special_or_unknown_book(sign):
    for prefix in [[], [tick(1, "0107", offset=-1)]]:
        with pytest.raises(BoardHold):
            event_book([*prefix, tick(2, sign), tick(3)], OPEN, 100, POLICY, "OPEN")


@pytest.mark.parametrize(
    "problem",
    [
        "absent",
        "later",
        "empty",
        "stale",
        "wrong_open",
        "no_open",
        "other_trade",
        "mixed",
        "wrong_day",
        "not_preopen",
        "crossed",
        "other_side",
    ],
)
def test_no_search_past_conflicting_or_incomplete_evidence(problem):
    first = tick(1, "0107", offset=-1)
    next_row = tick(2)
    board = next_row[1]
    if problem == "later":
        next_row = tick(2, offset=1)
    if problem == "empty":
        board["Sell1"]["Qty"] = 0
    if problem == "stale":
        next_row = tick(2, delay=61)
    if problem == "wrong_open":
        board["OpeningPrice"] = 102
    if problem == "no_open":
        del board["OpeningPrice"]
    if problem == "other_trade":
        board["CurrentPriceTime"] = (OPEN + timedelta(seconds=1)).isoformat()
    if problem == "mixed":
        first[1]["Buy1"]["Sign"] = "0102"
    if problem == "wrong_day":
        first[1]["Sell1"]["Time"] = (OPEN - timedelta(days=1)).isoformat()
    if problem == "not_preopen":
        first[1]["Buy1"]["Time"] = OPEN.isoformat()
    if problem == "crossed":
        board["Buy1"]["Price"] = 102
    if problem == "other_side":
        board["Sell1"]["Time"] = (OPEN - timedelta(seconds=1)).isoformat()
    rows = [first] if problem == "absent" else [first, next_row, tick(3)]
    with pytest.raises(BoardHold):
        event_book(rows, OPEN, 100, POLICY, "OPEN")


@pytest.mark.parametrize("session", ["CLOSE", "INTRADAY_STOP"])
def test_other_sessions_do_not_reuse_opening_transition(session):
    event = OPEN.replace(hour=15, minute=30) if session == "CLOSE" else OPEN
    with pytest.raises(BoardHold):
        event_book(
            [tick(1, "0107", event=event, offset=-1), tick(2, event=event)],
            event,
            100,
            POLICY,
            session,
        )
