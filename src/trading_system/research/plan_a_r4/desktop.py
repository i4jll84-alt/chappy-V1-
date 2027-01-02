"""Read-only operational view of the local Plan A account for V1's two tabs."""

from datetime import date, datetime, time

from .base import JST, KEY, START, read, root

TITLE = "プランA　R4_M2"


def clock_text(value):
    if not value:
        return "未記録"
    return datetime.fromisoformat(value).astimezone(JST).strftime("%m/%d %H:%M")


def hint(code):
    if not code:
        return ""
    if any("ぁ" <= c <= "龯" for c in code):
        return code[:84]
    if "calendar" in code:
        return "取引日カレンダーを確認"
    if "delist" in code or "jpx" in code or "rights" in code:
        return "JPXの公表資料を確認"
    if "selection_window" in code or "preopen_window" in code:
        return "寄り前の締切を過ぎたため新規買いなし"
    if "stop" in code:
        return "停止設定・リスク制限を確認"
    if "bar" in code or "market" in code or "daily" in code:
        return "確定日足の保存状況を確認"
    if "summary" in code or "earnings" in code or "disclosure" in code:
        return "開示・決算予定の受信状況を確認"
    return "原本と判定記録を確認"


def view(project, plan, at, lock_probe):
    """No starts, repairs, broker calls or collection. Never infer activity from a file."""
    try:
        return describe(project, plan, at.astimezone(JST), lock_probe)
    except (ValueError, OSError, TypeError, KeyError, AttributeError, OverflowError):
        return dict(
            label="要確認",
            message="口座の起動記録を読み取れません",
            details="プランAの登録・台帳・時刻を確認してください。",
            warn=True,
            updated="未確認",
        )


