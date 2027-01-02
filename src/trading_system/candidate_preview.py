"""Compare immutable evening observations with the actual paper decisions. Local files only."""

import json
from datetime import datetime, time
from importlib import import_module
from pathlib import Path
from zoneinfo import ZoneInfo

from trading_system.brokers.locking import single_writer
from trading_system.plan_e_accounts import present_specs
from trading_system.research import plan_f_report
from trading_system.storage.store import atomic_write

PROJECT = Path(__file__).resolve().parents[2]
JST = ZoneInfo("Asia/Tokyo")
LABELS = {
    "A_R4_M2": "A 増配品質",
    "E_v2": "E 現物",
    "E_v3": "E 信用",
    "E_v3_cap980": "E 信用 cap980",
    "E_cash_first": "E 現物優先",
    "F": "F 旧ME",
}
REASONS = {
    "jsf_restriction": "日証金規制",
    "missing_jsf_pair": "日証金2日分不足",
    "jsf_net_loan_increased": "日証金の融資残と貸株残の差が増加",
    "corporate_restriction": "権利落ち・規制",
    "already_held": "保有中",
    "below_position_lot": "投資上限で単元未満",
    "below_risk_lot": "リスク上限で単元未満",
    "input_unconfirmed": "入力未確認",
    "standard_margin_ineligible_or_unconfirmed": "制度信用対象外・未確認",
    "headwind": "逆風で新規停止",
    "unknown_regime": "地合い不明",
    "prior_maintenance_below_100": "維持率条件",
    "credit_calendar_missing": "信用取引カレンダー不足",
    "DAILY_LIMIT": "1日1銘柄枠",
    "POSITION_CAP": "保有上限",
    "RISK_CAP": "リスク上限",
    "SECTOR_CAP": "業種上限",
    "LOT_OR_CAP_SHORTAGE": "余力・単元条件",
    "DELAYED_OR_UNKNOWN_EARNINGS": "決算の時刻・取得遅延",
    "FEED_OR_LOCK_NOT_READY": "資料・判定時刻条件",
    "MISSING_PRICE": "価格不明",
    "PRICE_FLOOR": "最低株価未満",
    "TURNOVER_FLOOR": "売買代金不足",
}


def root(project):
    return project / "data/plan-forward/next-session"


def now():
    return datetime.now(JST)


def read(path):
    if not path.is_file():
        return {}
    return json.loads(path.read_bytes())


def save(path, obj):
    atomic_write(
        path,
        json.dumps(obj, ensure_ascii=False, allow_nan=False, indent=2).encode(),
        sharing_retries=20,
    )


def active_plans(project):
    plans = {("E_v2" if k == "E" else k): pkg for k, pkg, _, _ in present_specs(project)}
    if plan_f_report.present(project):
        plans["F"] = None
    return plans


def window(project, at):
    from trading_system.research.plan_e_v2.forward import calendar

    day = at.date().isoformat()
    days = calendar(project, day, at)
    if day not in days:
        return None
    if at.time() >= time(18, 45):
        target = min(d for d in days if d > day)
        return day, target, ("night" if at.time() >= time(22) else "early")
    if time(8, 15) <= at.time() < time(16, 30):
        return max(d for d in days if d < day), day, "morning"
    return None


def row_key(row):
    return row["kind"], row["code"]


def reason(code):
    return REASONS.get(code, "選定条件を確認" if code else "")


def f_audit(book, doc):
    result = {}
    path = book / "audit/p3_preopen_OLD_ME_ONLY_FROZEN.jsonl"
    if path.exists() and doc.get("audit_sha256"):
        with path.open(encoding="utf-8-sig") as stream:
            for raw in stream:
                if doc["audit_sha256"] not in raw:
                    continue
                item = json.loads(raw)
                if item.get("sha256") == doc["audit_sha256"] and not item.get("synthetic"):
                    for r in item["candidates_audit"]:
                        if r.get("skip_reason"):
                            result[(r["tag"].removeprefix("ME_"), r["code"])] = reason(
                                r["skip_reason"]
                            )
    return result


