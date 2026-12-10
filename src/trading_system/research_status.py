"""State and operator guidance for the Rakuten research recorder."""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

JST = ZoneInfo("Asia/Tokyo")


def board_status(data):
    state = data.get("rakuten_board_state")
    targets = data.get("rakuten_board_targets", 0)
    samples = data.get("rakuten_board_samples", 0)
    if state in {"unavailable", "invalid_snapshot"}:
        return "楽天RSS板の取得を確認できません。楽天RSSの接続・板用Excelを確認してください。", True
    if targets > 0:
        if state != "read" or samples != targets:
            return (
                f"楽天RSS板の保存不足（今回 {samples}/{targets}銘柄）。"
                "板用Excelを確認してください。",
                True,
            )
        return (
            f"楽天RSS板の原本保存 {samples}/{targets}銘柄（気配の鮮度・約定条件は別途判定）。",
            False,
        )
    return "", False


def active_status(broker, data, now):
    detail = recorder_status(broker, data, now)
    saved = datetime.fromisoformat(data["updated_at"]).astimezone(JST)
    local = now.astimezone(JST)
    if broker != "panel" or not timedelta(0) <= local - saved <= timedelta(seconds=90):
        return detail
    board, issue = board_status(data)
    if issue:
        detail = detail.replace("準備完了・", "").replace("操作は不要です。", "")
        return board + " ／ " + detail
    return detail + (" ／ " + board if board else "")


def recorder_status(broker, data, now):
    state, reason = data["state"], data.get("reason")
    updated = datetime.fromisoformat(data["updated_at"])
    if updated.utcoffset() is None:
        raise ValueError("timestamp without time zone")
    saved = updated.astimezone(JST)
    local = now.astimezone(JST)
    if saved.date() != local.date() or saved > local:
        return "起動中・今回の状態を待っています。"
    if state == "panel_mismatch":
        return "銘柄の照合待ち。研究用Excelの銘柄・シートを確認してください。"
    if state == "clock_regression":
        return "読取時刻に不整合があります。PCの日時を確認してください。"
    if state in {"not_started", "stopped", "failed", "needs_review"}:
        return "終了処理中。保存結果をお待ちください。"
    if state == "starting":
        return "研究用Excelを準備中。開くまでお待ちください。"
    if state == "unavailable":
        if reason in {
            "panel",
            "sheet_count",
            "symbol",
            "header",
            "formula",
            "chart",
            "chart_header",
        }:
            return "研究用Excelの構成を照合できません。銘柄・見出し・取得用数式を確認してください。"
        if reason in {"excel_not_registered", "workbook_not_found"}:
            return "Excel待ち。研究用分足.xlsx が開いているか確認してください（自動再確認）。"
        return "Excelの読取待ち。処理中はそのままお待ちください（自動再確認）。"

    stamp = saved.strftime("%H:%M:%S")
    if state == "read" and broker == "panel":
        total = data.get("target_symbols", 31)
        if data.get("feed_stalled"):
            return (
                "楽天の配信停止を検知（気配・価格付き分足が5分以上更新されていません）。"
                "MARKET SPEED IIのログインとExcelのRSS接続を確認してください。"
            )
        if data.get("chart_issue"):
            return "板は保存中。分足の切替・読取を再試行しています。RSS接続を確認してください。"
        disconnected = data.get("connection_required_charts", 0)
        if disconnected:
            return (
                f"RSS接続待ち {disconnected}/{total}銘柄。MARKET SPEED IIのログインを確認し、"
                "Excelが「未接続」なら押してください。"
            )
        if (local - saved).total_seconds() > 90:
            return f"読取更新待ち（最終保存 {stamp}）。ExcelとRSSの接続を確認してください。"
        unresolved = data.get("unresolved_empty_minutes", 0)
        if unresolved and data.get("unresolved_today_empty_minutes", 0):
            today = data.get("unresolved_today_empty_minutes", 0)
            return (
                "分足の品質確認が必要（価格あり→空欄："
                f"本日{today}件／過去{unresolved - today}件）。"
                "原本保存・取得は継続中。無約定と扱わず、日足との照合が必要です。"
            )
        return panel_read_status(data, local, saved, total)

    return "起動中・今回の状態を待っています。"


