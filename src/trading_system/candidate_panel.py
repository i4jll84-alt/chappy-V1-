"""Presentation only. The task publishes a small comparison for this tab."""

import tkinter as tk
from datetime import datetime, time
from tkinter import ttk

from trading_system import desktop_style as ui
from trading_system.candidate_preview import JST, LABELS, read, root


def format_order(item):
    if not item:
        return "—"
    price = f"{item['price']:,.2f}".rstrip("0").rstrip(".")
    qty = "未定" if item["qty"] is None else f"{item['qty']:,}株"
    return price + "円 / " + qty


def current(doc, at):
    if not doc:
        return False
    stamp = datetime.fromisoformat(doc["checked_at"]).astimezone(JST)
    day = at.astimezone(JST)
    return (
        stamp <= day
        and doc["signal"] <= str(day.date()) <= doc["target"]
        and doc["signal"] < doc["target"]
        and (str(day.date()) != doc["target"] or day.time() < time(16, 30))
    )


class CandidatePanel:
    def __init__(self, notebook, project):
        self.project = project
        self.path = root(project)
        self.tab = ttk.Frame(notebook, style="Desk.TFrame", padding=(16, 12))
        notebook.add(self.tab, text="明日の売買候補")
        self.title = tk.StringVar(master=self.tab)
        self.sub = tk.StringVar(master=self.tab)
        self.message = tk.StringVar(master=self.tab)
        self.detail = tk.StringVar(master=self.tab)
        self.choice = tk.StringVar(master=self.tab, value="全口座")
        bar = ttk.Frame(self.tab, style="Desk.TFrame")
        bar.pack(fill="x")
        ttk.Label(bar, textvariable=self.title, style="Desk.TLabel", font=ui.TITLE).pack(
            side="left"
        )
        tk.Label(
            bar,
            text="ペーパー取引　買い候補",
            bg=ui.TINT,
            fg=ui.TEAL,
            font=ui.SMALL,
            padx=10,
            pady=4,
        ).pack(side="right")
        ttk.Label(self.tab, textvariable=self.sub, style="Sub.Desk.TLabel", wraplength=740).pack(
            anchor="w", pady=(4, 10)
        )
        self.summary = self.table(
            [
                ("口座", 143),
                ("引け速報", 100),
                ("夜間更新", 100),
                ("朝の判定", 133),
                ("確認事項", 408),
            ],
            6,
        )
        self.summary.bind("<<TreeviewSelect>>", self.select_plan)
        self.tip = tk.Label(
            self.tab,
            textvariable=self.message,
            font=ui.SMALL,
            bg=ui.CREAM,
            fg=ui.WARN,
            wraplength=735,
            anchor="w",
            justify="left",
            padx=10,
            pady=6,
        )
        self.tip.pack(fill="x", pady=(6, 10))
        line = ttk.Frame(self.tab, style="Desk.TFrame")
        line.pack(fill="x", pady=(0, 5))
        self.heading = tk.StringVar(master=self.tab)
        ttk.Label(line, textvariable=self.heading, style="Desk.TLabel", font=ui.BOLD).pack(
            side="left"
        )
        self.filter = ttk.Combobox(line, textvariable=self.choice, state="readonly", width=19)
        self.filter.pack(side="right")
        self.filter.bind("<<ComboboxSelected>>", lambda _: self.draw())
        self.grid = self.table(
            [
                ("口座", 125),
                ("手法", 49),
                ("コード", 66),
                ("銘柄名", 148),
                ("速報の目安", 144),
                ("夜間の目安", 144),
                ("朝の上限", 144),
                ("変更・理由", 244),
            ],
            3,
            True,
        )
        self.grid.bind("<<TreeviewSelect>>", self.select_row)
        ttk.Label(
            self.tab, textvariable=self.detail, style="Desk.TLabel", wraplength=735, justify="left"
        ).pack(anchor="w", pady=(7, 2))
        ttk.Label(
            self.tab,
            text="Eは指値、Fは寄付の許容上限。前夜の株数は各候補を単独で見た目安。Fは1日最大1銘柄。約定は別途確認。",
            style="Sub.Desk.TLabel",
            wraplength=735,
            justify="left",
        ).pack(anchor="w")
        self.signature = None
        self.doc = {}
        self.refresh(datetime.now(JST))

    def table(self, columns, height, expand=False):
        frame = ttk.Frame(self.tab)
        frame.pack(fill="both" if expand else "x", expand=expand)
        ids = [str(i) for i in range(len(columns))]
        tree = ttk.Treeview(
            frame,
            columns=ids,
            show="headings",
            selectmode="browse",
            height=height,
            style="Desk.Treeview",
        )
        for k, (name, w) in zip(ids, columns, strict=True):
            tree.heading(k, text=name, anchor="w")
            tree.column(k, width=w, minwidth=w, stretch=(k == ids[-1]), anchor="w")
        h = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
        h.pack(side="bottom", fill="x")
        v = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        v.pack(side="right", fill="y")
        tree.configure(xscrollcommand=h.set, yscrollcommand=v.set)
        tree.pack(side="left", fill="both", expand=True)
        tree.tag_configure("selected_buy", background=ui.TINT, foreground=ui.TEAL)
        return tree

    def refresh(self, at):
        try:
            latest = self.path / "latest.json"
            state = self.path / "status.json"
            ts = tuple(p.stat().st_mtime_ns if p.is_file() else 0 for p in (latest, state))
            mark = (ts, at.date(), at.time() >= time(16, 30), at.time() >= time(8, 15))
            if mark == self.signature:
                return
            data = read(latest)
            self.doc = data if current(data, at) else {}
            if self.doc and hasattr(self, "project"):
                from trading_system.candidate_preview import add_plan_a

                add_plan_a(
                    self.project, self.doc, read(self.path / self.doc["target"] / "names.json"), at
                )
            self.render(at)
            status = read(state)
            if status.get("state") == "unavailable" and ts[1] >= ts[0]:
                self.message.set("直近の集計に失敗。表示時刻を確認してください。")
            self.signature = mark
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            IndexError,
            OverflowError,
        ):
            self.doc = {}
            self.render(at)
            self.message.set("候補記録を読み取れません。取得状況を確認してください。")

    def render(self, at):
        doc = self.doc
        self.summary.delete(*self.summary.get_children())
        self.grid.delete(*self.grid.get_children())
        accounts = doc.get("accounts", {})
        choices = ["全口座"] + [LABELS[k] for k in accounts]
        self.filter.configure(values=choices)
        if self.choice.get() not in choices:
            self.choice.set("全口座")
        if not doc:
            self.title.set("翌営業日の買い候補")
            self.sub.set("営業日 18:45ごろに速報、22:00ごろに更新。翌朝は判定記録と照合します。")
            self.message.set("新しい対象日の集計待ちです。")
            self.draw()
            return

        def hm(value):
            return (
                datetime.fromisoformat(value).astimezone(JST).strftime("%H:%M")
                if value
                else "未記録"
            )

        self.title.set(doc["target"] + " の買い候補")
        self.sub.set(
            f"{doc['signal']} 引け　　速報 {hm(doc['early_at'])}　　"
            f"夜間 {hm(doc['night_at'])}　　"
            f"最終照合 {doc['checked_at'][5:10]} {hm(doc['checked_at'])}"
        )
        for k, item in accounts.items():
            self.summary.insert(
                "",
                "end",
                iid=k,
                values=(LABELS[k], item["early"], item["night"], item["formal"], item["notes"]),
            )
        self.message.set(
            "口座行を選ぶと確認事項と銘柄を絞り込めます。翌朝はEが8:15、Fが8:18・8:24に判定します。"
        )
        if (
            str(at.date()) == doc["target"]
            and at.time() >= time(8, 15)
            and doc["checked_at"][:10] != doc["target"]
        ):
            self.message.set("朝の判定との照合を待っています。表示は前営業日分です。")
        self.general_message = self.message.get()
        self.draw()

    def select_plan(self, _):
        selected = self.summary.selection()
        if selected:
            self.choice.set(LABELS[selected[0]])
            self.draw()

    def draw(self):
        choice = self.choice.get()
        self.grid.delete(*self.grid.get_children())
        self.visible = [
            r for r in self.doc.get("rows", []) if choice in ("全口座", LABELS[r["account"]])
        ]
        if choice != "全口座":
            for key, item in self.doc.get("accounts", {}).items():
                if LABELS[key] == choice:
                    self.message.set(choice + "　" + item["notes"])
        elif self.doc:
            if self.summary.selection():
                self.summary.selection_remove(*self.summary.selection())
            self.message.set(self.general_message)
        self.heading.set("銘柄別の比較" + (f"　{len(self.visible)}件" if self.visible else ""))
        for i, row in enumerate(self.visible):
            self.grid.insert(
                "",
                "end",
                iid=str(i),
                values=(
                    LABELS[row["account"]],
                    row["kind"],
                    row["code"][:4],
                    row["name"],
                    *(format_order(row[x]) for x in ("early", "night", "morning")),
                    row["note"],
                ),
                tags=("selected_buy",) if (row.get("morning") or {}).get("qty") else (),
            )
        self.detail.set(
            "銘柄行を選択すると詳細を表示します。"
            if self.visible
            else "表示する銘柄はありません。候補ゼロと未確認は上の口座別の欄で区別できます。"
        )

    def select_row(self, _):
        if self.grid.selection():
            row = self.visible[int(self.grid.selection()[0])]
            self.detail.set(
                f"{LABELS[row['account']]}　{row['kind']}　{row['code'][:4]} {row['name']}　"
                f"{row['note']}\n速報 {format_order(row['early'])}　"
                f"夜間 {format_order(row['night'])}　朝 {format_order(row['morning'])}"
            )
