"""Read-only paper account dashboard and a background launcher for catch-up."""

import json
import subprocess
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from trading_system import desktop_style as ui
from trading_system.plan_e_accounts import (
    ADAPTERS,
    CAP_ADAPTER,
    LABELS,
    MARGIN_ADAPTERS,
    SPECS,
    performance_value,
    present_specs,
)
from trading_system.plan_forward import STATUS_LABELS, display_status, include_plan_e
from trading_system.plan_holdings import HoldingsReader, ordered_accounts, positive
from trading_system.plan_performance import PROFIT_COLOURS, performance, profit_display, profit_tag
from trading_system.plan_schedule import EVENING_CHECK
from trading_system.research.plan_a_r4 import desktop as plan_a_desktop

JST = ZoneInfo("Asia/Tokyo")
PREOPEN_CHECK = time(7, 40)
ACCOUNT_LABELS = {
    "C500": "プランC（日足）",
    "C500M": "C500M（保存台帳）",
    "B_SL20": "プランB（20%損切り）",
    "C500_SL10": "プランC（日足・10%損切り）",
    "C500M_SL10": "C500M_SL10（保存台帳）",
    "A9": "A9（9日固定）",
    "A10": "A10（10日固定）",
}
STEP_LABELS = {
    "daily": "日足・銘柄情報",
    "jsf": "日証金",
    "earnings": "決算予定",
    "margin": "信用残高",
    "flow": "投資部門別売買",
    "legacy_close": "既存口座の記帳",
    "short_public": "空売り公表情報",
    "review": "日次レビュー",
    "plans": "ペーパー口座更新",
    "a_preopen": "朝の寄付前判定（初回）",
    "native_evening": "旧A0-5の引け判定",
    "native_positions": "旧A0-5の建玉・受渡",
    "next_panel": "次の営業日の研究用データ",
    "intraday_panel": "次の営業日の研究用データ",
}
REASONS = {
    "required_file_missing": "必要な保存ファイルが見つかりません",
    "incomplete_daily_jobs": "日足保存の未完了項目があります",
    "incomplete_recovery_calendar": "取引所カレンダーが不足しています",
    "wrong_daily_receipt_date": "日足の記録日が対象日と一致しません",
    "earnings_receipt_unverified": "決算予定の取得記録を確認できません",
    "margin_not_yet_available": "当日分の信用残高が未配信です",
    "flow_refresh_unverified": "投資部門別の更新が未確認です",
    "financial_archive_coverage_unknown": "過去の決算データの収録範囲が未確認です",
    "panel_deadline_passed": "研究用データの作成期限を過ぎました",
    "public_digest_mismatch": "公表資料の照合に失敗しました",
    "legacy_close_missing": "引け記帳の記録がありません",
    "legacy_close_unconfirmed": "引け記帳が未確認です",
    "legacy_review_unconfirmed": "日次レビューが未確認です",
    "broker_state_already_open": "他の処理が使用中です",
}
STEP_STATES = {
    "running": "実行中",
    "ready": "確認済み",
    "recovered": "今回処理済み",
    "ok": "完了",
    "attention": "要確認",
    "error": "失敗",
    "stopped": "停止",
    "empty": "該当データなし",
    "skipped": "対象外",
    "missed": "期限経過",
    "pending": "待機中",
    "busy": "他で処理中",
}


def read_report(path):
    try:
        value = json.loads(path.read_bytes())
        if not isinstance(value, dict):
            raise ValueError("not an object")
        return value, None
    except FileNotFoundError:
        return {}, "記録待ち"
    except (OSError, ValueError):
        return {}, "読込エラー"


def clock_label(value):
    if not value:
        return "—"
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.utcoffset() is None:
            return "時刻不明"
        return stamp.astimezone(JST).strftime("%Y-%m-%d %H:%M JST")
    except (TypeError, ValueError):
        return "時刻不明"


def step_result(step):
    dates = step.get("dates")
    if not isinstance(dates, dict):
        dates = {}
    failed = [
        d
        for d, result in sorted(dates.items())
        if isinstance(result, dict) and result.get("status") in ("error", "missed", "stopped")
    ]
    reason = step.get("reason") or ""
    detail = REASONS.get(reason, reason)
    if failed:
        detail = f"{failed[0]}　{detail}" + (
            f"（ほか{len(failed) - 1}日）" if len(failed) > 1 else ""
        )
    return detail


def yen(value):
    if value is None:
        return "—"
    try:
        amount = Decimal(str(value))
        return f"{amount:,.0f}円" if amount.is_finite() else "—"
    except InvalidOperation:
        return "—"


def capital_management_text(plan):
    fields = (
        ("locked_withdrawal_cash", "出金予約拘束"),
        ("usable_cash", "使用可能現金"),
        ("cumulative_withdrawn", "累計出金"),
        ("total_wealth", "総資産（出金込み）"),
    )
    return "　".join(
        label + " " + yen(plan[key]) for key, label in fields if plan.get(key) is not None
    )


def share_price(value):
    number = positive(value)
    if number is None:
        return "未確認"
    return f"{number:,.3f}".rstrip("0").rstrip(".")


def account_line(plan):
    state = display_status(plan)
    decision = plan.get("decision_status") or plan.get("decision_state")
    label = STATUS_LABELS.get(state, state)
    if state == "waiting_close" and plan.get("close_wait"):
        label = "引け評価待ち"
    elif state == "waiting_close" and decision == "ready":
        label = "寄付候補確定" if plan.get("picks") else "判定済・候補0"
    elif state == "ready" and plan.get("candidates") == 0:
        label = "判定済・候補0"
    risk_visible = plan.get("adapter") in ADAPTERS and state not in {
        "operator_stop",
        "error",
        "calendar_unconfirmed",
        "needs_review",
    }
    if risk_visible and plan.get("halt_active"):
        label = "DD停止・既存建玉の出口継続"
    elif risk_visible and plan.get("risk_state") == "YELLOW_INSPECT":
        label = "DD警戒・要点検"
    if plan.get("adapter") == "plan_a_r4" and plan.get("desktop"):
        label = plan["desktop"]["label"]
    count = plan.get("positions")
    if isinstance(count, (dict, list)):
        count = len(count)
    nav = plan.get("nav")
    net, percent = performance(performance_value(plan), plan.get("capital"))
    mark = plan.get("last_mark") or ("開始残高" if nav is not None else "未評価")
    return (
        label,
        yen(nav),
        profit_display(net, percent),
        "—" if count is None else str(count),
        mark,
        plan.get("next_entry") or "—",
    )


def receipt_time(receipt, field):
    try:
        value = datetime.fromisoformat(receipt[field])
        if value.utcoffset() is not None:
            return value.astimezone(JST)
    except (KeyError, ValueError, TypeError):
        pass
    return None


def saved_evening_work(project, now, recovery):
    today = now.date().isoformat()
    target = recovery.get("target")
    if now.time() >= time(16, 30) and now.weekday() < 5:
        if not (target and target < today < (recovery.get("next_session") or "")):
            target = today
    try:
        target = date.fromisoformat(target).isoformat()
    except (ValueError, TypeError):
        return "夜間処理の対象取引日を確認中"
    data = project / "data"
    daily, daily_issue = read_report(
        data / "jquants/daily-snapshots" / target / "last_collection.json"
    )
    evening, evening_issue = read_report(
        data / "plan-forward/recovery/evening" / (target + ".json")
    )
    daily_stamp = receipt_time(daily, "completed_at")
    daily_text = daily_issue or "要確認"
    if daily.get("date") == target and daily.get("state") == "complete":
        daily_text = "保存済み" + (f" {daily_stamp:%H:%M}" if daily_stamp else "")
    status = evening.get("status")
    evening_text = evening_issue or STEP_STATES.get(status, status or "要確認")
    end = receipt_time(evening, "completed_at") or receipt_time(evening, "checked_at")
    if status == "running":
        evening_text = "開始記録あり"
    elif end:
        evening_text += f" {end:%H:%M}"
    return f"{target} の記録　　日足 {daily_text}　　引け処理 {evening_text}"