def panel_read_status(data, local, saved, total):
    clock = local.time()
    preopen = clock < time(9)
    lunch = time(11, 30) <= clock < time(12, 30)
    regular = time(9) <= clock < time(11, 30) or time(12, 30) <= clock < time(15, 30)
    stamp = saved.strftime("%H:%M:%S")
    if data.get("index_issue"):
        return f"株価を保存中。指数の読取は自動再試行中（最終保存 {stamp}）。"
    n = data.get("current_day_chart_symbols")
    streaming = data.get("streaming_charts")
    if local.weekday() >= 5:
        return f"週末・直近分足を確認中（最終保存 {stamp}）。操作は不要です。"
    if preopen and streaming == total:
        return (
            f"準備完了・寄り付き待ち（RSS配信中 {total}/{total}、最終保存 {stamp}）。"
            "操作は不要です。"
        )
    if n is None:
        return f"Excel読取中（最終保存 {stamp}）。当日分足の確認を待っています。"
    if preopen:
        return f"寄り前・配信確認中（最終保存 {stamp}）。ExcelのRSS接続を確認してください。"
    if lunch or not regular:
        phase = "昼休み" if lunch else "引け後"
        return f"{phase}・当日分足 {n}/{total}銘柄（最終保存 {stamp}）。"
    if n == 0:
        if clock < time(9, 5):
            return f"寄り付き・当日分足待ち（最終保存 {stamp}）。初回配信を待っています。"
        return f"当日分足 0/{total}銘柄（最終保存 {stamp}）。取引日ならRSS接続を確認してください。"
    latest = data.get("latest_chart_at")
    bar = datetime.fromisoformat(latest).astimezone(JST) if latest else None
    if bar and (local - bar).total_seconds() > 300 and not time(12, 30) <= clock < time(12, 35):
        return f"分足の更新待ち（最新足 {bar:%H:%M}、保存 {stamp}）。RSS接続を確認してください。"
    return f"当日分足受信中 {n}/{total}銘柄（最終保存 {stamp}）。自動取得中です。"


def terminal_guidance(state, reason):
    if reason == "health_restart":
        return "定時確認による再起動待ちです。自動で取得を再確認します。"
    if reason == "capture_database_busy":
        return "保存DBが使用中です。外部操作を終え、取得を再開してください。"
    if reason == "market_closed":
        return "東証休場日のため、研究データの取得はお休みです。"
    if reason == "capture_calendar_unavailable":
        return "営業日を確認できません。保存済みの取引カレンダーを確認してください。"
    if reason == "daily_panel_missing":
        return "本日用の候補がありません。前営業日の日足と候補の保存結果を確認してください。"
    if reason == "stop_or_cutoff":
        return "開始前に停止または受付終了。次の取得時間に開始してください。"
    if reason == "collector_already_active":
        return "別の取得が実行中です。終了後に「プログラム開始」を押してください。"
    if reason == "daytime_1600":
        return "16時終了・保存完了。操作は不要です。"
    if state == "stopped" and reason == "one_pass_complete":
        return "一括取得・保存完了。操作は不要です。"
    if reason in {"manual_stop", "stop_requested", "prompt_cancelled"}:
        return "停止。再開するには「プログラム開始」を押してください。"
    if reason == "outside_start_hours":
        return "開始時間外。日中の研究取得は6:00からです。"
    if state == "failed":
        return "異常終了。Excel・RSS接続・保存先を確認して再開してください。"
    if state == "needs_review":
        return "取得が未完了です。Excel・RSS接続・保存先を確認して再開してください。"
    return None