def describe(project, plan, at, lock_probe):
    book = root(project)
    today, hm = at.date().isoformat(), at.time()
    target = plan.get("next_entry") or START
    day = date.fromisoformat(target).strftime("%m/%d")
    state = plan.get("status")
    checked = plan.get("checked_at")
    updated = clock_text(checked)
    details = [f"開始日 {START}　次の対象日 {target}　口座更新 {updated}"]
    path = book / "inputs/last_check.json"
    if path.is_file():
        latest = read(path)
        if latest.get("target") == target and datetime.fromisoformat(latest["finished_at"]) <= at:
            result = "受信確認済み" if latest.get("state") == "checked" else "一部未確認"
            details.append(f"資料の確認 {clock_text(latest['finished_at'])}　{result}")
    count = plan.get("candidate_count")
    watch = plan.get("broker_symbols_requested")
    if plan.get("preview_target") == target:
        number = plan.get("preview_count")
        draft = (
            f"暫定 {number}件"
            if plan.get("preview_complete") and number is not None
            else "資料確認待ち"
        )
        details.append(f"{clock_text(plan.get('preview_at'))} 試算　{draft}　朝に再判定")
    else:
        draft = "暫定候補は未集計"
    issue = hint(
        plan.get("issue")
        or (plan.get("preview_issue") if not plan.get("decision_status") else None)
    )
    last = plan.get("last_session") or {}
    if last:
        n = last["candidates"]
        selected = "未確定" if n is None else str(n) + "件"
        details.append(
            f"{last['day']} 精算　朝の候補 {selected}"
            f"　模擬買い {last['buys']}件・売り {last['sales']}件"
        )
    if plan.get("decision_recorded_at"):
        chosen = f"候補 {count}件" if count is not None else "新規見送り"
        details.append(
            f"{clock_text(plan['decision_recorded_at'])} 判定　{chosen}　板対象 {watch or 0}銘柄"
        )
    if plan.get("gate_at"):
        details.append(
            f"{clock_text(plan['gate_at'])} 板照合　通過 {plan['order_count']}件"
            f"　除外 {plan['gate_errors']}件"
        )
    if issue:
        details.append(issue)

    def show(label, message, *, warn=False):
        return dict(
            label=label, message=message, updated=updated, details="\n".join(details), warn=warn
        )

    if not (book / "journal.sqlite").is_file():
        return show("未登録", "ペーパー口座の初期設定を確認", warn=True)
    if plan.get("id") != KEY or not plan.get("paper_only") or plan.get("live_orders") is not False:
        return show("登録要確認", "専用口座と設定を確認", warn=True)
    if state == "operator_stop":
        return show("新規停止中", "停止設定を確認　保有分の確認は継続", warn=True)
    if plan.get("halt_active") or plan.get("reviews"):
        if plan.get("reviews"):
            reason = "未解決の記録 " + str(len(plan["reviews"])) + "件"
        elif plan.get("max_drawdown_pct", 0) > 12:
            reason = "最大ドローダウンが12%を超過"
        elif plan.get("slip_streak", 0) >= 10:
            reason = "滑りの連続超過"
        else:
            reason = issue or "口座の照合が必要"
        return show("新規停止中", reason, warn=True)
    if lock_probe(book / "writer.lock"):
        return show("口座処理中", "完了後に判定・精算の記録を更新")
    if state in {"needs_review", "error"} or not checked:
        return show("要確認", issue or "起動記録と口座を確認", warn=True)
    if datetime.fromisoformat(checked) > at:
        return show("時刻を確認", "口座の更新時刻が現在より先です", warn=True)
    if target < today:
        return show("更新遅れ", day + " の精算記録を確認　過去の新規買いは追加しません", warn=True)
    if lock_probe(book / "inputs/writer.lock"):
        return show("資料確認中", "決算・規制・JPX資料を照合中")
    if state in {"missed_preopen", "exits_only"} and (
        target > today or plan.get("decision_recorded_at") or hm < time(8, 15)
    ):
        return show("新規見送り", issue or "寄り前の判定を確認", warn=True)
    if target > today:
        if issue:
            return show("資料確認待ち", issue + "　" + day + " 朝に再確認", warn=True)
        label = (
            "開始待ち"
            if today < START
            else ("精算済み" if plan.get("last_mark") == today else "次回待ち")
        )
        return show(label, f"{day} 08:15 判定予定　{draft}")
    if state == "waiting_close_inputs":
        return show("精算待ち", issue or "確定日足の受信を確認", warn=hm >= time(22, 15))
    if not plan.get("decision_recorded_at"):
        if hm >= time(8, 45):
            return show("判定記録なし", "締切までの記録なし　新規買いなし", warn=True)
        if state == "waiting_for_inputs":
            return show("資料確認待ち", issue or "決算・規制の確認待ち", warn=True)
        if hm < time(8, 15):
            return show("朝の判定待ち", "08:15 判定予定　" + draft)
        return show("判定待ち", "朝の判定記録を確認中", warn=hm >= time(8, 35))
    if count is None or plan.get("decision_status") != "ready":
        return show("新規見送り", issue or "本日の判定が未確定", warn=True)
    if count and not plan.get("gate_at"):
        if hm >= time(9):
            return show("板照合なし", "寄り前の照合記録なし　新規買いなし", warn=True)
        if hm >= time(8, 50) and not lock_probe(
            project / "data/plan-forward/accounts/E/mufg/writer.lock"
        ):
            return show(
                "板取得要確認",
                f"候補 {count}件　08:55までにkabuステーションの接続を確認",
                warn=True,
            )
        return show(
            "板照合待ち",
            f"候補 {count}件　08:55 照合　kabuステーションの接続を確認",
            warn=hm >= time(8, 56),
        )
    if plan.get("gate_errors"):
        return show(
            "板照合で除外",
            f"通過 {plan['order_count']}件　除外 {plan['gate_errors']}件　約定は精算時に確認",
            warn=True,
        )
    if hm >= time(22, 15):
        return show("精算未確認", "日足と本日の精算記録を確認", warn=True)
    if hm >= time(15, 30):
        return show("精算待ち", "引け後に確定日足と約定記録を照合")
    if not count and not watch:
        return show("判定済・候補0", "新規候補・保有なし　板取得不要　引け後に精算")
    if watch and hm >= time(8, 50):
        worker = lock_probe(project / "data/plan-forward/accounts/E/mufg/writer.lock")
        if not worker:
            return show(
                "板取得要確認", f"対象 {watch}銘柄　共有取得の起動を確認できません", warn=True
            )
        details.append("共有の板取得処理が起動中。個別の受信・模擬約定は別途照合します。")
    return show(
        "板照合済み" if count else "保有確認中",
        f"新規候補 {count}件　板の対象 {watch}銘柄　約定は引け後に確認",
    )
