"""Opt-in Windows per-user notifications. Only fixed health labels leave the PC."""

import ctypes
import json
import math
import os
import re
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from trading_system.storage.store import atomic_write

HOOK = re.compile(r"https://discord\.com/api/webhooks/[0-9]{15,22}/[A-Za-z0-9._-]{40,180}")
LABELS = {
    "gui": "ツール本体の稼働を確認できません",
    "panel": "楽天RSSの取得異常。ログインとExcelのRSS接続を確認",
    "paper": "ペーパー判定または対象の板が未確認。V1の売買準備状況を確認",
    "kabu_panel": "カブコムの板更新を確認できません",
    "kabu_input": "カブコムのAPIパスワード入力を確認",
    "kabu_auth": "カブコムのログイン・API認証を確認",
    "monitor": "定時点検を完了できません",
    "dhcp": "WindowsでIPアドレスの更新拒否を検出",
    "station": "kabuステーションの通信切断を検出",
}
NAMES = {
    "panel": "楽天RSS",
    "paper": "ペーパー判定・対象の板",
    "kabu_panel": "カブコムの板取得",
    "gui": "ツール本体",
    "monitor": "定時点検",
    "station": "kabuステーションの通信",
}


class Blob(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def protect(data, *, decrypt=False):
    # Current user DPAPI, no machine-wide access or fallback to cleartext.
    buffer = ctypes.create_string_buffer(data)
    src = Blob(len(data), ctypes.addressof(buffer))
    out = Blob()
    crypt = ctypes.windll.crypt32
    call = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    if not call(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(out)):
        raise OSError("credential_unavailable")
    try:
        return ctypes.string_at(out.data, out.length)
    finally:
        ctypes.memset(out.data, 0, out.length)
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(out.data))


def path():
    return Path(os.environ["LOCALAPPDATA"]) / "JPX-V1" / "intraday-discord.dpapi"


def send(url, text, *, transport=None):
    if not HOOK.fullmatch(url):
        return "invalid_destination", 0
    try:
        with httpx.Client(
            timeout=5, trust_env=False, follow_redirects=False, transport=transport
        ) as c:
            response = c.post(
                url,
                params={"wait": "true"},
                json={"content": text, "allowed_mentions": {"parse": []}},
            )
        if response.status_code == 429:
            delay = float(response.headers.get("Retry-After") or response.json()["retry_after"])
            return "rate_limited", max(1, math.ceil(delay))
        if response.status_code == 200:
            return "sent", 0
    except (httpx.HTTPError, OSError, ValueError, TypeError, KeyError, OverflowError):
        pass
    return "send_failed", 0


