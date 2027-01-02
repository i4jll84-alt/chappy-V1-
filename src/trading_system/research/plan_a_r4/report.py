"""Read-only adapter for V1 period reports, with an invested-capital baseline."""

import sqlite3
from contextlib import closing

from . import account as ledger
from . import risk
from .base import CONFIG, KEY, SPEC, START, VERSION, root, seal, settings, stopped


def selection(reader, day):
    if day >= START and (reader.project / CONFIG).is_file():
        reader.track(reader.project / CONFIG)
        return dict(SPEC)


def document(reader, db, day, kind):
    path = root(reader.project) / "sessions" / day / (kind + ".json")
    row = db.execute("SELECT payload FROM events WHERE kind=? AND day=?", (kind, day)).fetchone()
    if row is None or not path.is_file():
        raise ValueError("plan_a_report_receipt_missing")
    doc = reader.read(path)
    from .base import body

    if body(doc) != row[0] or doc["target"] != day:
        raise ValueError("plan_a_report_journal_mismatch")
    return doc


def account(reader, plan, asof, required):
    if plan["id"] != KEY or plan["version"] != VERSION:
        raise ValueError("plan_a_report_version")
    cfg = settings(reader.project)
    book = root(reader.project)
    state = risk.initial()
    trades, fees, bought = [], [], {}
    with closing(sqlite3.connect((book / "journal.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        for day in [START, *required]:
            dec = document(reader, db, day, "decision")
            close = document(reader, db, day, "close")
            gate = document(reader, db, day, "gate") if close["gate"] != seal(None) else None
            ledger.guard(state, dec, gate)
            if (
                close["previous"] != seal(state)
                or close["decision"] != seal(dec)
                or close["gate"] != seal(gate)
                or close["state"]["last_mark"] != day
                or not close["valuation_complete"]
            ):
                raise ValueError("plan_a_report_unconfirmed_mark")
            proof = ledger.reconcile(
                state, close["state"], dec, close["orders"], close["evidence"], close["splits"], cfg
            )
            if proof != close["audit"]:
                raise ValueError("plan_a_report_reconciliation")
            for order in close["orders"]:
                if not order["filled_qty"]:
                    continue
                code = order["code"]
                costs = order["commission_yen"] + order["slip_yen"]
                fees.append(dict(date=day, fee=costs))
                if order["side"] == "BUY":
                    bought[code] = (order, costs)
                else:
                    opening, paid = bought.pop(code)
                    trades.append(
                        dict(
                            code=code[:4],
                            source_code=code,
                            entry_date=order["entry_date"],
                            exit_date=day,
                            shares=order["filled_qty"],
                            entry_price=opening["exec_price"],
                            exit_price=order["exec_price"],
                            fees=paid + costs,
                            net=order["net_pnl"],
                            strategy=KEY,
                            reason=order["reason"],
                        )
                    )
            state = close["state"]
    if state["last_mark"] != asof or set(bought) != set(state["positions"]):
        raise ValueError("plan_a_stale_report")
    pnl = sum(r["mark"] * r["shares"] - r["cost"] for r in state["positions"].values())
    return dict(state, unrealized=pnl), trades, fees, []


def planned(reader, state, day, master):
    book = root(reader.project)
    if stopped(reader.project) or (book / "HALT.json").exists() or state["halt_active"]:
        return [], "プランAの新規買いは停止中", {}
    path = book / "sessions" / day / "decision.json"
    if not path.is_file():
        return [], "翌朝08:15以降に判定。暫定候補は「明日の売買候補」に表示", {}
    doc = reader.read(path)
    if (
        doc["version"] != VERSION
        or doc["target"] != day
        or doc["signal"] != state["last_mark"]
        or doc["status"] != "ready"
        or not doc["prospective"]
    ):
        raise ValueError("plan_a_report_no_decision")
    orders = [
        dict(
            code=r["code"][:4],
            source_code=r["code"],
            name=r["name"],
            shares=r["order_qty"],
            prev_close=r["close"],
            limit_price=None,
            rank=rank,
            strategy=KEY,
            target=day,
            status="conditional",
            reason="板・制限値幅・寄付成立を別途確認",
        )
        for rank, r in enumerate(doc["orders"], 1)
    ]
    return orders, None if orders else "買い候補なし", dict(doc, decision_origin="plan_a_preopen")
