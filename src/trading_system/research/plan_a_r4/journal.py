"""One append-only journal per prospective account. JSON views are disposable projections."""

import json
import sqlite3
from contextlib import closing, contextmanager

from trading_system.brokers.locking import single_writer

from . import account, risk
from .base import CONFIG_HASH, KEY, SPEC, START, VERSION, body, read, root, save, seal


def event(db, day, kind):
    row = db.execute("SELECT payload FROM events WHERE day=? AND kind=?", (day, kind)).fetchone()
    return json.loads(row[0]) if row else None


def state(db):
    mark = db.execute(
        "SELECT payload FROM events WHERE kind='close' ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    return json.loads(mark[0])["state"] if mark else risk.initial()


def append(db, day, kind, doc):
    head = db.execute("SELECT checksum FROM events ORDER BY seq DESC LIMIT 1").fetchone()
    key = seal([head[0] if head else CONFIG_HASH, day, kind, doc])
    with db:
        db.execute(
            "INSERT INTO events(day,kind,payload,checksum) VALUES(?,?,?,?)",
            (day, kind, body(doc), key),
        )


def export(book, day, kind, doc):
    path = book / "sessions" / day / (kind + ".json")
    if kind == "enrollment":
        path = book / "enrollment.json"
    save(path, doc)


def check(db, book, cfg):
    previous = CONFIG_HASH
    state0 = risk.initial()
    current_day = None
    expected = set()
    for day, kind, raw, checksum in db.execute(
        "SELECT day,kind,payload,checksum FROM events ORDER BY seq"
    ):
        doc = json.loads(raw)
        if checksum != seal([previous, day, kind, doc]):
            raise ValueError("plan_a_journal_checksum")
        previous = checksum
        if kind == "enrollment":
            if (
                expected
                or doc["spec"] != SPEC
                or doc["config_hash"] != CONFIG_HASH
                or doc["policy"] != cfg["policy_sha256"]
                or day != START
            ):
                raise ValueError("plan_a_terms_changed")
        elif not expected or doc["target"] != day or day < START:
            raise ValueError("plan_a_missing_enrollment")
        elif kind == "decision":
            if current_day is not None or doc["version"] != VERSION:
                raise ValueError("plan_a_decision_sequence")
            current_day = day
            account.guard(state0, doc, None)
        elif kind == "gate":
            if day != current_day:
                raise ValueError("plan_a_gate_sequence")
            account.guard(state0, event(db, day, "decision"), doc)
        elif kind == "close":
            dec = event(db, day, "decision")
            gate = event(db, day, "gate")
            if (
                day != current_day
                or doc["previous"] != seal(state0)
                or doc["decision"] != seal(dec)
                or doc["gate"] != seal(gate)
                or doc["state"]["last_mark"] != day
            ):
                raise ValueError("plan_a_close_sequence")
            proof = account.reconcile(
                state0, doc["state"], dec, doc["orders"], doc["evidence"], doc["splits"], cfg
            )
            if proof != doc["audit"]:
                raise ValueError("plan_a_audit_changed")
            state0 = doc["state"]
            current_day = None
        else:
            raise ValueError("plan_a_unknown_journal_event")
        expected.add((day, kind))
        path = (
            book / "enrollment.json"
            if kind == "enrollment"
            else book / "sessions" / day / (kind + ".json")
        )
        try:
            agrees = path.is_file() and body(read(path)) == raw
        except (UnicodeError, ValueError):
            agrees = False
        if not agrees:
            export(book, day, kind, doc)
    if not expected:
        raise ValueError("plan_a_empty_journal")
    if (book / "head.json").exists():
        head = read(book / "head.json")
        if (
            head["seq"] > len(expected)
            or not db.execute(
                "SELECT 1 FROM events WHERE seq=? AND checksum=?", (head["seq"], head["checksum"])
            ).fetchone()
        ):
            raise ValueError("plan_a_journal_rollback")
    for path in (book / "sessions").glob("????-??-??/*.json"):
        if (
            path.stem in ("decision", "gate", "close")
            and (path.parent.name, path.stem) not in expected
        ):
            raise ValueError("plan_a_orphaned_event")
    return state0


def confirm_head(book, head, state0):
    """A stale export must not be reported as the most recent valuation."""
    path = book / "journal.sqlite"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.4)) as db:
        db.execute("BEGIN")
        row = db.execute("SELECT seq,checksum FROM events ORDER BY seq DESC LIMIT 1").fetchone()
        if row != (head["seq"], head["checksum"]) or state(db) != state0:
            raise ValueError("plan_a_journal_out_of_date")


def publish(book, db, state0):
    seq, checksum = db.execute(
        "SELECT seq,checksum FROM events ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    save(book / "state.json", state0)
    save(book / "head.json", dict(seq=seq, checksum=checksum, state=seal(state0)))


def record(book, db, day, kind, doc):
    append(db, day, kind, doc)
    export(book, day, kind, doc)
    publish(book, db, state(db))


@contextmanager
def writer(project, cfg, registered_at=None):
    book = root(project)
    path = book / "journal.sqlite"
    with single_writer(book):
        create = not path.exists()
        if create and (
            registered_at is None
            or any(
                (book / k).exists()
                for k in ("head.json", "state.json", "sessions", "enrollment.json", "HALT.json")
            )
        ):
            raise ValueError("plan_a_journal_missing")
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA synchronous=FULL")
            if create:
                with db:
                    db.execute("""CREATE TABLE events(
                        seq INTEGER PRIMARY KEY, day TEXT NOT NULL,
                        kind TEXT NOT NULL CHECK (kind IN ('enrollment','decision','gate','close')),
                        payload BLOB NOT NULL, checksum TEXT NOT NULL, UNIQUE(day,kind))""")
                terms = dict(
                    spec=SPEC,
                    config_hash=CONFIG_HASH,
                    policy=cfg["policy_sha256"],
                    registered_at=registered_at.isoformat(),
                    account=KEY,
                )
                record(book, db, START, "enrollment", terms)
            state0 = check(db, book, cfg)
            publish(book, db, state0)
            yield db
