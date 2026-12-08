"""Review Plan E's four paper-forward CSVs against its fixed dry-run and June gates."""

import argparse
import csv
import json
import math
import sqlite3
import sys
from collections import Counter
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from trading_system.research import plan_e_store as store
from trading_system.research.daytrade_universe import calendar_days
from trading_system.research.plan_e_forward import JST
from trading_system.research.plan_e_review_cycles import check_cycles
from trading_system.research.plan_e_review_orders import review_orders

DRYRUN_DAYS = 10
CASH_TOLERANCE = Decimal("0.01")
JSF_LIMIT = Decimal("0.30")
JUNE_START = "2027-06-01"
JUNE_END = "2027-06-30"
LOGS = {
    "gate": ("fwd_daily_gate_log", store.GATE),
    "orders": ("fwd_order_execution_log", store.ORDER),
    "v3": ("fwd_v3_rebalance_log", store.V_AUDIT),
    "account": ("fwd_account_audit_log", store.ACCOUNT),
}


def iso_day(value):
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError(f"日付はYYYY-MM-DDで指定してください ({value})")
    return value


def load_logs(folder):
    paths = [folder / (name + ".csv") for name, _ in LOGS.values()]

    def versions():
        return [(s.st_ino, s.st_size, s.st_mtime_ns) for s in (p.stat() for p in paths)]

    initial_versions = versions()
    logs = {}
    for key, (filename, columns) in LOGS.items():
        with (folder / (filename + ".csv")).open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            fields = reader.fieldnames or []
            # The first frozen schema predates the two quarter-proof columns.
            required = set(columns) - {
                "v_quarter_sealed",
                "v_audit_row_count",
                "execution_skip_reason",
            }
            if len(set(fields)) != len(fields) or required.difference(fields):
                raise ValueError(
                    f"{filename} の列不足または重複: {sorted(required.difference(fields))}"
                )
            rows = list(reader)
            day_field = "exec_date" if key == "v3" else "trade_date"
            for i, row in enumerate(rows, start=2):
                if None in row or any(v is None for v in row.values()):
                    raise ValueError(f"{filename} {i}行目の列数がヘッダーと一致しません")
                iso_day(row[day_field])
                if key == "v3":
                    iso_day(row["judge_date"])
            logs[key] = rows
    if versions() != initial_versions:
        raise ValueError("4CSVの更新中に読取を検出しました。再集計してください")
    return logs


def market_sessions(project, seed, end, now):
    start = date.fromisoformat(seed) + timedelta(days=1)
    if end < start:
        return []
    calendar, _ = calendar_days(
        project / "data/jquants", start, now, future_days=(end - start).days
    )
    sessions = []
    for offset in range((end - start).days + 1):
        day = (start + timedelta(days=offset)).isoformat()
        if day not in calendar:
            raise ValueError(f"取引所カレンダー未収録 {day}")
        if calendar[day] in {"1", "2"}:
            sessions.append(day)
    return sessions


def number(value):
    try:
        n = Decimal(str(value))
        return n if n.is_finite() and math.isfinite(float(n)) else None
    except (InvalidOperation, ValueError, OverflowError):
        return None


def count(value):
    n = number(value)
    return int(n) if n is not None and n >= 0 and n == n.to_integral_value() else None


def rows_between(rows, start, end, field="trade_date"):
    return [r for r in rows if start <= r[field] <= end]


def day_coverage(rows, sessions, name):
    counts = Counter(row["trade_date"] for row in rows)
    dates = set(sessions)
    issues = []
    for day in sorted(dates | counts.keys()):
        expected = int(day in dates)
        if counts[day] != expected:
            issues.append(f"{day} {name} {counts[day]}行（必要{expected}行）")
    return issues


def integrity(gates, accounts, sessions):
    issues = day_coverage(gates, sessions, "朝ログ") + day_coverage(accounts, sessions, "口座監査")
    errors = [count(r["batch_error_count"]) for r in gates]
    diffs = [number(r["cash_recon_diff_yen"]) for r in accounts]
    hashes = {r["config_hash"] for r in gates if r["config_hash"]}
    for r, n in zip(gates, errors, strict=True):
        day = r["trade_date"]
        if n != 0:
            issues.append(f"{day} バッチエラー {n if n is not None else '不明'}")
        if r["config_hash"] != store.CONFIG_HASH:
            issues.append(f"{day} 凍結ハッシュ不一致")
        if r["observation_status"] != "PREOPEN":
            issues.append(f"{day} 朝の観測未確定")
    for r, n in zip(accounts, diffs, strict=True):
        day = r["trade_date"]
        if r["valuation_status"] != "CONFIRMED":
            issues.append(f"{day} 日次評価未確定")
        if n is None or n.copy_abs() > CASH_TOLERANCE:
            issues.append(f"{day} 現金差額 {n if n is not None else '不明'}円")
    return {
        "passed": bool(sessions) and not issues,
        "expected_days": len(sessions),
        "confirmed_days": len(
            {r["trade_date"] for r in accounts if r["valuation_status"] == "CONFIRMED"}
            & set(sessions)
        ),
        "batch_errors": sum(errors) if errors and None not in errors else None,
        "max_abs_cash_diff_yen": float(max(n.copy_abs() for n in diffs))
        if diffs and None not in diffs
        else None,
        "config_hash_count": len(hashes),
        "issues": issues,
    }