def e_reason(doc, kind, code):
    gate = doc.get("gate", {})
    if doc.get("halt_at_decision"):
        return "口座の新規停止"
    if any(
        code in doc.get(k, []) for k in ("blocked_codes", "ex_codes", "corporate_excluded_codes")
    ):
        return "権利落ち・規制"
    if kind == "D":
        for field in ("d_candidate_audit", "margin_exclusions"):
            for entry in doc.get(field, []):
                if entry["code"] == code and entry["reasons"]:
                    return "・".join(reason(x) for x in entry["reasons"])
        if gate.get("d_margin_guard"):
            return reason(gate["d_margin_guard"])
        if any(x["code"] == code and x["method"] == "skip" for x in doc.get("funding_log", [])):
            return "現物・信用の余力条件"
        if not any(x["code"] == code for x in doc.get("d_candidate_audit", [])):
            return "朝の一次候補に記録なし"
    return "個別理由の記録なし"


def official(book, account, doc, signal, target, at, expected):
    if not doc:
        return (
            "判定待ち"
            if at.time() < (time(8, 30) if account == "F" else time(9))
            else "判定記録なし",
            [],
            {},
        )
    is_f = account == "F"
    if doc.get("signal") != signal or doc.get("target") != target:
        return "対象日不一致", [], {}
    if is_f and doc.get("status") != "ready":
        return "締切超過" if doc.get("status") == "missed_preopen" else "判定保留", [], {}
    stamp = datetime.fromisoformat(doc["recorded_at"])
    if stamp.utcoffset() is None:
        return "記録時刻不明", [], {}
    stamp = stamp.astimezone(JST)
    if (
        stamp > at
        or stamp.date().isoformat() != target
        or stamp.time() < time(8, 15)
        or stamp.time() >= time(9)
        or (is_f and stamp.time() > time(8, 30))
    ):
        return "期限内の判定未確認", [], {}
    if doc.get("version" if is_f else "config_hash") != expected:
        return "設定版不一致", [], {}
    rows = []
    reasons = {}
    if is_f:
        if not isinstance(doc.get("orders"), list):
            return "判定保留", [], {}
        for o in doc["orders"]:
            rows.append(
                dict(
                    kind=o["tag"].removeprefix("ME_"),
                    code=o["code"],
                    price=o["limit_open_price"],
                    qty=o["shares"],
                )
            )
        try:
            reasons = f_audit(book, doc)
        except (KeyError, ValueError, OSError, TypeError):
            pass
    else:
        if (
            doc.get("prospective") is not True
            or doc.get("gate", {}).get("jsf_ready_at_0815") is not True
            or doc.get("errors")
            or doc.get("gate", {}).get("batch_error_count")
            or doc.get("d_ready") is not True
            or doc.get("v_ready") is not True
        ):
            return "入力・判定保留", [], {}
        for kind, key in [("D", "d_orders"), ("V", "v_orders")]:
            for o in doc[key]:
                rows.append(
                    dict(
                        kind=kind,
                        code=o["code"],
                        price=o["limit_price"],
                        qty=o["sor_preopen_max_qty"],
                    )
                )
    return "判定済", rows, reasons


def compare(account, first, night, decision, names):
    status, actual, reasons = decision
    confirmed = status == "判定済"

    def index(doc):
        return {row_key(r): r for r in doc.get("rows", [])}

    a, b, c = index(first), index(night), {row_key(r): r for r in actual}
    base = b if night.get("complete") else a
    has_base = first.get("complete") or night.get("complete")
    result = []
    for kind, code in sorted(set(a) | set(b) | set(c)):
        key = kind, code
        previous = b.get(key) or a.get(key)
        note = previous.get("note", "") if previous else ""
        if account == "F":
            note = reason(note)
        if key in a and key not in b and night.get("complete"):
            note = "夜間更新で対象外"
        elif key in b and key not in a and first.get("complete"):
            note = ("夜間に追加　" + note).strip()
        if confirmed:
            if key in c:
                x = c[key]
                note = "朝に追加" if key not in base and has_base else "朝の判定にあり"
                if x["qty"] == 0:
                    note = "朝の株数上限0・余力等を確認"
                elif key in base and (base[key].get("price"), base[key].get("qty")) != (
                    x["price"],
                    x["qty"],
                ):
                    note = "朝に価格・株数を更新"
            elif key in base or (key in b and not night.get("complete")):
                note = "見送り　" + reasons.get(key, "個別理由の記録なし")
        elif status not in ("判定待ち", "翌朝待ち"):
            note = status
        result.append(
            dict(
                account=account,
                kind=kind,
                code=code,
                name=names.get(code) or "名称未確認",
                early=a.get(key),
                night=b.get(key),
                morning=c.get(key),
                note=note,
            )
        )
    return result


