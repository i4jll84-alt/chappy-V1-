"""Local desktop monitor for booked paper holdings and live Rakuten RSS prices."""

import json
import os
import queue
import sqlite3
import subprocess
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from time import monotonic
from tkinter import ttk

from trading_system.paper_market import (
    CODE,
    JST,
    PERIOD_MINUTES,
    Books,
    account_totals,
    board_quotes,
    candles,
    entry_status,
    latest_quote,
    price_status,
    rss_quotes,
    session_fills,
    sor_quotes,
    valuation,
)
from trading_system.plan_dashboard import share_price
from trading_system.plan_e_accounts import IDS
from trading_system.plan_performance import PROFIT_COLOURS, profit_display, profit_tag, signed
from trading_system.research import plan_e_sor

PROJECT = Path(__file__).resolve().parents[2]


class ExcelFeed:
    """One outstanding read, allowing ledger and board updates when Excel is busy."""

    def __init__(self, project):
        self.project = project
        self.process = None
        self.answers = queue.Queue()
        self.pending = None
        self.sent = 0
        self.last = (None, {})

    def open(self):
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        self.process = subprocess.Popen(
            [
                str(shell),
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(self.project / "scripts/read_paper_market.ps1"),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.answers = queue.Queue()

        def receive(pipe, answers):
            with pipe:
                for line in pipe:
                    answers.put(line)

        threading.Thread(
            target=receive, args=(self.process.stdout, self.answers), daemon=True
        ).start()

    def close(self):
        if self.process:
            try:
                self.process.stdin.close()  # EOF closes only our unsaved workbook.
            except OSError:
                pass
            self.process = None
        self.pending = None
        self.last = (None, {})

    def sample(self, codes, selection):
        if not codes:
            self.close()
            return None, {}
        try:
            if self.process and self.process.poll() is not None:
                self.close()
            if self.process is None:
                self.open()
            if self.pending is not None:
                try:
                    data = json.loads(self.answers.get_nowait())
                except queue.Empty:
                    if monotonic() - self.sent > 12:
                        return None, {"state": "busy"}
                    return self.last
                self.last = self.pending, data
                self.pending = None
            code, period = selection
            request = {"codes": codes, "code": code if code in codes else "", "period": period}
            self.process.stdin.write((json.dumps(request) + "\n").encode("ascii"))
            self.process.stdin.flush()
            self.pending = (request["code"], period)
            self.sent = monotonic()
            return self.last
        except (OSError, ValueError):
            self.close()
            return None, {"state": "excel_wait"}


class MonitorWorker(threading.Thread):
    def __init__(self, project):
        super().__init__(daemon=True)
        self.project = project
        self.books = Books(project)
        self.feed = ExcelFeed(project)
        self.output = queue.Queue()
        self.selection = ("", "5M")
        self.wake = threading.Event()
        self.done = threading.Event()

    def stop(self):
        self.done.set()
        self.wake.set()

    def run(self):
        try:
            while not self.done.is_set():
                self.wake.clear()
                try:
                    rows, states, issue = self.books.load(datetime.now(JST))
                    codes = sorted({r["code"] for r in rows if CODE.fullmatch(r["code"])})
                    selected, payload = self.feed.sample(codes, self.selection)
                    now = datetime.now(JST)
                    try:
                        board = board_quotes(self.project, codes, now)
                    except sqlite3.Error:
                        board = {}
                        issue += " 楽天RSSの保存データを読めません。"
                    rss = rss_quotes(payload.get("quotes", {}), now)
                    sor_codes = {
                        r["code"]
                        for r in rows
                        if (r["plan"] in IDS or r["plan"] == "A_R4_M2")
                        and CODE.fullmatch(r["code"])
                        and plan_e_sor.active(now.date().isoformat())
                    }
                    try:
                        mufg = sor_quotes(self.project, sor_codes, now)
                    except sqlite3.Error:
                        mufg = {}
                        issue += " 三菱UFJの保存データを読めません。"
                    prices = {
                        r["code"]: latest_quote(r, mufg)
                        if r["code"] in sor_codes
                        else latest_quote(r, rss, board)
                        for r in rows
                    }
                    bars = candles(payload.get("bars", []), selected[1], now) if selected else []
                    names = self.books.labels
                    self.output.put(
                        dict(
                            rows=[dict(row, plan=names[row["plan"]]) for row in rows],
                            states={names[k]: v for k, v in states.items()},
                            fills={
                                names[k]: session_fills(self.project, k, day, now)
                                for k, (_, day) in states.items()
                            },
                            issue=issue,
                            prices=prices,
                            selected=selected,
                            bars=bars,
                            now=now,
                            feed=payload.get("state"),
                            subscribed=len(rss),
                        )
                    )
                except Exception as exc:
                    self.output.put(
                        {"error": f"保有台帳を読み込めません（{type(exc).__name__}）。"}
                    )
                self.wake.wait(3)
        finally:
            self.feed.close()


def chart(canvas, bars, period, entry):
    canvas.delete("all")
    width, height = canvas.winfo_width(), canvas.winfo_height()
    left, top, right, bottom = 66, 18, width - 23, height - 28
    if right <= left or bottom <= top:
        return []
    if not bars:
        canvas.create_text(width / 2, height / 2, text="チャートの配信待ち", fill="#526578")
        return []
    values = [float(v) for row in bars for v in row[1:]]
    if entry:
        values.append(float(entry))
    low, high = min(values), max(values)
    pad = max((high - low) * 0.08, high * 0.001)
    low, high = low - pad, high + pad

    def y(v):
        return top + (high - float(v)) / (high - low) * (bottom - top)

    interval = PERIOD_MINUTES[period]
    spacing = (right - left) / (390 // interval + 1)

    def x(stamp):
        offset = (stamp.hour * 60 + stamp.minute - 540) / interval
        return left + (offset + 0.5) * spacing

    day = bars[0][0]
    a, b = x(day.replace(hour=11, minute=30)), x(day.replace(hour=12, minute=30))
    canvas.create_rectangle(a, top, b, bottom, width=0, fill="#f0f3f5")
    ticks = [
        (x(day.replace(hour=h, minute=m)), f"{h:02}:{m:02}")
        for h, m in ((9, 0), (10, 0), (11, 30), (12, 30), (14, 0), (15, 30))
    ]
    for point, label in ticks:
        canvas.create_text(point, bottom + 13, text=label, fill="#526578")
    for i in range(5):
        value = low + (high - low) * i / 4
        line = y(value)
        canvas.create_line(left, line, right, line, fill="#e1e7eb")
        canvas.create_text(
            left - 6, line, anchor="e", text=f"{value:,.2f}".rstrip("0").rstrip("."), fill="#526578"
        )
    points = []
    half = min(8, max(0.45, spacing * 0.32))
    for bar in bars:
        at, o, h, lo, c = bar
        pos = x(at)
        colour = "#ba3435" if c > o else "#245b91" if c < o else "#536373"
        canvas.create_line(pos, y(h), pos, y(lo), fill=colour)
        body_top, body_bottom = sorted((y(o), y(c)))
        canvas.create_rectangle(
            pos - half,
            body_top,
            pos + half,
            max(body_top + 1, body_bottom),
            outline=colour,
            fill=colour,
        )
        points.append((pos, bar))
    if entry:
        level = y(entry)
        canvas.create_line(left, level, right, level, fill="#9a5b00", dash=(5, 3))
        canvas.create_text(
            right - 3, level, anchor="se", text="取得 " + share_price(entry), fill="#805000"
        )
    return points


class Monitor:
    def __init__(self, window, project):
        self.window = window
        window.title("ペーパー口座 ｜ 日中の保有モニター")
        window.geometry("1180x800")
        window.minsize(790, 580)
        window.option_add("*Font", ("Yu Gothic UI", 10))
        self.data = {}
        self.rows = {}
        self.points = []
        self.source_descending = None
        self.fill_values = None
        self.worker = MonitorWorker(project)
        self.account = tk.StringVar(value="全口座")
        self.period = tk.StringVar(value="5M")
        self.status = tk.StringVar(value="保有台帳を読み込み中…")
        self.counts = tk.StringVar()
        self.balance = tk.StringVar()
        self.title = tk.StringVar(value="保有銘柄を選択")
        self.detail = tk.StringVar()
        page = ttk.Frame(window, padding=(16, 10))
        page.pack(expand=True, fill="both")
        ttk.Label(page, text="日中の保有モニター", font=("Yu Gothic UI", 17, "bold")).pack(
            anchor="w"
        )
        ttk.Label(page, textvariable=self.status, wraplength=1050).pack(anchor="w")
        controls = ttk.Frame(page)
        controls.pack(fill="x", pady=(6, 2))
        ttk.Label(controls, text="口座").pack(side="left")
        self.filter = ttk.Combobox(controls, width=22, state="readonly", textvariable=self.account)
        self.filter.pack(side="left", padx=6)
        self.filter.bind("<<ComboboxSelected>>", lambda _: self.render())
        self.sort_button = ttk.Button(
            controls, text="価格の種類・状態 ↕", takefocus=True, command=self.sort_source
        )
        self.sort_button.pack(side="right")
        self.sort_button.bind("<Up>", lambda _: self.sort_source(False))
        self.sort_button.bind("<Down>", lambda _: self.sort_source(True))
        ttk.Label(controls, textvariable=self.counts).pack(side="left", padx=4)
        ttk.Label(page, textvariable=self.balance, wraplength=1040).pack(anchor="w")
        ttk.Label(
            page,
            text="記帳済みの株数で試算。場中の未記帳売買・権利処理は含みません。"
            " 含み損益は購入費用込み、売却費用控除前です。",
        ).pack(anchor="w", pady=(0, 4))
        panes = ttk.Panedwindow(page, orient="vertical")
        panes.pack(fill="both", expand=True)
        tabs = ttk.Notebook(panes)
        panes.add(tabs, weight=1)
        grid = ttk.Frame(tabs)
        tabs.add(grid, text="保有一覧")
        fills_tab = ttk.Frame(tabs)
        tabs.add(fills_tab, text="直近の約定明細")
        self.fill_note = tk.StringVar(master=window)
        ttk.Label(fills_tab, textvariable=self.fill_note, wraplength=1050).pack(anchor="w")
        self.fills = ttk.Treeview(
            fills_tab,
            columns=("plan", "day", "code", "side", "qty", "price"),
            show="headings",
            height=6,
        )
        for col, label in zip(
            self.fills["columns"],
            ("口座", "台帳の約定日", "コード", "ペーパー約定", "約定株数", "約定単価（円）"),
            strict=True,
        ):
            self.fills.heading(col, text=label)
            self.fills.column(
                col,
                width=155 if col == "plan" else 100,
                minwidth=55,
                anchor="e" if col in {"qty", "price"} else "w",
            )
        fill_scroll = ttk.Scrollbar(fills_tab, orient="vertical", command=self.fills.yview)
        self.fills.configure(yscrollcommand=fill_scroll.set)
        fill_scroll.pack(side="right", fill="y")
        self.fills.pack(side="left", fill="both", expand=True)
        cols = (
            ("plan", "口座", 155),
            ("code", "コード", 58),
            ("name", "銘柄名", 126),
            ("fill", "ペーパー約定", 119),
            ("qty", "株数", 63),
            ("entry", "取得単価", 85),
            ("price", "現在値", 85),
            ("diff", "差額/株", 81),
            ("net", "含み損益・率", 165),
            ("time", "株価日時 JST", 144),
            ("source", "価格の種類・状態", 185),
            ("book", "台帳基準日", 101),
        )
        self.table = ttk.Treeview(
            grid, columns=[k for k, _, _ in cols], show="headings", selectmode="browse", height=9
        )
        for key, label, size in cols:
            self.table.heading(key, text=label)
            self.table.column(
                key,
                width=size,
                stretch=False,
                anchor="e" if key in {"qty", "entry", "price", "diff", "net"} else "w",
            )
        self.table.heading("source", text="価格の種類・状態 ↕", command=self.sort_source)
        for tag, colour in PROFIT_COLOURS.items():
            self.table.tag_configure(tag, foreground=colour)
        vbar = ttk.Scrollbar(grid, orient="vertical", command=self.table.yview)
        hbar = ttk.Scrollbar(grid, orient="horizontal", command=self.table.xview)
        self.table.configure(yscrollcommand=vbar.set, xscrollcommand=hbar.set)
        grid.columnconfigure(0, weight=1)
        grid.rowconfigure(0, weight=1)
        self.table.grid(row=0, column=0, sticky="nsew")
        vbar.grid(row=0, column=1, sticky="ns")
        hbar.grid(row=1, column=0, sticky="ew")
        self.table.bind("<<TreeviewSelect>>", lambda _: self.select())
        lower = ttk.Frame(panes, padding=(0, 8, 0, 0))
        panes.add(lower, weight=1)
        toolbar = ttk.Frame(lower)
        toolbar.pack(fill="x")
        ttk.Label(toolbar, textvariable=self.title, font=("Yu Gothic UI", 12, "bold")).pack(
            side="left"
        )
        for value, label in (("15M", "15分足"), ("5M", "5分足")):
            ttk.Radiobutton(
                toolbar, text=label, value=value, variable=self.period, command=self.select
            ).pack(side="right")
        self.canvas = tk.Canvas(lower, height=205, background="white", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True, pady=4)
        self.canvas.bind("<Configure>", lambda _: self.draw())
        self.canvas.bind("<Motion>", self.hover)
        ttk.Label(lower, textvariable=self.detail).pack(anchor="w")
        window.bind(
            "<Destroy>", lambda e: self.worker.stop() if e.widget == window else None, add=True
        )
        self.worker.start()
        window.protocol("WM_DELETE_WINDOW", self.close)
        self.timer = window.after(100, self.poll)

    def close(self):
        self.worker.stop()
        self.window.after_cancel(self.timer)
        self.window.destroy()

    def poll(self):
        update = None
        while True:
            try:
                update = self.worker.output.get_nowait()
            except queue.Empty:
                break
        if update is not None:
            self.data = update
            self.render()
        self.timer = self.window.after(180, self.poll)

    def sort_source(self, descending=None):
        self.source_descending = (
            (self.source_descending is False) if descending is None else descending
        )
        label = "価格の種類・状態 " + ("▼" if self.source_descending else "▲")
        self.table.heading("source", text=label)
        self.sort_button.configure(text=label)
        self.order_rows()
        return "break"

    def order_rows(self):
        if self.source_descending is None:
            return
        ordered = sorted(
            self.rows, key=lambda iid: self.table.set(iid, "source"), reverse=self.source_descending
        )
        if tuple(ordered) != self.table.get_children():
            self.table.set_children("", *ordered)

    def render_fills(self, data, pick):
        lines, notes = [], []
        for plan, (_, day) in data.get("states", {}).items():
            if pick not in ("全口座", plan):
                continue
            fills = data.get("fills", {}).get(plan)
            label = "記録未確認" if fills is None else f"{len(fills)}件"
            notes.append(f"{plan}（{day or '基準日未確認'}）{label}")
            for code, side, qty, price in fills or ():
                lines.append((plan, day, code, side, share_price(qty), share_price(price)))
        self.fill_note.set("　".join(notes))
        if lines != self.fill_values:
            self.fills.delete(*self.fills.get_children())
            for values in lines:
                self.fills.insert("", "end", values=values)
            self.fill_values = lines

    def render(self):
        d = self.data
        if not d:
            return
        if "error" in d:
            self.status.set(d["error"])
            self.counts.set("")
            self.balance.set("")
            self.render_fills({}, "全口座")
            self.rows = {}
            self.table.delete(*self.table.get_children())
            self.select()
            return
        accounts = ["全口座", *d["states"]]
        self.filter.configure(values=accounts)
        if self.account.get() not in accounts:
            self.account.set(accounts[0])
        pick = self.account.get()
        self.render_fills(d, pick)
        states = [
            f"{k}  {n if n is not None else '未確認'}{'銘柄' if n is not None else ''}"
            for k, (n, _) in d["states"].items()
        ]
        self.counts.set("　　 ".join(states))
        now = d["now"]
        totals = account_totals(d["states"], d["rows"], d["prices"], now)
        items = []
        for key, (net, pct, covered) in totals.items():
            if pick not in ("全口座", key):
                continue
            count, _ = d["states"][key]
            label = profit_display(net, pct) if pct is not None else "0円" if net == 0 else "—"
            items.append(f"{key} {label}" + (f"〔{covered}/{count}銘柄〕" if count else ""))
        self.balance.set("当日価格での含み損益　" + "　　".join(items))
        feed = {
            "read": f"楽天RSS {d['subscribed']}銘柄受信" if d["subscribed"] else "楽天RSS 配信待ち",
            "excel_wait": "楽天RSS待ち（ExcelのRSS接続を確認）",
            "busy": "Excel応答待ち",
        }.get(d["feed"], "楽天RSS 接続待ち")
        self.status.set(f"{now:%H:%M:%S} JST 確認　｜　{feed}　｜　約3秒ごとに更新　{d['issue']}")
        self.rows = {
            r["plan"] + "/" + r["code"]: r for r in d["rows"] if pick in ("全口座", r["plan"])
        }
        for iid in self.table.get_children():
            if iid not in self.rows:
                self.table.delete(iid)
        for iid, r in self.rows.items():
            q = d["prices"].get(r["code"])
            diff, net, pct = valuation(r, q)
            label = price_status(q, now)
            if q and q.source != label:
                label = q.source + "・" + label
            values = (
                r["plan"],
                r["code"][:4],
                r["name"],
                entry_status(r, now),
                share_price(r["shares"]),
                share_price(r["entry_price"]),
                share_price(q.price) if q else "—",
                signed(diff, 3, trim=True) if diff is not None else "—",
                profit_display(net, pct),
                q.at.strftime("%m/%d %H:%M:%S") if q else "—",
                label,
                r["holding_date"] or "—",
            )
            args = dict(values=values, tags=(profit_tag(net),))
            if self.table.exists(iid):
                self.table.item(iid, **args)
            else:
                self.table.insert("", "end", iid=iid, **args)
        self.order_rows()
        if self.rows and not self.table.selection():
            first = self.table.get_children()[0]
            self.table.selection_set(first)
            self.table.focus(first)
        self.select()

    def select(self):
        selected = self.table.selection()
        row = self.rows.get(selected[0]) if selected else None
        wanted = (row["code"] if row else "", self.period.get())
        if self.worker.selection != wanted:
            self.worker.selection = wanted
            self.worker.wake.set()
        if row:
            action = "（分割・併合あり）" if "分割・併合" in row["note"] else ""
            self.title.set(f"{row['plan']}　{row['code'][:4]}　{row['name']}{action}")
        else:
            states = self.data.get("states", {})
            count, day = states.get(self.account.get(), (None, None))
            if (
                self.account.get() == "全口座"
                and states
                and all(n == 0 for n, _ in states.values())
            ):
                title = "全口座に記帳済みの保有銘柄はありません"
            elif count == 0:
                title = f"保有なし（台帳 {day or '基準日未確認'}）"
            else:
                title = "保有明細なし・台帳をご確認ください"
            self.title.set(title)
        self.draw()

    def draw(self):
        selected = self.table.selection()
        row = self.rows.get(selected[0]) if selected else None
        period = self.period.get()
        bars = (
            self.data.get("bars", [])
            if row and self.data.get("selected") == (row["code"], period)
            else []
        )
        entry = row["entry_price"] if row and "分割・併合" not in row["note"] else None
        self.points = chart(self.canvas, bars, period, entry)
        if not row:
            self.canvas.delete("all")
        if not bars:
            self.detail.set("楽天RSSのチャート配信待ち" if row else "")
            return
        self.describe(bars[-1])

    def describe(self, bar):
        at, o, h, low, c = bar
        stamp = at.strftime("%Y/%m/%d %H:%M")
        self.detail.set(
            f"楽天RSS　{stamp}　 始 {share_price(o)}　高 {share_price(h)}　"
            f"安 {share_price(low)}　終 {share_price(c)} 円　（最新足は更新中の場合があります）"
        )

    def hover(self, event):
        if self.points:
            _, bar = min(self.points, key=lambda p: abs(p[0] - event.x))
            self.describe(bar)


def main():
    from trading_system.tk_startup import create_window

    window = create_window(tk)
    Monitor(window, PROJECT)
    window.mainloop()


if __name__ == "__main__":
    main()