def check_dryrun(gates, accounts, sessions, end, seed):
    window = sessions[-DRYRUN_DAYS:]
    start = (
        window[0]
        if len(window) == DRYRUN_DAYS
        else (date.fromisoformat(seed) + timedelta(days=1)).isoformat()
    )
    gate = rows_between(gates, start, end)
    audit = rows_between(accounts, start, end)
    result = integrity(gate, audit, window)
    failed = [r["trade_date"] for r in gate if r["jsf_ready_at_0815"].lower() not in {"true", "1"}]
    issues = result["issues"] + [f"{d} 08:15日証金未確認" for d in failed]
    if len(window) < DRYRUN_DAYS:
        status = "FAIL" if issues else "WAITING"
        issues.append(f"必要{DRYRUN_DAYS}立会日のうち、経過は{len(window)}日")
    else:
        status = "FAIL" if issues else "PASS"
    return dict(
        **{k: v for k, v in result.items() if k not in {"issues", "passed"}},
        status=status,
        required_days=DRYRUN_DAYS,
        first_session=window[0] if window else None,
        last_session=window[-1] if window else None,
        jsf_unready_rows=len(failed),
        issues=issues,
    )


def jsf_metric(gates):
    raw = excluded = 0
    issues = []
    for r in gates:
        n, x = count(r["d_raw_signal_count"]), count(r["d_excluded_by_jsf_restrict"])
        if n is None or x is None or x > n or r["jsf_ready_at_0815"].lower() not in {"true", "1"}:
            issues.append(f"{r['trade_date']} 日証金母数・除外数または08:15受信が未確認")
        else:
            raw += n
            excluded += x
    if issues:
        return dict(raw=None, excluded=None, rate=None, passed=False, issues=issues)
    return dict(
        raw=raw,
        excluded=excluded,
        rate=excluded / raw if raw else None,
        passed=raw > 0 and excluded < raw * JSF_LIMIT,
        issues=[] if raw else ["元シグナル0件"],
    )


def assess(logs, sessions, as_of, seed, *, opening_cash):
    cutoff = min(as_of, JUNE_END)
    start = (date.fromisoformat(seed) + timedelta(days=1)).isoformat()
    window = [d for d in sessions if start <= d <= cutoff]
    g = rows_between(logs["gate"], start, cutoff)
    a = rows_between(logs["account"], start, cutoff)
    o = rows_between(logs["orders"], start, cutoff)
    v = rows_between(logs["v3"], start, cutoff, "exec_date")
    health = integrity(g, a, window)
    orders = review_orders(o, g, a, opening_cash=opening_cash)
    credit = jsf_metric(g)
    cycles = check_cycles(g, o, v, a, window, cutoff)
    confirmed = sorted(
        (r for r in a if r["valuation_status"] == "CONFIRMED"), key=lambda r: r["trade_date"]
    )
    states = {r["risk_state"] for r in confirmed}
    dds = [number(r["drawdown_pct"]) for r in confirmed]
    risk = confirmed[-1]["risk_state"] if confirmed else None
    if states - {"NORMAL", "YELLOW_INSPECT", "RED_HALT_NEW"} or None in dds:
        health["issues"].append("確定した口座監査のDDまたはリスク状態が不明")
    if any(
        (
            r["halt_active"].lower() not in {"true", "false", "1", "0"}
            or (r["halt_active"].lower() in {"true", "1"}) != (r["risk_state"] == "RED_HALT_NEW")
        )
        for r in confirmed
    ):
        health["issues"].append("口座監査のリスク状態と停止フラグが不整合")
    health["passed"] = health["passed"] and not health["issues"] and orders["valid"]
    passed = (
        health["passed"]
        and orders["fill_ok"]
        and orders["slip_ok"]
        and credit["passed"]
        and cycles["passed"]
    )
    in_review = cutoff >= JUNE_START and any(d >= JUNE_START for d in window)
    status = "NOT_DUE" if not in_review else "GO" if passed and risk != "RED_HALT_NEW" else "NO-GO"
    june = dict(
        status=status,
        period_start=start,
        as_of=cutoff,
        first_june_review=JUNE_START,
        integrity=health,
        orders=orders,
        jsf=credit,
        v3=cycles,
        quantitative_gates_passed=passed,
        worst_dd_pct=float(min(dds)) if dds and None not in dds else None,
        latest_risk_state=risk,
    )
    return dict(
        as_of=as_of,
        step2=check_dryrun(
            logs["gate"], logs["account"], [d for d in sessions if seed < d <= as_of], as_of, seed
        ),
        step4=june,
    )