def plan_e_morning(root, day, key="E"):
    """Read this session's E receipt; never borrow an old multi-account report."""
    from importlib import import_module

    package = next(package for account, package, _, _ in SPECS if account == key)
    active = import_module("trading_system.research." + package + ".active")
    store = import_module("trading_system.research." + package + ".store")
    label_name = LABELS[key]

    path = store.roots(root.parent.parent)[0] / "sessions" / day / "decision.json"
    doc, issue = read_report(path)
    if issue:
        if issue == "記録待ち":
            # Only the seed day may advertise the explicitly recorded first
            # session. Do not infer a weekday/calendar date in the UI.
            try:
                cfg = store.config(root.parent.parent)
                current = active.status(root.parent.parent)
                first = current.get("next_entry")
                checked = receipt_time(current, "checked_at")
                if (
                    day == cfg["seed_date"]
                    and current.get("last_mark") == day
                    and current.get("status") == "waiting_first_gate"
                    and checked is not None
                    and checked.date().isoformat() == day
                    and checked <= datetime.now(JST)
                    and date.fromisoformat(first).isoformat() > day
                ):
                    note = "初期残高日。日証金・候補の初回観測待ち"
                    return dict(
                        source="plan_e_seed",
                        state="waiting_first_gate",
                        target=first,
                        seed_date=day,
                        label="初回判定待ち",
                        plans={
                            key: dict(
                                display_name=label_name,
                                label=note,
                                source_note=note,
                                state="waiting_first_gate",
                            )
                        },
                    ), None
            except (OSError, ValueError, KeyError, TypeError):
                pass
        return {}, "プランEの当日08:15判定は未観測" if issue == "記録待ち" else issue
    stamp = receipt_time(doc, "recorded_at")
    if (
        doc.get("target") != day
        or doc.get("config_hash") != store.CONFIG_HASH
        or stamp is None
        or stamp.date().isoformat() != day
        or stamp > datetime.now(JST)
        or not isinstance(doc.get("gate"), dict)
    ):
        return {}, "プランEの対象日・設定・判定時刻を確認してください"
    gate = doc["gate"]
    ready = gate.get("jsf_ready_at_0815")
    timely = doc.get("prospective") is True and stamp.time() < time(9)
    jsf = "確認済み" if ready is True else "不足・D新規見送り" if ready is False else "未観測"
    counts = {}
    for strategy in ("d", "v"):
        observed = timely and doc.get(strategy + "_ready") is True
        if strategy == "d":
            observed = observed and ready is True
        rows = doc.get(strategy + "_orders")
        counts[strategy] = len(rows) if observed and isinstance(rows, list) else None
    candidates = "　".join(
        f"{k.upper()}候補 {v if v is not None else '未観測'}" for k, v in counts.items()
    )
    if gate.get("v_rebalance_day") is False and counts["v"] == 0:
        candidates = candidates.replace("V候補 0", "Vは入替対象日外")
    note = f"08:15 日証金 {jsf}　{candidates}"
    if counts["d"] is not None and gate.get("d_raw_signal_count") is not None:
        note += f"　D一次候補 {gate['d_raw_signal_count']}"
    if gate.get("d_margin_guard") == "headwind" or (
        key == "E_cash_first" and gate.get("regime_headwind") is True
    ):
        note += "　TOPIXが200日線を下回りDの新規買い停止"
    if doc.get("corporate_schedule_state") == "no_timely_manifest":
        note += "　企業行動の補足資料は未確認"
    if doc.get("halt_at_decision"):
        note += "　DD停止・新規買付なし"
    errors = doc.get("errors", [])
    if errors:
        note += "　入力・判定の要確認あり"
    label = "寄付前に当日の判定を記録" if timely else "寄付前判定が未成立・新規買付なし"
    return dict(
        target=day,
        signal_date=doc.get("signal"),
        state="recorded",
        label=label,
        source=package,
        decision_at=doc["recorded_at"],
        started_at=doc.get("cutoff"),
        plans={
            key: dict(
                display_name=label_name,
                state="recorded",
                label=note,
                decision_at=doc["recorded_at"],
                source_note=note,
                jsf_ready_at_0815=ready,
                candidate_count=sum(counts.values())
                if all(v is not None for v in counts.values())
                else None,
            )
        },
    ), None


def morning_check(root, day):
    """Use the trade date itself as evidence; yesterday's success cannot cover today."""
    if any(key != "E" for key, _, _, _ in present_specs(root.parent.parent)):
        from trading_system.plan_e_accounts import adapters

        reports, plans = [], {}
        for key in adapters(root.parent.parent):
            row, error = plan_e_morning(root, day, key)
            name = LABELS[key]
            if error:
                plans[key] = dict(
                    display_name=name, label=error, source_note=error, state="pending"
                )
                reports.append(name + "：" + error)
            else:
                plans.update(row["plans"])
                line = morning_evidence(row, day, None)
                if row.get("state") == "recorded":
                    line = f"{clock_label(row['decision_at'])}　{row['plans'][key]['source_note']}"
                reports.append(name + "：" + line)
        return dict(
            target=day, source="plan_e_accounts", plans=plans, evidence="\n".join(reports)
        ), None
    if (root.parent.parent / "config/plan-e-v2.json").is_file():
        return plan_e_morning(root, day)
    report, issue = read_report(root / "morning-check" / (day + ".json"))
    if issue == "記録待ち":
        latest, latest_issue = read_report(root / "morning-check/latest.json")
        if latest.get("target") == day:
            report, issue = latest, None
        elif latest_issue == "読込エラー":
            issue = latest_issue
    if issue:
        return {}, ("まだ判定記録がありません" if issue == "記録待ち" else issue)
    if report.get("target") != day or not isinstance(report.get("plans"), dict):
        return {}, "対象日・記録形式を確認してください"
    return report, None


def check_time(receipt, field, day):
    stamp = receipt_time(receipt, field)
    if stamp is None:
        return "—"
    return stamp.strftime("%H:%M:%S" if stamp.date().isoformat() == day else "%m/%d %H:%M:%S")


def morning_text(value):
    # Use the current wording for saved receipts without rewriting their evidence.
    return (value or "").replace("以前の確定判定を使用", "確定判定を使用")


def morning_evidence(report, day, issue, expired=False):
    if issue:
        return f"対象寄付日 {day}　　{issue}"
    if report.get("source") == "plan_e_accounts":
        return report["evidence"]
    if report.get("source") == "plan_e_seed":
        return (
            f"プランE　初回判定待ち・{report['target']} 08:15 JST\n"
            f"初期残高日 {report['seed_date']}　保存された初回対象寄付日を表示"
        )
    if report.get("source") in ADAPTERS:
        return (
            f"プランE　対象寄付日 {day}　選定日 {report.get('signal_date') or '—'}\n"
            f"判定記録 {clock_label(report.get('decision_at'))}　{report.get('label', '')}"
        )
    title = morning_text(report.get("label")) or "判定状態を確認してください"
    if expired and report.get("state") == "pending":
        title = "期限経過・寄付前に全口座の確定を確認できません"
    return (
        f"{title}　　対象寄付日 {day}　　選定日 {report.get('signal_date') or '—'}\n"
        f"朝の開始 {check_time(report, 'started_at', day)}　　"
        f"全口座確定 {check_time(report, 'decision_at', day)}　　"
        f"期限 {check_time(report, 'deadline', day)} JST"
    )