def blocked(project, account):
    base = project / "data/plan-forward"
    paths = [base, project / "data/swing-forward", base / "accounts" / account]
    if account != "F":
        paths.extend([base / "mufg-sor", base / "accounts/E/mufg"])
    return any((p / "STOP").exists() for p in paths)


def match(project, account, package, signal, target, at, first, night):
    book = project / "data/plan-forward/accounts" / account
    if blocked(project, account):
        return "停止中", [], {}
    if at.date().isoformat() != target:
        return "翌朝待ち", [], {}
    try:
        doc = read(book / "sessions" / target / "decision.json")
        expected = (
            plan_f_report.VERSION
            if account == "F"
            else import_module("trading_system.research." + package + ".store").CONFIG_HASH
        )
        status, rows, reasons = official(book, account, doc, signal, target, at, expected)
        if status == "判定済" and account != "F":
            for r in first.get("rows", []) + night.get("rows", []):
                key = row_key(r)
                reasons[key] = e_reason(doc, *key)
        return status, rows, reasons
    except (ValueError, KeyError, TypeError, AttributeError, OSError, ImportError):
        return "判定記録を確認", [], {}


def count(info):
    if not info:
        return "記録なし"
    n = len(info.get("rows", []))
    if info.get("complete") is not True:
        return f"{n}件＋未確認" if n else "確認待ち"
    return f"暫定{n}件"


def report(project, signal, target, at, early, night, names):
    result = dict(
        signal=signal,
        target=target,
        checked_at=at.isoformat(),
        accounts={},
        rows=[],
        early_at=early.get("checked_at"),
        night_at=night.get("checked_at"),
    )
    for account, pkg in active_plans(project).items():
        first = early.get("plans", {}).get(account, {})
        last = night.get("plans", {}).get(account, {})
        decision = match(project, account, pkg, signal, target, at, first, last)
        status, orders, _ = decision
        notes = list((last or first).get("notes", []))
        if status == "判定済":
            status = f"判定済 {len(orders)}件"
            notes = ["寄付での約定は別途確認"]
        elif status == "停止中":
            notes = ["停止中。候補は参考表示"]
        if last and not first:
            notes.append("速報未記録")
        for stage, info in [("速報", first), ("夜間", last)]:
            if info.get("retained_at"):
                notes.insert(
                    0, stage + "再集計未完了・" + info["retained_at"][11:16] + "の記録を表示"
                )
        result["accounts"][account] = dict(
            early=count(first), night=count(last), formal=status, notes=" ／ ".join(notes)
        )
        result["rows"].extend(compare(account, first, last, decision, names))
    add_plan_a(project, result, names, at)
    return result


def add_plan_a(project, result, names, at):
    """Overlay the separate A preview without altering sealed E and F receipts."""
    from trading_system.research import plan_a_r4

    key = plan_a_r4.KEY
    if not result or not plan_a_r4.present(project) or result["target"] < plan_a_r4.START:
        return
    try:
        from trading_system.research.plan_a_r4.bridge import summary

        info, rows = summary(project, result["signal"], result["target"], at, names, compare, count)
    except Exception:
        info, rows = (
            dict(early="未確認", night="未確認", formal="確認待ち", notes="Aの記録を確認"),
            [],
        )
    result["accounts"] = {key: info, **{k: v for k, v in result["accounts"].items() if k != key}}
    result["rows"] = rows + [r for r in result["rows"] if r["account"] != key]