def run(project, log_dir=None, as_of=None, now=None):
    now = (now or datetime.now(JST)).astimezone(JST)
    last = now.date() if now.time() >= time(16, 30) else now.date() - timedelta(days=1)
    end = date.fromisoformat(iso_day(as_of)) if as_of else last
    if end > last:
        raise ValueError("将来または引け評価時刻前の営業日は指定できません")
    cfg = store.config(project)
    seed = cfg["seed_date"]
    # Read the official local trading calendar even when both CSVs miss the same day.
    sessions = market_sessions(project, seed, end, now)
    logs = load_logs(log_dir or store.roots(project)[1])
    return assess(logs, sessions, end.isoformat(), seed, opening_cash=cfg["capital"])


def value(n, digits=2, factor=1):
    return "未算出" if n is None else f"{n * factor:,.{digits}f}"


def format_report(report):
    d = report["step2"]
    j = report["step4"]
    h, o, c, v = j["integrity"], j["orders"], j["jsf"], j["v3"]
    scope = (
        f"{j['period_start']} ～ {j['as_of']}"
        if j["period_start"] <= j["as_of"]
        else f"{j['period_start']}より観測開始"
    )

    if not d["expected_days"] and d["status"] == "WAITING" and j["status"] == "NOT_DUE":
        return "\n".join(
            [
                f"評価基準日 {report['as_of']}（日本時間・引け基準）",
                "Step 2 ドライラン　WAITING　確定0/10立会日",
                f"Step 4 6月審査　NOT_DUE　{scope}。完遂0/2回",
                "エラー数、現金差額、約定率、滑り、日証金除外率、最大DDは観測開始後に集計します。",
            ]
        )

    def mark(passed):
        return "合格" if passed else "未達"

    lines = [
        f"評価基準日 {report['as_of']}（日本時間・引け基準）",
        f"Step 2 ドライラン　{d['status']}　確定 {d['confirmed_days']}/{DRYRUN_DAYS}立会日",
        f"  バッチエラー {value(d['batch_errors'], 0)}件、"
        f"08:15日証金未確認 {d['jsf_unready_rows']}行",
        f"  最大現金差 {value(d['max_abs_cash_diff_yen'], 4)}円、"
        f"設定ハッシュ {d['config_hash_count']}種類",
        f"Step 4　2027年6月審査　{j['status']}　{scope}",
        f"  整合性 {mark(h['passed'])}　確定 {h['confirmed_days']}/{h['expected_days']}日、"
        f"エラー {value(h['batch_errors'], 0)}件、現金差 {value(h['max_abs_cash_diff_yen'], 4)}円",
        f"  D寄付全約定 {mark(o['fill_ok'])}　{o['d_filled']}/{o['d_count']}件　"
        f"{value(o['d_rate'], 2, 100)}%（80%以上）",
        f"  片道滑り {mark(o['slip_ok'])}　{o['fills']}件　平均 {value(o['avg_bp'])} bp"
        f"（30以下）、95%点 {value(o['p95_bp'])} bp",
        f"  戦略別平均　D {value(o['d_bp'])} / V {value(o['v_bp'])} bp",
        f"  日証金除外 {mark(c['passed'])}　{value(c['excluded'], 0)}/{value(c['raw'], 0)}件　"
        f"{value(c['rate'], 2, 100)}%（30%未満）",
        f"  V₃完遂 {v['completed']}/{v['required']}回",
        f"  期間最大DD {value(j['worst_dd_pct'])}%　"
        f"最終リスク状態 {j['latest_risk_state'] or '未観測'}",
    ]
    if j["latest_risk_state"] == "RED_HALT_NEW":
        lines.append("  新規買付の停止が継続中")
    for cycle in v["cycles"]:
        state = "完遂" if cycle["completed"] else "未完遂"
        lines.append(f"    {cycle['quarter']}月末　{state}")
        lines.extend(f"      {reason}" for reason in cycle["reasons"])
    for reason in dict.fromkeys(d["issues"] + h["issues"] + o["issues"] + c["issues"]):
        lines.append(f"  ・{reason}")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=Path(__file__).resolve().parents[3])
    parser.add_argument("--log-dir", type=Path, help="4つの正式なCSVの保存場所")
    parser.add_argument("--as-of", help="集計する最終日（YYYY-MM-DD、既定は直近の引け評価可能日）")
    parser.add_argument("--json", action="store_true", help="未算出をnullで表示")
    args = parser.parse_args()
    try:
        report = run(args.project, args.log_dir, args.as_of)
    except (OSError, ValueError, sqlite3.Error, csv.Error) as exc:
        error = {"status": "INPUT_ERROR", "reason": str(exc)}
        print(
            json.dumps(error, ensure_ascii=False) if args.json else f"入力エラー　{exc}",
            file=sys.stderr,
        )
        return 2
    print(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
        if args.json
        else format_report(report)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