def plan_evidence(report, key, expired=False):
    result = report.get("plans", {}).get(key)
    if not isinstance(result, dict):
        return ""
    day = report["target"]
    stamp = check_time(result, "decision_at", day)
    label = morning_text(result.get("label")) or "判定待ち"
    if expired and result.get("state") == "pending":
        label = "期限経過・確定記録なし"
    line = f"{result.get('display_name', key)}　{label}　　確定 {stamp}"
    if result.get("candidate_count") is not None:
        line += f"　　候補 {result['candidate_count']}銘柄"
    if result.get("order_count") is not None:
        line += f"　　予定 {result['order_count']}件"
    return line


def needs_preopen_retry(plans, receipt, day):
    """Retry only while an active strategy still needs a decision for this open."""
    pending = {
        "waiting_inputs",
        "waiting_close_inputs",
        "waiting_calendar",
        "blocked",
        "awaiting_native_decision",
        "missing_native_decision",
        "error",
    }
    for p in plans.values():
        target = p.get("next_entry")
        if p.get("start", "") >= day or (target and target > day):
            continue
        state = p.get("status")
        if state in ("disabled", "stopped") or (
            target == day
            and p.get("decision_status") in ("stopped", "missed_preopen", "stopped_preopen")
        ):
            continue
        has_target = target == day or receipt.get("next_session") == day
        if has_target and state in pending:
            return True
        if target == day and state == "waiting_signal":
            return True
        if (
            receipt.get("next_session") == day
            and target
            and target < day
            and (p.get("last_decision") or "") < (receipt.get("target") or "")
        ):
            # The latest summary may still describe yesterday's healthy order.
            return True
    return False


