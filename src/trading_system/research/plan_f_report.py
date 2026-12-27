"""Read Plan F's isolated paper account. No order routing or market access."""

import hashlib
import json
from datetime import datetime

VERSION = "plan-f-me-bcd8adc46fab"
SPEC = dict(
    id="F",
    adapter="plan_f",
    stage="active",
    version=VERSION,
    start="2026-12-16",
    capital=5_000_000,
    name="プランF（旧ME単体）",
    execution_model="daily_bar_paper",
)


def root(project):
    return project / "data/plan-forward/accounts/F"


def present(project):
    return (root(project) / "status.json").is_file() or (root(project) / "sessions").exists()


def snapshot(project):
    try:
        row = json.loads((root(project) / "status.json").read_bytes())
        if (
            row["version"] != VERSION
            or row["capital"] != SPEC["capital"]
            or row["adapter"] != "plan_f"
            or not isinstance(row["positions"], dict)
        ):
            raise ValueError("plan F identity")
        if stopped(project):
            row.update(
                status="stopped", issue="STOP", orders=None, exits=None, decision_status="stopped"
            )
        orders = row.get("orders")
        if orders is not None:
            row.update(picks=orders, orders=len(orders) + len(row.get("exits") or []))
        if row.get("decision_status") == "ready" and orders is not None:
            row.update(candidate_count=len(orders), order_count=row["orders"])
        if row.get("missed"):
            row["issue"] = (row.get("issue") or "") + f" 寄付前記録の欠測 {row['missed']}日"
        return row
    except (OSError, ValueError, KeyError, TypeError):
        return dict(
            adapter="plan_f",
            display_name=SPEC["name"],
            status="needs_review",
            issue="プランFの記録を確認できません",
        )


def stopped(project):
    return any(
        p.exists()
        for p in (
            root(project) / "STOP",
            project / "data/plan-forward/STOP",
            project / "data/swing-forward/STOP",
        )
    )


def seal(doc):
    return hashlib.sha256(
        json.dumps(doc, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


def decision_for(reader, state, target):
    doc = reader.read(root(reader.project) / "sessions" / target / "decision.json")
    if (
        doc["target"] != target
        or doc["version"] != VERSION
        or doc["signal"] != state["last_mark"]
        or doc["previous"] != seal(state)
        or doc["status"] not in ("ready", "missed_preopen")
    ):
        raise ValueError("plan F decision chain")
    if doc["status"] == "ready":
        locked = datetime.fromisoformat(doc["recorded_at"])
        if not (
            datetime.fromisoformat(doc["signal"] + "T15:30:00+09:00")
            <= locked
            <= datetime.fromisoformat(target + "T08:30:00+09:00")
        ):
            raise ValueError("plan F decision timestamp")
    elif doc["orders"] or doc["exits"]:
        raise ValueError("plan F orders without a timely decision")
    return doc


def account(reader, plan, asof, required):
    closed, fees = [], []
    state = None
    for day in [plan["start"], *required]:
        doc = reader.read(root(reader.project) / "sessions" / day / "close.json")
        if doc.pop("digest") != seal(doc):
            raise ValueError("plan F close digest")
        if state is not None:
            decision = decision_for(reader, state, day)
            if doc["decision_sha256"] != seal(decision):
                raise ValueError("plan F changed decision")
            closed.extend(doc["trades"])
            fees.extend(doc["fees"])
        elif doc["state"]["cash"] != SPEC["capital"] or doc["state"]["positions"]:
            raise ValueError("plan F baseline")
        state = doc["state"]
        if state["last_mark"] != day or state["version"] != VERSION:
            raise ValueError("plan F date/version")
    if state["last_mark"] != asof:
        raise ValueError("plan F stale")
    return state, closed, fees, []


def planned(reader, state, target, master):
    if stopped(reader.project):
        return [], "プランFは停止中", {}
    decision = decision_for(reader, state, target)
    if decision["status"] != "ready":
        raise ValueError("寄付前の記録なし")
    rows = []
    for order in decision["orders"]:
        code = order["code"]
        rows.append(
            dict(
                code=code[:4],
                source_code=code,
                name=master.get(code, {}).get("CoName") or "名称未確認",
                shares=order["shares"],
                prev_close=order["signal_close"],
                limit_price=order["limit_open_price"],
                rank=order["rank"],
                strategy=order["tag"],
                target=target,
                status="conditional",
                reason="日足の寄付上限で判定する仮想買付",
            )
        )
    return (
        rows,
        None if rows else "条件に合う買付なし",
        dict(decision, decision_origin="plan_f_preopen"),
    )