def dhcp_events(start, end):
    """Query timestamps only. Do not store SSID, IP, MAC or event text."""
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    code = (
        "$ErrorActionPreference='Stop'; "
        "$f=@{LogName='Microsoft-Windows-Dhcp-Client/Admin';Id=1002;"
        f"StartTime=[datetime]'{start:%Y-%m-%dT%H:%M:%S}';"
        f"EndTime=[datetime]'{end:%Y-%m-%dT%H:%M:%S}'}}; "
        "try{Get-WinEvent -FilterHashtable $f|ForEach-Object{$_.TimeCreated.ToString('HH:mm:ss')}}"
        "catch {if ($_.FullyQualifiedErrorId -notlike 'NoMatchingEventsFound*') {exit 1}}; exit 0"
    )
    result = subprocess.run(
        [str(shell), "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", code],
        capture_output=True,
        timeout=8,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return sorted(
        x for x in result.stdout.decode("ascii").splitlines() if re.fullmatch(r"\d\d:\d\d:\d\d", x)
    )


def station_events(start, end, previous, *, folder=None):
    """Collapse per-channel reconnects. Return only times and fixed categories."""
    if folder is None:
        folder = Path(os.environ["APPDATA"]) / "KabuS/Log"
    log = folder / f"NetLib.Server.{end:%Y%m%d}.log"
    affected = set(previous)
    transitions = []
    pattern = re.compile(
        r"^(\d\d:\d\d:\d\d\.\d{1,6}),[EI],[^,]*,\d+\s+"
        r"(切断検知|接続完了|予期せぬエラー):(CL|FF|DD|Distributor)\("
    )
    with log.open("r", encoding="cp932", errors="replace") as stream:
        for line in stream:
            found = pattern.match(line)
            if not found:
                continue
            t, kind, channel = found.groups()
            at = datetime.fromisoformat(f"{end.date()}T{t}").replace(tzinfo=end.tzinfo)
            if not start < at <= end:
                continue
            if kind == "接続完了":
                if channel in affected:
                    affected.remove(channel)
                    if not affected:
                        transitions.append([t[:8], "recovered", "station"])
            else:
                if not affected:
                    transitions.append([t[:8], "problem", "station"])
                affected.add(channel)
    return transitions, sorted(affected)


def classify(snapshot):
    issues = {}
    for key, item in snapshot["components"].items():
        if (
            key not in NAMES
            or item.get("manual_stop")
            or item.get("issues") == ["station_preparing"]
        ):
            continue
        if any(s.startswith(key + ":") for s in snapshot["issues"]) or item.get("issues"):
            label = key
            if key == "kabu_panel":
                if item.get("state") == "prompt" or item.get("reason") in (
                    "credential_not_entered",
                    "credential_deadline",
                    "prompt_closed",
                ):
                    label = "kabu_input"
                elif item.get("state") in ("waiting_for_station", "authenticating") or (
                    str(item.get("reason")).startswith(
                        ("token_", "read_api", "read_http", "invalid_")
                    )
                ):
                    label = "kabu_auth"
            issues[key] = label
        else:
            issues[key] = None
    return issues


def changes(report, previous):
    if "after" not in report:
        if not previous.get("monitor"):
            return {**previous, "monitor": "monitor"}, [("problem", "monitor")]
        return previous, []
    before = classify(report["before"])
    after = classify(report["after"])
    after["monitor"] = None
    current = previous.copy()
    events = []
    for key, status in after.items():
        if status:
            if status != current.get(key):
                events.append(("problem", status))
            current[key] = status
        elif current.pop(key, None) or before.get(key):
            events.append(("recovered" if previous.get(key) else "transient", key))
    return current, events


def render(events):
    lines = ["【個別株V1】稼働監視（日本時間）"]
    for at, kind, label in events:
        if not re.fullmatch(r"\d\d:\d\d:\d\d", at):
            raise ValueError("invalid_time")
        if kind == "problem":
            lines.append(f"{at}　要確認　{LABELS[label]}")
        elif kind in ("remind", "urgent"):
            level = "寄付前・至急確認" if kind == "urgent" else "未解消・再確認"
            lines.append(f"{at}　{level}　{LABELS[label]}")
        elif kind in ("recovered", "transient"):
            action = "復旧" if kind == "recovered" else "異常検知後に復旧"
            lines.append(f"{at}　{action}　{NAMES[label]}")
    return "\n".join(lines)


def process(root, report, prior, *, network=dhcp_events, deliver=send, station=station_events):
    today = report["next"]["date"]
    end = datetime.fromisoformat(report["finished_at"])
    start = end.replace(hour=7, minute=30, second=0, microsecond=0)
    if prior.get("date") == today and prior.get("checked_at"):
        start = max(start, datetime.fromisoformat(prior["checked_at"]))
    try:
        times = network(start, end)
    except (subprocess.SubprocessError, OSError, KeyError, ValueError):
        times = None
    receipt = {
        "dhcp_rejections": times,
        "network_check": "unavailable" if times is None else "checked",
    }
    state_file = root / "alerts" / (today + ".json")
    state = json.loads(state_file.read_bytes()) if state_file.exists() else {}
    current, events = changes(report, state.get("open", {}))
    if report.get("schedule", {}).get("slot") == "07:30":
        # The first probe may intentionally precede process startup.
        events = [event for event in events if event[0] != "transient"]
    clock = end.strftime("%H:%M:%S")
    pending = state.get("pending", [])
    slot = report.get("schedule", {}).get("slot")
    notified = state.get("reminder_slots", [])
    if slot in {"08:45", "08:55"} and slot not in notified:
        active = classify(report.get("after", {"components": {}, "issues": []}))
        if "after" not in report:
            active = {"monitor": "monitor"}
        for key, label in active.items():
            if label and label == current.get(key) and ("problem", label) not in events:
                events.append(("urgent" if slot == "08:55" else "remind", label))
        if slot == "08:55":
            events = [("urgent" if kind == "problem" else kind, key) for kind, key in events]
        state["reminder_slots"] = notified + [slot]
    pending.extend([clock, kind, key] for kind, key in events)
    if times and times[-1] != state.get("last_dhcp"):
        pending.append([times[-1], "problem", "dhcp"])
        state["last_dhcp"] = times[-1]
    if "kabu_panel" in report.get("after", {}).get("components", {}):
        try:
            transitions, affected = station(start, end, state.get("disconnected", []))
            pending.extend(transitions)
            state["disconnected"] = affected
            receipt["station_events"] = transitions
        except (OSError, KeyError, ValueError):
            receipt["station_events"] = None
    state.update(open=current, pending=pending, checked_at=end.isoformat())
    if not path().is_file():
        state.update(pending=[], open={}, state="disabled")
    elif not pending:
        state["state"] = "idle"
    elif state.get("retry_at") and end < datetime.fromisoformat(state["retry_at"]):
        state["state"] = "waiting_retry"
    else:
        try:
            url = protect(path().read_bytes(), decrypt=True).decode("ascii")
            status, delay = deliver(url, render(pending[:20]))
        except Exception:
            status, delay = "notification_failed", 0
        if status == "sent":
            del pending[:20]
        state.update(state=status, retry_at=(end + timedelta(seconds=delay)).isoformat())
    atomic_write(state_file, json.dumps(state).encode())
    return dict(receipt, state=state["state"], pending=len(pending))


def configure():
    import tkinter as tk
    from tkinter import messagebox, ttk

    from trading_system.tk_startup import create_window

    window = create_window(tk)
    window.title("個別株 V1　Discord 稼働通知")
    window.resizable(False, False)
    frame = ttk.Frame(window, padding=22)
    frame.pack()
    ttk.Label(frame, text="Discordの通知先を設定", font=("Yu Gothic UI", 15, "bold")).pack(
        anchor="w"
    )
    ttk.Label(
        frame,
        text="サーバー設定 → 連携サービス → ウェブフック でURLをコピーしてください。\n"
        "有効にすると、異常・復旧の種類と時刻をこのチャンネルに送ります。\n"
        "銘柄・口座・残高・ログは送りません。URLはこのWindowsユーザー用に暗号化します。",
        justify="left",
    ).pack(pady=12, anchor="w")
    ttk.Label(frame, text="Webhook URL").pack(anchor="w")
    entry = ttk.Entry(frame, show="●", width=62)
    entry.pack(fill="x", pady=6)
    status = tk.StringVar(value="設定済み" if path().is_file() else "未設定・通知オフ")
    ttk.Label(frame, textvariable=status).pack(anchor="w", pady=6)
    buttons = ttk.Frame(frame)
    buttons.pack(fill="x", pady=4)

    def enable():
        url = entry.get().strip()
        if not HOOK.fullmatch(url):
            status.set("discord.com のWebhook URLを確認してください。")
            return
        try:
            encrypted = protect(url.encode("ascii"))
            atomic_write(path(), encrypted)
        except OSError:
            status.set("暗号化または保存に失敗しました。")
            return
        entry.delete(0, "end")
        status.set("通知オン・保存しました。テスト送信は右のボタンから行えます。")

    def disable():
        if messagebox.askyesno("通知を解除", "通知を停止して、このPCの登録を削除しますか？"):
            path().unlink(missing_ok=True)
            status.set("通知オフ・登録を削除しました。")

    def test():
        if entry.get() or not path().exists():
            status.set("先に送信先を保存してください。")
            return
        try:
            url = protect(path().read_bytes(), decrypt=True).decode("ascii")
            ok = send(url, "【個別株V1】Discord稼働通知の接続テストです。")[0] == "sent"
        except (ValueError, OSError):
            ok = False
        status.set(
            "テスト通知を送信しました。" if ok else "テスト失敗。登録先と通信を確認してください。"
        )

    for label, cmd in (
        ("保存して有効化", enable),
        ("テスト送信", test),
        ("通知を解除", disable),
        ("閉じる", window.destroy),
    ):
        ttk.Button(buttons, text=label, command=cmd).pack(side="left", padx=4)
    window.mainloop()


if __name__ == "__main__":
    configure()