def spawn_catchup(project, action="--catch-up"):
    executable = project / ".venv/Scripts/python.exe"
    return subprocess.Popen(
        [str(executable), "-B", "-X", "utf8", "-m", "trading_system.plan_forward", action],
        cwd=project,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


class PlanDashboard:
    def __init__(self, notebook, project, lock_probe):
        import tkinter as tk
        from tkinter import ttk

        self.project = project
        self.root = project / "data/plan-forward"
        self.lock_probe = lock_probe
        self.child = None
        self.child_result = ""
        self.gate_day = None
        self.evening_day = None
        self.deadline_day = None
        self.last_attempt = None
        self.last_values = None
        self.plans = {}
        self.steps = {}
        self.morning = {}
        self.notebook = notebook

        ui.configure(notebook)
        self.status_tab = status_tab = ttk.Frame(notebook)
        self.e_only = bool(present_specs(project))
        from trading_system.research.plan_f_report import present

        has_f = present(project)
        has_a = (project / "config/plan-a-r4.json").is_file()
        self.plan_a_status = None
        title = (
            "プランEの稼働状況" if self.e_only and not (has_f or has_a) else "各プランの稼働状況"
        )
        notebook.add(status_tab, text=title)
        self.canvas = canvas = tk.Canvas(status_tab, highlightthickness=0, background=ui.PAGE)
        scrollbar = ttk.Scrollbar(status_tab, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        self.frame = tab = ttk.Frame(canvas, padding=(18, 15), style="Desk.TFrame")
        content = canvas.create_window(0, 0, window=tab, anchor="nw")
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(content, width=e.width))
        tab.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        self.detail_open = False
        self.open_panel = None
        self.night_summary = "未確認"
        self.checked = tk.StringVar(master=tab)
        self.schedule_label = tk.StringVar(master=tab)
        self.saved_label = tk.StringVar(master=tab)
        self.morning_label = tk.StringVar(master=tab)
        self.plan_proof = tk.StringVar(master=tab)
        self.warnings = {}
        heading = ttk.Frame(tab, style="Desk.TFrame")
        heading.pack(fill="x", pady=(0, 12))
        title = notebook.tab(status_tab, "text")
        ttk.Label(heading, text=title, style="Desk.TLabel", font=ui.TITLE).pack(side="left")
        tk.Label(
            heading, text="ペーパー口座", bg=ui.TINT, fg=ui.TEAL, font=ui.SMALL, padx=9, pady=4
        ).pack(side="left", padx=12)
        self.stamp = ttk.Label(heading, style="Sub.Desk.TLabel")
        self.stamp.pack(side="right")
        self.banner = tk.Button(
            tab,
            font=ui.BODY,
            relief="flat",
            bd=0,
            padx=14,
            pady=9,
            anchor="w",
            justify="left",
            wraplength=720,
            command=self.open_warning,
        )
        self.banner.pack(fill="x", pady=(0, 12))
        self.plan_a_button = None
        if has_a:
            self.plan_a_button = tk.Button(
                tab,
                font=ui.BODY,
                relief="flat",
                bd=0,
                padx=14,
                pady=7,
                text="プランA　起動状況を確認中",
                anchor="w",
                justify="left",
                wraplength=730,
                cursor="hand2",
                bg=ui.WHITE,
                fg=ui.INK,
                activebackground=ui.TINT,
                activeforeground=ui.TEAL,
                command=lambda: self.choose_account(plan_a_desktop.KEY),
            )
            self.plan_a_button.pack(fill="x", pady=(0, 9))
        self.cells = None
        self.accounts = self.table(
            tab,
            [
                ("plan", "口座", 140),
                ("state", "判定・処理状態", 148),
                ("nav", "純資産", 122),
                ("net", "評価損益・率", 120 if self.e_only else 192),
                ("hold", "保有数", 62),
                ("mark", "最終評価日", 93),
                ("entry", "対象寄付日", 93),
            ],
            height=(5 if has_f else 2) + int(has_a),
            scrollable=not self.e_only,
        )
        self.profit_colours(self.accounts)
        if self.e_only:
            self.cells = ui.AccountCells(self.accounts, self.toggle_account)
            for col in self.accounts["columns"]:
                self.accounts.column(col, minwidth=self.accounts.column(col, "width") - 4)
        self.account_field = "plan"
        for key in self.accounts["columns"]:
            self.accounts.heading(key, command=lambda field=key: self.select_account_field(field))
        self.accounts.bind("<<TreeviewSelect>>", self.account_selected, add=True)
        self.accounts.bind("<Button-1>", self.click_account)
        self.accounts.bind("<Return>", self.toggle_selected)
        self.accounts.bind("<space>", self.toggle_selected)
        self.accounts.bind("<Escape>", lambda _e: self.set_detail(False))
        self.accounts.bind("<FocusIn>", self.paint_cells)
        self.accounts.bind("<FocusOut>", self.paint_cells)
        self.detail = tk.StringVar(master=tab)
        self.detail_box = ttk.LabelFrame(
            tab, text="口座の詳細", style="Desk.TLabelframe", padding=(10, 6)
        )
        tools = ttk.Frame(self.detail_box, style="Sheet.TFrame")
        tools.pack(side="bottom", fill="x", pady=(5, 0))
        ttk.Button(
            tools, text="閉じる", style="Desk.TButton", command=lambda: self.set_detail(False)
        ).pack(side="right")
        self.open_holdings = ttk.Button(
            tools, text="保有明細を見る  →", style="Primary.Desk.TButton", command=self.go_holdings
        )
        self.open_holdings.pack(side="right", padx=8)
        self.detail_text = tk.Text(
            self.detail_box,
            height=4,
            wrap="word",
            state="disabled",
            relief="flat",
            cursor="arrow",
            font=ui.BODY,
            foreground=ui.INK,
            background=ui.WHITE,
            takefocus=True,
        )
        detail_scroll = ttk.Scrollbar(
            self.detail_box, orient="vertical", command=self.detail_text.yview
        )
        self.detail_text.configure(yscrollcommand=detail_scroll.set)
        self.detail_text.pack(side="left", fill="both", expand=True)
        detail_scroll.pack(side="right", fill="y")
        for tag, colour in PROFIT_COLOURS.items():
            self.detail_text.tag_configure(tag, foreground=colour)
        self.detail.trace_add("write", lambda *_: self.render_account_detail())

        self.panel_buttons = ttk.Frame(tab, style="Desk.TFrame")
        self.panel_buttons.pack(fill="x", pady=(12, 0))
        self.panel_buttons.columnconfigure((0, 1), weight=1, uniform="cards")
        self.toggles = {}
        for index, name in enumerate(("morning", "night")):
            b = tk.Button(
                self.panel_buttons,
                bg=ui.WHITE,
                fg=ui.INK,
                font=ui.BOLD,
                relief="flat",
                bd=0,
                padx=14,
                pady=11,
                cursor="hand2",
                activebackground=ui.TINT,
                activeforeground=ui.TEAL,
                command=lambda name=name: self.toggle_panel(name),
            )
            b.grid(row=0, column=index, sticky="ew", padx=(0, 6) if index == 0 else (6, 0))
            self.toggles[name] = b
        morning_box = ttk.Frame(tab, style="Sheet.TFrame", padding=12)
        for var in (self.morning_label, self.plan_proof):
            ttk.Label(
                morning_box, textvariable=var, style="Sheet.TLabel", justify="left", wraplength=720
            ).pack(anchor="w", pady=4)
        rec = ttk.Frame(tab, style="Sheet.TFrame", padding=12)
        self.panels = {"morning": morning_box, "night": rec}
        self.recovery_label = tk.StringVar(master=tab)
        ttk.Label(
            rec,
            textvariable=self.recovery_label,
            justify="left",
            wraplength=720,
            style="Sheet.TLabel",
        ).pack(anchor="w", pady=(0, 6))
        self.recovery = self.table(
            rec,
            [
                ("stage", "処理", 150),
                ("date", "対象日", 100),
                ("state", "状態", 120),
                ("reason", "結果・理由", 310),
            ],
            height=6,
            expand=True,
        )
        self.step_detail = tk.StringVar(master=tab)
        ttk.Label(
            rec, textvariable=self.step_detail, wraplength=720, justify="left", style="Sheet.TLabel"
        ).pack(anchor="w", pady=(3, 0))
        self.recovery.bind("<<TreeviewSelect>>", lambda _e: self.show_step())
        self.footer = ttk.Frame(tab, style="Desk.TFrame")
        self.footer.pack(fill="x", pady=(10, 0))
        for var in (self.schedule_label, self.saved_label):
            ttk.Label(
                self.footer,
                textvariable=var,
                style="Sub.Desk.TLabel",
                wraplength=735,
                justify="left",
            ).pack(anchor="w", pady=2)
        self.add_holdings(notebook)
        if self.e_only or has_f or has_a:
            from trading_system.candidate_panel import CandidatePanel

            self.candidate_panel = CandidatePanel(notebook, project)
        self.wheel = notebook.winfo_toplevel().bind("<MouseWheel>", self.scroll_page, add=True)
        self.timer = tab.after_idle(self.on_startup)
        tab.bind("<Destroy>", self.on_destroy, add=True)

    @staticmethod
    def table(parent, fields, height, expand=False, scrollable=True):
        from tkinter import ttk

        wrapper = ttk.Frame(parent)
        wrapper.pack(fill="both" if expand else "x", expand=expand)
        tree = ttk.Treeview(
            wrapper,
            columns=[f[0] for f in fields],
            show="headings",
            style="Desk.Treeview",
            height=height,
            selectmode="browse",
        )
        right = {
            "nav",
            "net",
            "hold",
            "mark",
            "entry",
            "shares",
            "entry_price",
            "current_price",
            "price_date",
        }
        for key, name, width in fields:
            anchor = "e" if key in right else "w"
            tree.heading(key, text=name, anchor=anchor)
            tree.column(key, width=width, minwidth=min(width, 50), anchor=anchor)
        tree.pack(side="left", fill="both", expand=True)
        if scrollable:
            scroll = ttk.Scrollbar(wrapper, orient="vertical", command=tree.yview)
            tree.configure(yscrollcommand=scroll.set)
            scroll.pack(side="right", fill="y")
        return tree

    @staticmethod
    def profit_colours(tree):
        from tkinter import ttk

        style = ttk.Style(tree)
        # Keep gain/loss colours readable even when the row is selected.
        style.map(
            "Profit.Treeview",
            foreground=[("disabled", "#777777")],
            background=[("selected", "#e7edf6")],
        )
        tree.configure(style="Profit.Treeview")
        for tag, colour in PROFIT_COLOURS.items():
            tree.tag_configure(tag, foreground=colour)

    def add_holdings(self, notebook):
        import tkinter as tk
        from tkinter import ttk

        self.holdings_tab = tab = ttk.Frame(notebook, padding=(18, 15), style="Desk.TFrame")
        notebook.add(tab, text="保有銘柄")
        header = ttk.Frame(tab, style="Desk.TFrame")
        header.pack(fill="x")
        ttk.Label(header, text="保有銘柄", style="Desk.TLabel", font=ui.TITLE).pack(side="left")
        ttk.Label(header, text="保存済み日足の最新終値", style="Sub.Desk.TLabel").pack(
            side="left", padx=12
        )
        ttk.Button(
            header, text="← 口座一覧", command=self.back_to_accounts, style="Desk.TButton"
        ).pack(side="right", padx=(8, 0))
        self.market_window = None

        def open_monitor():
            from trading_system.paper_monitor import Monitor

            if self.market_window is None or not self.market_window.winfo_exists():
                self.market_window = tk.Toplevel(tab)
                Monitor(self.market_window, self.project)
            self.market_window.deiconify()
            self.market_window.lift()

        ttk.Button(
            header,
            text="日中の保有モニターを開く",
            command=open_monitor,
            style="Primary.Desk.TButton",
        ).pack(side="right")
        self.filter_bar = ttk.Frame(tab, style="Desk.TFrame")
        self.filter_bar.pack(fill="x", pady=(12, 0))
        self.filter_buttons = {}
        self.holding_filter = None
        self.holding_info = tk.StringVar(master=tab)
        self.holding_rows = {}
        self.holding_names = {}
        self.holdings_status = tk.StringVar(master=tab)
        ttk.Label(
            tab,
            textvariable=self.holdings_status,
            wraplength=730,
            justify="left",
            style="Desk.TLabel",
        ).pack(anchor="w", pady=(8, 10))
        self.holdings = self.table(
            tab,
            [
                ("plan", "口座", 100),
                ("code", "コード", 54),
                ("name", "銘柄名", 146),
                ("shares", "株数", 57),
                ("entry_price", "取得単価（円）", 104),
                ("current_price", "保存終値（円）", 104),
                ("net", "評価損益・率", 196),
                ("price_date", "終値日", 92),
                ("entry_date", "取得日", 105),
                ("note", "備考", 220),
            ],
            height=4,
            expand=True,
        )
        self.profit_colours(self.holdings)
        for col in self.holdings["columns"]:
            width = self.holdings.column(col, "width")
            self.holdings.column(col, minwidth=width - 6)
        self.fit_holdings()
        self.holdings.bind("<<TreeviewSelect>>", self.show_holding)
        self.holdings.bind("<Configure>", self.fit_holdings)
        ttk.Label(
            tab,
            textvariable=self.holding_info,
            style="Sheet.TLabel",
            padding=10,
            wraplength=715,
            justify="left",
        ).pack(fill="x", pady=(8, 0))
        ttk.Label(
            tab,
            style="Sub.Desk.TLabel",
            text="行を選ぶと口座・取得日・備考を表示します。評価損益は購入費用込みで、売却費用は含みません。",
            wraplength=735,
            justify="left",
        ).pack(anchor="w", pady=(8, 0))
        self.holdings_reader = HoldingsReader(self.project)
        self.last_holdings = None

    def refresh_holdings(self, plans, now):
        data = self.holdings_reader.read(plans, now)
        keys = tuple(ordered_accounts(plans))
        changed = (None, *keys) != tuple(self.filter_buttons)
        if changed:
            self.build_filters(keys)
        if not changed and data == self.last_holdings:
            return
        self.last_holdings = data
        self.draw_holdings(plans)

    def build_filters(self, keys):
        from tkinter import ttk

        for button in self.filter_buttons.values():
            button.destroy()
        self.filter_buttons.clear()
        if self.holding_filter not in keys:
            self.holding_filter = None
        for index, key in enumerate((None, *keys)):
            title = ui.short_name(key) if key else "全口座"
            button = ttk.Button(
                self.filter_bar, text=title, width=-6, command=lambda k=key: self.filter_holdings(k)
            )
            button.grid(column=index % 5, row=index // 5, padx=(0, 6), pady=2)
            self.filter_buttons[key] = button

    def filter_holdings(self, key):
        self.holding_filter = key
        self.draw_holdings(self.plans)

    def go_holdings(self):
        selected = self.accounts.selection()
        if selected:
            self.filter_holdings(selected[0])
            self.notebook.select(self.holdings_tab)

    def back_to_accounts(self):
        self.notebook.select(self.status_tab)
        if self.holding_filter in self.plans:
            self.choose_account(self.holding_filter)

    def draw_holdings(self, plans):
        data = self.last_holdings
        if data is None:
            return
        key = self.holding_filter
        for k, button in self.filter_buttons.items():
            button.configure(style="Primary.Desk.TButton" if k == key else "Desk.TButton")
        rows = [r for r in data["rows"] if key is None or r["plan"] == key]
        self.holding_names = {k: p.get("display_name", k) for k, p in plans.items()}
        status = data["status"]
        if key is not None:
            name = self.holding_names.get(key, key)
            status = next((s for s in status.split("　　") if s.startswith(name + "：")), "")
            if not status:
                status = f"{name}　{len(rows)}件" if rows else f"{name}　保有明細は未確認です"
        self.holdings_status.set(status + ("\n" + data["issue"] if data["issue"] else ""))
        tree = self.holdings
        self.fit_holdings()
        selected = tree.selection()
        remembered = self.holding_rows.get(selected[0]) if selected else None
        if tree.get_children():
            tree.delete(*tree.get_children())
        self.holding_rows.clear()
        active = None
        for row in rows:
            code = row["code"]
            display_code = code[:-1] if len(code) == 5 and code.endswith("0") else code
            item = self.holdings.insert(
                "",
                "end",
                tags=(profit_tag(row.get("net")),),
                values=(
                    ui.short_name(row["plan"])
                    if row["plan"] in ui.NAMES
                    else plans.get(row["plan"], {}).get("display_name", row["plan"]),
                    display_code,
                    row["name"],
                    share_price(row["shares"]),
                    share_price(row["entry_price"]),
                    share_price(row["current_price"]),
                    profit_display(row.get("net"), row.get("return_pct")),
                    row["price_date"] or "未確認",
                    row["entry_date"] or "未確認",
                    row["note"],
                ),
            )
            identity = (row["plan"], row["code"], row["entry_date"])
            self.holding_rows[item] = identity
            if identity == remembered:
                active = item
        if rows:
            target = active or tree.get_children()[0]
            tree.selection_set(target)
            tree.focus(target)
            tree.see(target)
        self.show_holding()

    def fit_holdings(self, _event=None):
        tree = self.holdings
        columns = ["code", "name", "shares", "entry_price", "current_price", "net", "price_date"]
        if self.holding_filter is None:
            columns.insert(0, "plan")
            if tree.winfo_width() < 870:
                columns.remove("entry_price")
        if tuple(columns) != tree["displaycolumns"]:
            tree.configure(displaycolumns=columns)

    def show_holding(self, _event=None):
        selected = self.holdings.selection()
        if not selected:
            self.holding_info.set(
                "表示する明細はありません。口座ごとの確認状況は上欄に表示しています。"
            )
            return
        row = self.holdings.item(selected[0], "values")
        key = self.holding_rows[selected[0]][0]
        name = self.holding_names.get(key, row[0])
        self.holding_info.set(
            f"{name}　 {row[1]}  {row[2]}　 {row[3]}株　 取得日 {row[8]}\n"
            f"取得単価 {row[4]}　　保存終値 {row[5]}（{row[7]}）　　評価損益 {row[6]}"
            + (f"\n備考　{row[9]}" if row[9] else "")
        )

    def on_destroy(self, event):
        if event.widget == self.frame:
            self.frame.winfo_toplevel().unbind("<MouseWheel>", self.wheel)
            if self.timer:
                self.frame.after_cancel(self.timer)
                self.timer = None

    def on_startup(self):
        # Opening the tool starts the configured paper programs at any hour.
        # The worker/dispatch lock checks are shared with timed runs.
        if (self.project / "config/forward-plans.json").is_file():
            self.start()
        self.tick()

    def tick(self, opening=False):
        self.refresh()
        now = datetime.now(JST)
        self.saved_label.set(saved_evening_work(self.project, now, self.last_values[2]))
        self.schedule_label.set(
            "07:45 A資料確認　　08:15 A・E判定　　08:55 A板照合　　22:00 引け処理"
            if getattr(self, "plan_a_button", None)
            else "07:40 寄付前確認　　08:15 プランE日証金判定　　平日22:00 引け処理"
            if self.e_only
            else "07:40 寄付前確認　　平日22:00 日足保存・情報取得・引け処理"
        )
        self.check_morning(now, opening)
        self.check_deadline(now)
        self.check_evening(now)
        self.timer = self.frame.after(2000, self.tick)

    def check_morning(self, now, opening=False):
        today = now.date()
        gate = PREOPEN_CHECK
        after_gate = now.time() >= gate
        if today.weekday() >= 5 or (not after_gate and not opening):
            return
        # Allow a window left open overnight to resume during the session after sleep.
        if opening and now.hour >= 12:
            self.gate_day = today
            return
        if now.time() >= time(15, 30) or not (self.project / "config/forward-plans.json").is_file():
            return
        recovery = self.last_values[2]
        if (
            (recovery.get("target") or "")
            < today.isoformat()
            < (recovery.get("next_session") or "")
        ):
            return
        if self.last_values[4]:
            return  # A worker already owns the recovery; check its receipt on the next tick.
        retry = (
            after_gate
            and now.time() < time(9)
            and needs_preopen_retry(self.plans, recovery, today.isoformat())
        )
        if self.gate_day == today and not retry:
            return
        if retry:
            attempts = [
                v
                for v in (self.last_attempt, receipt_time(recovery, "checked_at"))
                if v and v.date() == today and v.time() >= gate
            ]
            if attempts:
                at = max(attempts) + timedelta(minutes=5)
                if at > now:
                    if at.time() < time(9):
                        self.schedule_label.set(
                            f"寄付前の未確定分を {at:%H:%M} に再確認　　"
                            "平日22:00 日足保存・情報取得・引け処理"
                        )
                    return
        if recovery.get("status") == "ok":
            began = receipt_time(recovery, "started_at")
            if (
                began
                and began.date() == today
                and not retry
                and (not after_gate or began.time() >= gate)
            ):
                if after_gate:
                    self.gate_day = today
                return
        self.start()

    def check_deadline(self, now):
        """Record the first post-open outcome for an actual outstanding morning check."""
        day = now.date()
        if (
            self.deadline_day == day
            or self.last_values[4]
            or self.morning.get("target") != day.isoformat()
            or self.morning.get("state") != "pending"
            or not time(9) <= now.time() < time(15, 30)
        ):
            return
        self.deadline_day = day
        self.start()

    def check_evening(self, now):
        day = now.date()
        if now.time() < EVENING_CHECK or day.weekday() >= 5 or self.evening_day == day:
            return
        if self.last_values[4] or not (self.project / "config/forward-plans.json").is_file():
            return
        rec = self.last_values[2]
        if (rec.get("target") or "") < day.isoformat() < (rec.get("next_session") or ""):
            return
        path = self.root / "recovery/evening" / (day.isoformat() + ".json")
        saved, _ = read_report(path)
        if saved.get("status") == "ok":
            self.evening_day = day
            return
        self.start("--evening-check")

    def busy(self):
        if self.child is not None and self.child.poll() is None:
            return True
        try:
            return self.lock_probe(self.root / "recovery/dispatch/writer.lock")
        except OSError:
            return False

    def start(self, action="--catch-up"):
        if self.busy():
            self.refresh()
            return
        now = datetime.now(JST)
        if action == "--evening-check":
            self.evening_day = now.date()
        else:
            self.last_attempt = now
            if now.time() >= PREOPEN_CHECK:
                self.gate_day = now.date()
        try:
            self.child = spawn_catchup(self.project, action)
            self.child_result = ""
        except OSError:
            self.child = None
            self.child_result = (
                "復旧処理を起動できません。Python環境を確認し、ツールを開き直してください。"
            )
        self.refresh()

    def refresh(self):
        if self.child is not None and (code := self.child.poll()) is not None:
            self.child_result = (
                "" if code == 0 else "未完了の処理があります。記録を確認してください。"
            )
            self.child = None
        running = self.busy()
        summary, summary_issue = read_report(self.root / "summary.json")
        if self.e_only or isinstance(summary.get("plans"), dict):
            include_plan_e(self.root, summary)
            if self.e_only:
                summary_issue = None
        rec, rec_issue = read_report(self.root / "recovery/latest.json")
        now = datetime.now(JST)
        day = now.date().isoformat()
        if getattr(self, "plan_a_button", None):
            self.update_plan_a(summary.get("plans"), now)
        if hasattr(self, "candidate_panel"):
            self.candidate_panel.refresh(now)
        expired = now.time() >= time(9)
        proof, proof_issue = morning_check(self.root, day)
        values = (
            summary,
            summary_issue,
            rec,
            rec_issue,
            running,
            self.child_result,
            day,
            proof,
            proof_issue,
            expired,
        )
        plans = summary.get("plans", {})
        if not isinstance(plans, dict) or not all(isinstance(p, dict) for p in plans.values()):
            plans = {}
        self.refresh_holdings(plans, now)
        if values == self.last_values:
            self.show_account()  # A newly saved price may update holdings without changing NAV.
            return
        self.last_values = values
        self.morning = proof
        self.morning_label.set(morning_evidence(proof, day, proof_issue, expired))
        self.plan_proof.set(
            "\n".join(
                line
                for k in ordered_accounts(proof.get("plans", {}))
                if (line := plan_evidence(proof, k, expired))
            )
        )
        self.checked.set(
            "ペーパー口座　　最終確認 " + (summary_issue or clock_label(summary.get("checked_at")))
        )
        for e_key, _, _, _ in SPECS:
            e_plan = plans.get(e_key, {})
            messages = e_plan.get("alerts") or []
            if messages:
                self.checked.set(self.checked.get() + "　" + e_key + "：" + "／".join(messages))
                notice = (e_key, e_plan.get("last_mark"), tuple(messages))
                notices = getattr(self, "_e_notices", {})
                if notices.get(e_key) != notice:
                    notices[e_key] = notice
                    self._e_notices = notices
                    self.frame.bell()
        self.plans = summary.get("plans", {})
        if not isinstance(self.plans, dict) or not all(
            isinstance(p, dict) for p in self.plans.values()
        ):
            self.plans = {}
            self.checked.set("ペーパー口座の集計形式を確認してください。")
        for key in self.accounts.get_children():
            if key not in self.plans:
                self.accounts.delete(key)
        for index, key in enumerate(ordered_accounts(self.plans)):
            p = self.plans[key]
            row = (
                p.get("display_name") or ACCOUNT_LABELS.get(key, key + "プラン"),
                *account_line(p),
            )
            net, _ = performance(performance_value(p), p.get("capital"))
            tags = (profit_tag(net),)
            if self.accounts.exists(key):
                self.accounts.item(key, values=row, tags=tags)
                self.accounts.move(key, "", index)
            else:
                self.accounts.insert("", index, iid=key, values=row, tags=tags)
        rows = max(2, len(self.plans))
        self.accounts.configure(height=rows if self.cells else min(6, rows))
        if not self.accounts.selection() and self.accounts.get_children():
            first = self.accounts.get_children()[0]
            self.accounts.selection_set(first)
            self.accounts.focus(first)
        self.show_account()
        target = rec.get("target") or "—"
        when = clock_label(rec.get("checked_at") or rec.get("started_at"))
        state = rec.get("status", "")
        if running:
            title = "実行中"
        elif state == "running":
            title = "前回の処理が途中で終了・要再確認"
        else:
            title = rec_issue or STEP_STATES.get(state, state or "未確認")
        detail = rec.get("reason") or self.child_result
        self.recovery_label.set(
            f"{title}　　対象取引日 {target}　　最終確認 {when}" + (f"\n{detail}" if detail else "")
        )
        self.steps = rec.get("steps", {})
        if not isinstance(self.steps, dict) or not all(
            isinstance(s, dict) for s in self.steps.values()
        ):
            self.steps = {}
            self.recovery_label.set("復旧記録の形式を確認してください。")
        if self.e_only:
            self.steps = {
                key: step
                for key, step in self.steps.items()
                if not key.startswith("native_") and key not in {"a_preopen", "legacy_close"}
            }
            if "plans" in self.steps:
                self.steps["plans"] = dict(
                    date=e_plan.get("last_mark"),
                    status=e_plan.get("status", "pending"),
                    reason="プランEの処理状態は上の口座欄と朝の判定根拠を参照",
                )
        for key in self.recovery.get_children():
            if key not in self.steps:
                self.recovery.delete(key)
        for key, step in self.steps.items():
            stage = step.get("status", "")
            state_label = STEP_STATES.get(stage, stage or "未確認")
            if stage == "running" and not running:
                state_label = "前回中断"
            fields = (
                "プランE更新" if self.e_only and key == "plans" else STEP_LABELS.get(key, key),
                step.get("date") or "—",
                state_label,
                step_result(step),
            )
            if self.recovery.exists(key):
                self.recovery.item(key, values=fields)
            else:
                self.recovery.insert("", "end", iid=key, values=fields)
        self.show_step()
        self.night_summary = title
        self.stamp.configure(
            text="最終確認　" + (summary_issue or clock_label(summary.get("checked_at")))
        )
        self.update_overview()

    def update_plan_a(self, plans, at):
        key = plan_a_desktop.KEY
        plan = plans.get(key) if isinstance(plans, dict) else None
        info = plan_a_desktop.view(self.project, plan or {}, at, self.lock_probe)
        if isinstance(plan, dict):
            plan["desktop"] = info
        if info == self.plan_a_status:
            return
        self.plan_a_status = info
        self.plan_a_button.configure(
            text=f"{plan_a_desktop.TITLE}　｜　{info['label']}　　{info['message']}"
            f"　　更新 {info['updated']}　›",
            state="normal" if plan else "disabled",
            bg=ui.CREAM if info["warn"] else ui.WHITE,
            fg=ui.WARN if info["warn"] else ui.TEAL,
            disabledforeground=ui.WARN,
        )

    def scroll_page(self, event):
        if self.notebook.select() != str(self.status_tab):
            return
        if event.widget in (self.detail_text, self.recovery):
            return
        if self.canvas.yview() != (0.0, 1.0):
            self.canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

    def account_selected(self, _event):
        self.show_account()
        self.paint_cells()

    def paint_cells(self, _event=None):
        if self.cells:
            selected = self.accounts.selection()
            self.cells.opened = selected[0] if self.detail_open and selected else None
            self.cells.warnings = set(self.warnings)
            self.cells.queue_paint()

    def update_overview(self):
        self.warnings.clear()
        for key in self.accounts.get_children():
            plan = self.plans[key]
            state = self.accounts.set(key, "state")
            if (
                plan.get("alerts")
                or plan.get("desktop", {}).get("warn")
                or display_status(plan)
                in {
                    "operator_stop",
                    "calendar_unconfirmed",
                    "blocked",
                    "needs_review",
                    "error",
                    "missed_preopen",
                    "stopped_preopen",
                    "stopped",
                    "missing_native_decision",
                }
                or state.startswith("DD")
            ):
                reason = (
                    plan.get("desktop", {}).get("message")
                    or "／".join(plan.get("alerts") or [])
                    or plan.get("issue")
                    or state
                )
                self.warnings[key] = f"{ui.short_name(key)}　{reason}"
        count = len(self.warnings)
        if count:
            msg = f"◆  要確認 {count}口座　　" + "　／　".join(self.warnings.values()) + "　 ›"
            bg, fg = ui.CREAM, ui.WARN
        else:
            msg = "口座を選ぶと詳細が開きます。列の見出しで確認する項目を切り替えられます。"
            bg, fg = ui.TINT, ui.TEAL
            if not self.plans:
                msg = "口座の集計記録を待っています。　" + self.checked.get()
                bg, fg = ui.CREAM, ui.WARN
        self.banner.configure(
            text=msg,
            bg=bg,
            fg=fg,
            activebackground=bg,
            activeforeground=fg,
            state="normal" if count else "disabled",
            disabledforeground=fg,
            cursor="hand2" if count else "arrow",
        )
        self.paint_cells()
        self.update_panels()

    def open_warning(self):
        if self.warnings:
            keys = list(self.warnings)
            selected = self.accounts.selection()
            current = selected[0] if selected and self.detail_open else None
            index = (keys.index(current) + 1) % len(keys) if current in keys else 0
            self.choose_account(keys[index])

    def update_panels(self):
        evidence = self.morning.get("plans", {})
        # Plan F has a separate decision schedule and does not write an 08:15 E receipt.
        expected = [key for key, *_ in SPECS if key in self.plans]
        recorded = sum(
            isinstance(evidence.get(key), dict) and evidence[key].get("state") == "recorded"
            for key in expected
        )
        morning = (
            f"プランE 08:15の判定　記録 {recorded} / {len(expected)} 口座"
            if self.e_only and expected
            else "08:15の判定　　 判定根拠を表示"
        )
        for name, text in (
            ("morning", morning),
            ("night", f"夜間処理　　 {self.night_summary}"),
        ):
            active = self.open_panel == name
            self.toggles[name].configure(
                text=text + ("　⌃" if active else "　⌄"),
                bg=ui.TINT if active else ui.WHITE,
                fg=ui.TEAL if active else ui.INK,
                wraplength=330,
            )

    def toggle_panel(self, name):
        if self.open_panel:
            self.panels[self.open_panel].pack_forget()
        self.open_panel = name if name != self.open_panel else None
        if self.open_panel:
            self.panels[name].pack(fill="x", before=self.footer, pady=(6, 0))
            self.frame.update_idletasks()
            self.canvas.yview_moveto(
                self.panel_buttons.winfo_y() / max(1, self.frame.winfo_height())
            )
        else:
            self.canvas.yview_moveto(0)
        self.update_panels()

    def click_account(self, event):
        key = self.accounts.identify_row(event.y)
        if key and self.accounts.identify_region(event.x, event.y) == "cell":
            self.toggle_account(key)
            return "break"

    def toggle_selected(self, _event):
        keys = self.accounts.selection()
        if keys:
            self.toggle_account(keys[0])
        return "break"

    def toggle_account(self, key):
        if self.detail_open and self.accounts.selection() == (key,):
            self.set_detail(False)
        else:
            self.choose_account(key)

    def choose_account(self, key):
        self.accounts.focus_set()
        self.accounts.focus(key)
        self.accounts.selection_set(key)
        self.accounts.see(key)
        self.select_account_field("plan")

    def set_detail(self, opened):
        self.detail_open = opened
        if opened:
            self.detail_box.pack(fill="x", before=self.panel_buttons, pady=(8, 0))
        else:
            self.detail_box.pack_forget()
            self.accounts.focus_set()
        self.paint_cells()

    def select_account_field(self, field):
        self.set_detail(True)
        self.account_field = field
        self.show_account()
        self.detail_text.yview_moveto(0)

    def render_account_detail(self):
        self.detail_text.configure(state="normal")
        self.detail_text.delete("1.0", "end")
        self.detail_text.insert("1.0", self.detail.get())
        for index, line in enumerate(self.detail.get().splitlines(), 1):
            if line.startswith(("評価損益　", "出金込み評価損益　")):
                value = line.split("　", 1)[1]
                tag = (
                    "gain"
                    if value.startswith("+")
                    else "loss"
                    if value.startswith("-")
                    else "neutral"
                )
                self.detail_text.tag_add(tag, f"{index}.0", f"{index}.end")
        self.detail_text.configure(state="disabled")

    def show_account(self):
        chosen = self.accounts.selection()
        if not chosen:
            self.detail_box.configure(text="口座の詳細")
            value = "口座の集計記録を待っています。"
        else:
            key = chosen[0]
            field = self.account_field
            label = self.plans[key].get("display_name", key + "プラン")
            self.detail_box.configure(text=f"{self.accounts.heading(field, 'text')} — {label}")
            value = self.account_detail(key, field)
        self.open_holdings.configure(state="normal" if chosen else "disabled")
        if self.detail.get() != value:
            self.detail.set(value)

    def account_detail(self, key, field):
        plan = self.plans.get(key, {})
        line = account_line(plan)
        issue = plan.get("issue") or plan.get("reason")
        count = plan.get("candidates")
        if plan.get("decision_status") == "ready":
            count = len(plan.get("picks", []))
        evidence = self.morning.get("plans", {}).get(key)
        source = morning_text(evidence.get("source_note")) if isinstance(evidence, dict) else None
        display_name = plan.get("display_name", key)
        summary = (
            f"{display_name}　{plan.get('name', '')}　　現金 {yen(plan.get('cash'))}　　"
            f"最終判定 {plan.get('last_decision') or '未判定'}"
            + (f"　　候補 {count}銘柄" if count is not None else "")
            + (f"　　予定 {plan['orders']}件" if plan.get("orders") is not None else "")
            + (f"\n{issue}" if issue else "")
            + (f"\n朝の判定根拠　{source}" if source else "")
        )
        if plan.get("adapter") == "plan_a_r4":
            info = plan.get("desktop", {})
            summary = (
                f"{display_name}　{line[0]}　現物ペーパー専用・実発注なし"
                f"\n{info.get('message') or issue or '状態を確認中'}"
                f"\n{info.get('details', '')}"
                "\n07:45 資料確認　08:15 選定　08:55 板照合　引け後に精算"
            )
            if "sessions" in plan:
                summary += (
                    f"\n経過 {plan['sessions']}営業日　決済 {plan['closed']}件"
                    f"　欠測・見送り {plan['missed']}日　最大DD {plan['max_drawdown_pct']:.2f}%"
                    f"\n現金 {yen(plan['cash'])}　手数料 {yen(plan['fees'])}"
                    f"　追加の滑り {yen(plan['modeled_slippage'])}"
                )
        if plan.get("adapter") == "plan_f" and plan.get("coverage_counts"):
            counts = plan["coverage_counts"]
            summary += (
                f"\n決算 {counts.get('summary_days', '—')}/11日"
                f"　信用規制 {counts.get('alert_days', '—')}/6日"
                f"　日証金 {counts.get('jsf_days', '—')}/12日"
                f"\n前営業日の開示 {counts.get('signal_disclosures', '—')}件"
                f"（補完 {counts.get('signal_added', '—')}件）"
                f"　規制表 {counts.get('signal_alerts', '—')}件"
                f"\n決算条件 {counts.get('reaction_events', '—')}件　選定途中の候補"
                f" E1 {counts.get('e1_raw', '—')}件　AF {counts.get('af_raw', '—')}件"
            )
        if plan.get("adapter") in ADAPTERS:
            dd, invested = plan.get("drawdown_pct"), plan.get("invested_pct")
            if plan.get("adapter") in MARGIN_ADAPTERS:
                summary += (
                    "\nDは現物優先・不足時のみ制度信用、Vは現物"
                    if plan.get("adapter") == "plan_e_cash_first"
                    else "\n信用買いあり（独立ペーパー口座）"
                )
                ratio = plan.get("maint_ratio")
                summary += (
                    f"\n信用建玉 {yen(plan.get('margin_notional'))}　"
                    f"未払金利 {yen(plan.get('total_accrued_interest'))}"
                )
                summary += f"　維持率 {ratio:.2%}" if ratio is not None else "　維持率 未確認"
            else:
                summary += "\n通常 D40%／V60%　逆風時 D20%／V30%　現物"
            if dd is not None and invested is not None:
                summary += f"\nDD {dd:.2f}%　投資比率 {invested:.2f}%　最終評価 {line[4]}"
            # Current morning proof is independent of an older saved batch summary.
            jsf = evidence.get("jsf_ready_at_0815") if isinstance(evidence, dict) else None
            summary += (
                "\n08:15 日証金　"
                + {True: "確認済み", False: "不足・D新規見送り", None: "未観測"}[jsf]
            )
            if plan.get("close_wait"):
                summary += "\n" + plan["close_wait"]
            if plan.get("alerts"):
                summary += "\n" + "\n".join(plan["alerts"])
        if plan.get("adapter") == CAP_ADAPTER:
            summary += "\n" + capital_management_text(plan)
        if field == "plan":
            return summary
        if field == "state":
            return f"判定・処理状態　{line[0]}\n対象寄付日　{line[5]}\n" + summary
        if field == "nav" and plan.get("adapter") == CAP_ADAPTER:
            return (
                f"口座純資産　{line[1]}\n最終評価日　{line[4]}\n"
                f"口座集計の現金　{yen(plan.get('cash'))}\n" + capital_management_text(plan)
            )
        if field == "nav":
            return (
                f"純資産　{line[1]}\n最終評価日　{line[4]}\n"
                f"口座集計の現金　{yen(plan.get('cash'))}\n"
                f"開始資金　{yen(plan.get('capital'))}"
            )
        if field == "net" and plan.get("adapter") == CAP_ADAPTER:
            return (
                f"出金込み評価損益　{line[2]}\n"
                f"総資産 {yen(plan.get('total_wealth'))} − 開始資金 {yen(plan.get('capital'))}\n"
                "総資産＝口座純資産＋累計出金。出金は運用損失に含めません。\n"
                + capital_management_text(plan)
            )
        if field == "net":
            return (
                f"評価損益　{line[2]}\n"
                f"純資産 {line[1]} − 開始資金 {yen(plan.get('capital'))}\n"
                f"最終評価日　{line[4]}\n損益率は開始資金が基準です。"
                "口座に記帳済みの費用を反映しています。"
            )
        if field == "mark":
            return (
                f"最終評価日　{line[4]}\n純資産　{line[1]}\n評価損益　{line[2]}\n"
                "保存済みの口座評価の日付です。保有銘柄の終値の日付とは別に確認してください。"
            )
        if field == "entry":
            rows = [
                f"対象寄付日　{line[5]}",
                f"対象選定日　{plan.get('next_signal') or plan.get('last_decision') or '未確認'}",
                f"確定時刻　{clock_label(plan.get('decision_recorded_at'))}",
                summary,
            ]
            if plan.get("picks"):
                rows.append("保存済みの候補銘柄")
                rows.extend(f"{p['code']}　{p.get('name', '')}" for p in plan["picks"])
            return "\n".join(rows)
        data = self.last_holdings or {}
        held = [row for row in data.get("rows", []) if row["plan"] == key]
        rows = [f"保有数　{line[3]}銘柄"]
        if not held:
            rows.append(
                "現在の保有銘柄はありません。" if line[3] == "0" else "保有明細を確認できません。"
            )
        for row in held:
            code = row["code"]
            code = code[:-1] if len(code) == 5 and code.endswith("0") else code
            prices = [
                "未確認" if positive(row[k]) is None else share_price(row[k]) + "円"
                for k in ("entry_price", "current_price")
            ]
            rows.extend(
                [
                    f"{code}　{row['name']}　{share_price(row['shares'])}株",
                    f"取得価格 {prices[0]}　最新終値 {prices[1]}"
                    f"（{row['price_date'] or '日付未確認'}）",
                    f"評価損益　{profit_display(row.get('net'), row.get('return_pct'))}",
                ]
            )
            if row.get("note"):
                rows.append(row["note"])
        if held and data.get("issue"):
            rows.append(data["issue"])
        return "\n".join(rows)

    def show_step(self):
        keys = self.recovery.selection()
        reason = step_result(self.steps.get(keys[0], {})) if keys else None
        self.step_detail.set(reason or "")