def snapshot(folder, stage, signal, target, at):
    doc = read(folder / (stage + ".json"))
    if not doc or (doc.get("signal"), doc.get("target"), doc.get("stage")) != (
        signal,
        target,
        stage,
    ):
        return {}
    stamp = datetime.fromisoformat(doc["checked_at"]).astimezone(JST)
    if (
        stamp > at
        or str(stamp.date()) != signal
        or stamp.time() < time(18, 45)
        or (stamp.time() >= time(22)) != (stage == "night")
    ):
        return {}
    return doc


def run(project=PROJECT, *, clock=now, builder=None):
    folder = root(project)
    with single_writer(folder):
        at = clock().astimezone(JST)
        which = window(project, at)
        if not which:
            return {"state": "outside_window"}
        signal, target, stage = which
        day = folder / target
        early = snapshot(day, "early", signal, target, at)
        night = snapshot(day, "night", signal, target, at)
        names = read(day / "names.json")
        if stage == "morning" and not names:
            try:
                from trading_system.research.daytrade_universe import dated_inputs

                _, master, _ = dated_inputs(project / "data/jquants", [signal], at)
                names = {code: m.get("CoName") or "" for code, m in master.items()}
                save(day / "names.json", names)
            except Exception:
                names = {}
        if stage != "morning":
            existing = early if stage == "early" else night
            if (
                existing
                and (at - datetime.fromisoformat(existing["checked_at"])).total_seconds() < 180
            ):
                return {"state": "already_checked"}
            if (
                stage == "early"
                and existing
                and existing.get("plans")
                and all(p.get("complete") for p in existing["plans"].values())
            ):
                return {"state": "already_checked"}
            if builder is None:
                from trading_system.candidate_inputs import build as builder
            try:
                plans, names = builder(project, signal, target, at)
            except Exception as exc:
                plans = {
                    k: dict(
                        complete=False,
                        rows=[],
                        notes=["日足・選定資料を確認（" + type(exc).__name__ + "）"],
                    )
                    for k in active_plans(project)
                }
            finished = clock().astimezone(JST)
            if finished.date() != at.date():
                return {"state": "past_close_day"}
            snap = dict(
                signal=signal,
                target=target,
                stage=stage,
                checked_at=at.isoformat(),
                finished_at=finished.isoformat(),
                plans=plans,
            )
            save(day / "history" / (stage + "-" + at.strftime("%H%M%S-%f") + ".json"), snap)
            for account, prior in existing.get("plans", {}).items():
                latest = plans.get(account, {})
                if prior.get("complete") and not latest.get("complete") and not latest.get("rows"):
                    plans[account] = dict(
                        prior, retained_at=prior.get("retained_at", existing["checked_at"])
                    )
            if names:
                save(day / "names.json", names)
            save(day / (stage + ".json"), snap)
            if stage == "early":
                early = snap
            else:
                night = snap
        output = report(project, signal, target, at, early, night, names)
        if stage == "morning":
            save(day / "history" / ("morning-" + at.strftime("%H%M%S-%f") + ".json"), output)
        save(day / "comparison.json", output)
        save(folder / "latest.json", output)
        return dict(
            state="saved",
            stage=stage,
            target=target,
            accounts=output["accounts"],
            rows=len(output["rows"]),
        )


def main():
    try:
        from trading_system.research import plan_a_r4

        plan_a_r4.trigger(PROJECT)
        result = run()
    except Exception as exc:
        result = dict(state="unavailable", error=type(exc).__name__)
    if result.get("state") not in ("outside_window", "already_checked"):
        save(root(PROJECT) / "status.json", dict(checked_at=now().isoformat(), **result))
    print(json.dumps(result, ensure_ascii=False))
    return 2 if result["state"] in ("unavailable", "past_close_day") else 0


if __name__ == "__main__":
    raise SystemExit(main())
