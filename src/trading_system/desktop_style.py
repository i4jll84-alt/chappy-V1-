"""Presentation-only widgets for the common desktop window."""

import tkinter as tk
from tkinter import ttk

from trading_system.plan_performance import PROFIT_COLOURS

NAV = "#102f3c"
MINT = "#9debd7"
INK = "#172f3d"
SUB = "#526775"
TEAL = "#006e61"
TINT = "#e5f5f1"
WARN = "#894805"
CREAM = "#fff5dd"
LINE = "#dce4e9"
PAGE = "#f3f6f8"
WHITE = "#ffffff"
FONT = "Yu Gothic UI"
TITLE = (FONT, -22, "bold")
BODY = (FONT, -14)
BOLD = (FONT, -15, "bold")
SMALL = (FONT, -13)

NAMES = {
    "A_R4_M2": ("プランA", "R4_M2・現物"),
    "E": ("現物", "プランE v2"),
    "E_v3": ("信用買いあり", "プランE v3"),
    "E_v3_cap980": ("75%再投資", "信用買い・cap980"),
    "E_cash_first": ("現物優先", "不足時のみ信用"),
}


def configure(parent):
    style = ttk.Style(parent)
    style.configure("Desk.TFrame", background=PAGE)
    style.configure("Sheet.TFrame", background=WHITE)
    style.configure("Desk.TLabel", background=PAGE, foreground=INK, font=BODY)
    style.configure("Sub.Desk.TLabel", foreground=SUB, font=SMALL)
    style.configure("Sheet.TLabel", background=WHITE, foreground=INK, font=BODY)
    style.configure("Desk.TLabelframe", background=WHITE, bordercolor=LINE, relief="solid")
    style.configure("Desk.TLabelframe.Label", background=WHITE, foreground=INK, font=BOLD)
    style.configure(
        "Desk.TButton",
        font=BODY,
        padding=(12, 7),
        background=WHITE,
        foreground=INK,
        bordercolor=LINE,
        lightcolor=WHITE,
        darkcolor=WHITE,
    )
    style.map("Desk.TButton", background=[("active", TINT)], foreground=[("active", TEAL)])
    style.configure(
        "Primary.Desk.TButton",
        background=TEAL,
        foreground=WHITE,
        lightcolor=TEAL,
        darkcolor=TEAL,
        bordercolor=TEAL,
    )
    style.map("Primary.Desk.TButton", background=[("active", NAV)], foreground=[("active", WHITE)])
    for name, height in (("Desk.Treeview", 32), ("Profit.Treeview", 39), ("Accounts.Treeview", 59)):
        style.configure(
            name,
            rowheight=height,
            font=BODY,
            foreground=INK,
            background=WHITE,
            fieldbackground=WHITE,
            bordercolor=LINE,
            lightcolor=LINE,
            darkcolor=LINE,
        )
        style.configure(
            name + ".Heading",
            background="#f7fafb",
            foreground=SUB,
            bordercolor=LINE,
            relief="flat",
            font=(FONT, -13, "bold"),
            padding=(3, 8),
        )
        style.map(name + ".Heading", background=[("active", TINT)])
    style.map("Accounts.Treeview", background=[("selected", TINT)], foreground=[("selected", INK)])


