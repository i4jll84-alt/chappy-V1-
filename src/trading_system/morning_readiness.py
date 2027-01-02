"""Morning observations, independent of any decision/order writer."""

import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

JST = ZoneInfo("Asia/Tokyo")
E_ACCOUNTS = ("E_v2", "E_v3", "E_v3_cap980", "E_cash_first")
LABELS = {
    "panel": "楽天 RSS",
    "kabu": "研究用の板",
    "jsf": "日証金",
    "daily": "J-Quants 日足",
    "a": "プランA（R4_M2）",
    "e": "プランE",
    "f": "プランF",
    "board": "E対象の板",
    "overall": "総合判定",
}


def load(path):
    try:
        obj = json.loads(path.read_bytes())
        return obj if isinstance(obj, dict) else {}
    except (ValueError, OSError):
        return {}


def timely(row, at, deadline):
    try:
        ts = datetime.fromisoformat(row["recorded_at"])
        if ts.utcoffset() is None:
            return False
        ts = ts.astimezone(JST)
        return (
            ts.date() == at.date()
            and "08:15" <= ts.strftime("%H:%M")
            and ts <= at
            and ts.time() <= deadline
        )
    except (TypeError, ValueError, KeyError, OverflowError):
        return False


def boards(path, codes, at):
    """Newest reply per requested name, from the paper DB only."""
    if not codes or not path.is_file():
        return 0
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)
    ) as db:
        rows = db.execute(
            "SELECT symbol,known_at,quality FROM samples WHERE operation='board' "
            "ORDER BY id DESC LIMIT 512"
        ).fetchall()
    seen = set()
    count = 0
    for symbol, known, quality in rows:
        if symbol not in codes or symbol in seen:
            continue
        seen.add(symbol)
        if (
            quality == "observed_book"
            and 0 <= (at - datetime.fromisoformat(known)).total_seconds() <= 180
        ):
            count += 1
    return count


def readiness(project, at, components):
    """Only display counts. Never publish symbols or account balances."""
    at = at.astimezone(JST)
    day = at.date().isoformat()
    hm = at.strftime("%H:%M")
    data = project / "data"
    root = data / "plan-forward"
    accounts = root / "accounts"
    labels = {}
    due = []
    waiting = []

    def check(key, good, bad, ok, deadline):
        labels[key] = good if ok else bad
        if not ok:
            (due if hm >= deadline else waiting).append(key)

    sel = load(data / "rss-panel/daily" / day / "selection.json")
    signal = sel.get("source_date")
    try:
        if date.fromisoformat(signal).isoformat() != signal:
            signal = None
    except (TypeError, ValueError):
        signal = None
    try:
        valid = (
            sel["target_session"] == day
            and not sel.get("preview")
            and signal < day
            and datetime.fromisoformat(sel["published_at"]) <= at
        )
        if not valid:
            signal = None
    except (ValueError, KeyError, TypeError):
        signal = None
    snap = (
        load(data / "jquants/daily-snapshots" / str(signal) / "last_collection.json")
        if signal
        else {}
    )
    ok = (
        signal
        and snap.get("date") == signal
        and snap.get("state") == "complete"
        and snap.get("daily_rows", 0) > 0
        and snap.get("next_panel", {}).get("target_session") == day
    )
    check("daily", f"{signal} 保存済み", "日足・対象日を確認", ok, "07:35")
    p = components.get("panel", {})
    k = components.get("kabu_panel", {})
    for key, c in [("panel", p), ("kabu", k)]:
        if key == "kabu" and "kabu_panel" not in components:
            labels[key] = "研究取得なし"
            waiting.append(key)
            continue
        db = c.get("data", {})
        num = db.get("recent_symbols", 0)
        total = c.get("target_symbols") or "?"
        if c.get("manual_stop"):
            labels[key] = "停止中"
            waiting.append(key)
            continue
        if key == "panel":
            check(
                key,
                f"受信 {num}/{total}",
                "接続・Excelを確認",
                c.get("active") and not c.get("issues") and num and num == total,
                "07:35",
            )
        else:
            bad = {
                "prompt": "本人入力待ち",
                "waiting_for_station": "ログイン・API確認",
                "waiting_for_plan": "E判定待ち",
                "authenticating": "認証中",
            }.get(c.get("state"), "受信待ち")
            check(
                key,
                f"受信 {num}/{total}",
                bad if not num else f"確認中 {num}/{total}",
                c.get("active") and not c.get("issues") and num and num == total,
                "08:20",
            )

    def decision(name):
        return load(accounts / name / "sessions" / day / "decision.json")

    docs = [decision(name) for name in E_ACCOUNTS]

    def correct(o):
        return (
            signal
            and o.get("signal") == signal
            and o.get("target") == day
            and timely(o, at, time(8, 59, 59, 999999))
        )

    def ready(o):
        return (
            correct(o)
            and o.get("d_ready") is True
            and o.get("v_ready") is True
            and not o.get("errors")
            and not o.get("halt_at_decision")
            and not o.get("gate", {}).get("batch_error_count")
            and all(
                isinstance(o.get(v), list)
                for v in ("watch_codes", "d_orders", "v_orders", "v_sell")
            )
        )

    done = sum(1 for o in docs if ready(o))
    stopped = any((f / "STOP").exists() for f in (root, data / "swing-forward"))
    block_e = stopped or any(
        (f / "STOP").exists()
        for f in [root / "mufg-sor", accounts / "E/mufg", *(accounts / n for n in E_ACCOUNTS)]
    )
    e_ok = done == 4 and not block_e
    n = sum(len(o[x]) for o in docs if ready(o) for x in ("d_orders", "v_orders", "v_sell"))
    check(
        "e",
        f"4/4 判定済・売買候補 {n}件",
        "停止中" if block_e else f"{done}/4 判定待ち・保留",
        e_ok,
        "08:20",
    )
    jsf = all(correct(o) and o.get("gate", {}).get("jsf_ready_at_0815") is True for o in docs)
    observed = any(
        (root / "jsf" / day / slot / "attempt.json").is_file() for slot in ["0745", "0800", "0814"]
    )
    check("jsf", "8時15分 判定可", "取得処理済・判定待ち" if observed else "取得待ち", jsf, "08:20")
    f = decision("F")
    fstop = stopped or (accounts / "F/STOP").exists()
    fok = (
        not fstop
        and signal
        and f.get("signal") == signal
        and f.get("status") == "ready"
        and f.get("target") == day
        and timely(f, at, time(8, 30))
        and isinstance(f.get("orders"), list)
        and isinstance(f.get("exits"), list)
    )
    check(
        "f",
        f"判定済・売買候補 {len(f.get('orders') or []) + len(f.get('exits') or [])}件",
        "停止中" if fstop else ("判定保留" if f else "判定待ち"),
        fok,
        "08:30",
    )
    codes = {c[:4] for o in docs if ready(o) for c in o["watch_codes"]}
    count = boards(root / "mufg-sor/research.sqlite", codes, at)
    check(
        "board",
        f"直近受信 {count}/{len(codes)}" if codes else "対象なし",
        "判定待ち" if not e_ok else f"要確認 {count}/{len(codes)}",
        e_ok and count == len(codes) and (not n or codes),
        "08:35",
    )
    if day >= "2027-01-04" and (project / "config/plan-a-r4.json").is_file():
        try:
            from trading_system.research.plan_a_r4.bridge import morning

            ok, message = morning(project, day, at, signal, boards)
        except Exception:
            ok, message = False, "判定記録を確認"
        check("a", message, message, ok, "08:35")
    state = "attention" if due else "waiting" if waiting else "ready"
    labels["overall"] = {
        "attention": "要確認",
        "waiting": "準備中・停止あり" if any(v == "停止中" for v in labels.values()) else "準備中",
        "ready": "受信・判定確認済み",
    }[state]
    return dict(
        checked_at=at.isoformat(),
        labels=labels,
        state=state,
        due=[x for x in due if x not in {"panel", "kabu"}],
    )


def view(project, at):
    """Read-only, on a background thread. Never start collectors or call a broker."""
    from trading_system import intraday_health as health

    root = project / "data/intraday-health"
    at = at.astimezone(JST)
    if (root / "STOP").exists():
        return {"overall": "監視停止中"}
    if not health.calendar_state(project, at):
        return {"overall": "休場日"}
    if at.strftime("%H:%M") < "07:30":
        return {"overall": "7時30分から確認"}
    if at.hour >= 9:
        report = load(root / "preopen" / (str(at.date()) + ".json"))
        if not report:
            return {"overall": "寄付前の記録なし"}
        asof = health.stamp(report["checked_at"]).strftime("%H:%M")
        return dict(report["labels"], overall=asof + " 時点・" + report["labels"]["overall"])
    check = health.snapshot(project, at)
    record = check.get("readiness", {})
    labels = record.get("labels", {})
    if check["issues"]:
        labels["overall"] = "要確認"
    latest = load(root / "status.json")
    if latest.get("after", {}).get("readiness", {}).get("stalled"):
        if at - timedelta(minutes=6) < health.stamp(latest["finished_at"]) <= at:
            labels["overall"] = "更新停止を確認"
    return labels