def notebook(window):
    """Keep native notebook navigation and use a single, high contrast tab strip."""
    style = ttk.Style(window)
    style.layout("Desk.TNotebook.Tab", [])
    style.configure("Desk.TNotebook", background=PAGE, borderwidth=0, tabmargins=0)
    header = tk.Frame(window, bg=NAV, padx=20)
    header.pack(fill="x")
    logo = tk.Canvas(header, bg=MINT, width=32, height=32, highlightthickness=0)
    logo.pack(side="left")
    for x, y, bottom in [(8, 14, 24), (16, 7, 18), (24, 10, 20)]:
        logo.create_line(x, y - 4, x, bottom + 4, width=2, fill=NAV)
        logo.create_rectangle(x - 2, y, x + 2, bottom, fill=NAV, outline=NAV)
    tk.Label(header, text="個別株ツール", bg=NAV, fg=WHITE, font=(FONT, -18, "bold")).pack(
        side="left", padx=(8, 25)
    )
    tk.Label(
        header,
        text="ペーパー専用  ・  実発注無効",
        font=SMALL,
        bg="#244857",
        fg=WHITE,
        padx=10,
        pady=4,
    ).pack(side="right")
    book = ttk.Notebook(window, style="Desk.TNotebook", takefocus=False)
    book.pack(fill="both", expand=True)
    buttons = []
    for i, text in enumerate(("口座一覧", "保有銘柄", "データ取得")):
        slot = tk.Frame(header, bg=NAV)
        slot.pack(side="left", padx=3)
        button = tk.Button(
            slot,
            text=text,
            font=BOLD,
            padx=15,
            pady=13,
            bg=NAV,
            fg=WHITE,
            activebackground="#254756",
            activeforeground=MINT,
            relief="flat",
            highlightthickness=0,
            bd=0,
            cursor="hand2",
            command=lambda tab=i: book.select(tab),
        )
        button.pack(fill="x")
        indicator = tk.Frame(slot, height=3, bg=NAV)
        indicator.pack(fill="x")
        buttons.append((button, indicator))

    def highlight(_event):
        index = book.index("current")
        for i, (button, indicator) in enumerate(buttons):
            button.configure(fg=MINT if i == index else WHITE)
            indicator.configure(bg=MINT if i == index else NAV)

    book.bind("<<NotebookTabChanged>>", highlight, add=True)
    return book


def short_name(key):
    return NAMES.get(key, (key, ""))[0]


class AccountCells:
    """Rich cells for the four Plan E rows. Treeview owns selection, values and keyboard focus."""

    def __init__(self, tree, activate):
        self.tree = tree
        self.activate = activate
        self.cells = {}
        self.warnings = set()
        self.opened = None
        tree.configure(style="Accounts.Treeview")
        self.pending = None
        for event in ("<Configure>", "<Map>", "<ButtonRelease-1>", "<B1-Motion>"):
            tree.bind(event, self.queue_paint, add=True)
        tree.bind("<Destroy>", self.cancel_paint, add=True)

    def queue_paint(self, _event=None):
        # ttk recomputes column bounds after delivering Configure.
        if not self.pending:
            self.pending = self.tree.after_idle(self.paint)

    def cancel_paint(self, _event=None):
        if self.pending:
            self.tree.after_cancel(self.pending)
            self.pending = None

    def new_cell(self, key, col):
        anchor = "w" if col in ("plan", "state") else "e"
        cell = tk.Label(
            self.tree,
            bd=0,
            padx=7,
            cursor="hand2",
            anchor=anchor,
            justify="left" if anchor == "w" else "right",
        )
        cell.bind("<Button-1>", lambda _e: self.activate(key))
        self.cells[key, col] = cell
        return cell

    def paint(self):
        self.pending = None
        tree = self.tree
        for (key, col), cell in list(self.cells.items()):
            if not tree.exists(key):
                cell.destroy()
                del self.cells[key, col]
        if not tree.winfo_ismapped():
            return
        for key in tree.get_children():
            selected = key in tree.selection() and (self.opened or tree.focus_get() == tree)
            bg = TINT if selected else WHITE
            for col in tree["columns"]:
                cell = self.cells.get((key, col)) or self.new_cell(key, col)
                rect = tree.bbox(key, col)
                if not rect:
                    cell.place_forget()
                    continue
                x, y, w, h = rect
                value = tree.set(key, col)
                color, font = INK, BODY
                if col == "plan" and key in NAMES:
                    name, sub = NAMES[key]
                    value = ("▾  " if key == self.opened else "▸  ") + name + "\n    " + sub
                    font = (FONT, -14, "bold")
                elif col == "state":
                    if key in self.warnings:
                        color, value = WARN, "◆ " + value
                    elif value in ("寄付候補確定", "判定済・候補0", "判定確定", "精算済み"):
                        color, value = TEAL, "● " + value
                    else:
                        color, value = SUB, "○ " + value
                    font = SMALL
                elif col == "net":
                    (tag,) = tree.item(key, "tags")
                    color = PROFIT_COLOURS[tag]
                    value = (
                        "—\n未確認"
                        if value == "—"
                        else value.replace("（", "\n").removesuffix("）")
                    )
                    font = BOLD if len(value.splitlines()[0]) < 13 else SMALL
                elif col == "nav":
                    font = BOLD
                elif col in ("mark", "entry"):
                    color, font = SUB, SMALL
                cell.configure(text=value, fg=color, bg=bg, font=font, wraplength=max(1, w - 13))
                cell.place(x=x, y=y, width=w, height=h - 1, bordermode="ignore")
