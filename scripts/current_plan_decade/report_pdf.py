"""Render the reviewed current-plan ledgers as a Japanese PDF using the bundled document runtime."""

import argparse
import csv
import json
from pathlib import Path

from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

ACCOUNTS = ["A", "A20", "B", "B10", "C"]
LABELS = ["A 日足", "A 日足・20%損切り", "B 日足", "B 日足・10%損切り", "C 共通信用・日足"]
INK = "#192e3b"
MUTED = "#43606e"
TEAL = "#13726a"
LOSS = "#873b3b"


def load(p):
    return json.loads(p.read_bytes())


def make(root, final, dest):
    pdfmetrics.registerFont(TTFont("JP", "C:/Windows/Fonts/meiryo.ttc", subfontIndex=0))
    pdfmetrics.registerFont(TTFont("JPB", "C:/Windows/Fonts/meiryob.ttc", subfontIndex=0))
    if len(load(final / "validation.json")["ledger_checks"]) != 3 * len(ACCOUNTS):
        raise ValueError("Expected independently verified daily, trade and summary files")
    docs = [load(final / (k + "-summary.json")) for k in ACCOUNTS]
    full = [d["windows"][0] for d in docs]
    with (final / "coverage-ab.csv").open(encoding="utf8") as stream:
        coverage = list(csv.DictReader(stream))
    gate = [r for r in coverage if full[0]["start"] <= r["Date"] < full[0]["end"]]
    cgate = [r for r in coverage if full[-1]["start"] <= r["Date"] < full[-1]["end"]]
    assert len(gate) == len(cgate) == 2439
    blocked = sum(r["ab_gate"] == "False" for r in gate)
    missing = [r["Date"] for r in gate if not int(r["breadth"])]
    w, h = A4
    can = Canvas(str(dest), pagesize=A4)
    can.setTitle("現行プランの10年バックテスト")

    def txt(x, y, s, size=10, color=INK, bold=False, right=False):
        can.setFillColor(HexColor(color))
        can.setFont("JPB" if bold else "JP", size)
        (can.drawRightString if right else can.drawString)(x, h - y, str(s))

    def rect(x, y, ww, hh, color):
        can.setFillColor(HexColor(color))
        can.rect(x, h - y - hh, ww, hh, fill=1, stroke=0)

    def line(y):
        can.setStrokeColor(HexColor("#c5d1d2"))
        can.line(40, h - y, w - 40, h - y)

    def page(n, title, sub):
        rect(40, 39, 30, 4, TEAL)
        txt(40, 66, "日本株  /  現行近似バックテスト", 9, TEAL, True)
        txt(40, 108, title, 23, INK, True)
        txt(40, 134, sub, 10, MUTED)
        line(153)
        line(791)
        txt(40, 812, "個別株自動売買ツール V1   ・   2026年12月4日検証", 8, MUTED)
        txt(w - 40, 812, f"{n} / 3", 8, MUTED, right=True)

    def heading(y, title):
        txt(40, y, title, 14, INK, True)

    def para(y, lines):
        for i, s in enumerate(lines):
            txt(40, y + 18 * i, s, 9.4)

    def table(y, widths, headers, rows, sz=9, step=33):
        x0 = 40
        total = sum(widths)
        rect(x0, y, total, 28, "#deebea")
        for j, head in enumerate(headers):
            left = x0 + sum(widths[:j])
            txt(
                left + 5 if j == 0 else left + widths[j] - 5,
                y + 19,
                head,
                sz - 0.3,
                INK,
                True,
                j > 0,
            )
        y += 28
        for i, row in enumerate(rows):
            if i % 2 == 1:
                rect(x0, y, total, step, "#f1f5f4")
            for j, v in enumerate(row):
                left = x0 + sum(widths[:j])
                color = LOSS if str(v).startswith(("−", "-")) else INK
                txt(
                    left + 5 if j == 0 else left + widths[j] - 5,
                    y + step * 0.65,
                    v,
                    sz,
                    color,
                    False,
                    j > 0,
                )
            y += step
        return y

    def pct(n):
        return f"{n:+.1f}%".replace("-", "−")

    def yen(n):
        return f"{n:,.0f}"

    page(
        1,
        "現行プランの10年成績",
        "取得済み銘柄による連続口座シミュレーション  ｜  日足約定・費用控除後",
    )
    heading(186, "期末純資産と最大下落率")
    rows = [
        [
            label,
            yen(r["initial"]),
            yen(r["final"]),
            pct(r["return_pct"]),
            pct(r["cagr_pct"]),
            pct(r["dd_pct"]),
        ]
        for label, r in zip(LABELS, full)
    ]
    table(
        201,
        [112, 83, 85, 77, 79, 79],
        ["口座", "元本（円）", "期末（円）", "累積", "年率", "最大DD"],
        rows,
        8.6,
        32,
    )
    heading(427, "取引件数と費用")
    rows = [
        [
            label,
            f"{r['trades']:,}",
            f"{r['win_pct']:.1f}%",
            f"{r['pf']:.2f}",
            yen(r["fees"]),
            yen(r["interest"]),
        ]
        for label, r in zip(LABELS, full)
    ]
    table(
        442,
        [112, 72, 74, 53, 103, 101],
        ["口座", "決済件数", "勝率", "PF", "手数料（円）", "信用金利（円）"],
        rows,
        8.6,
        29,
    )
    para(
        650,
        [
            "A・Bは2016年11月30日引けから2026年11月30日引け。各口座2,439立会日。",
            "Cは2016年12月2日引けから2026年12月2日引け。元本500万円、信用枠1.4倍、年利2.80%。",
            "Bの楽天板2口座は同じ選定・資金・損切りの日足モデルを参考値に使用。10年分の板約定成績は未算出。",
            "最大DDは日々の純資産がそれまでの最高値から下落した最大幅。PFは決済純利益合計÷決済純損失の絶対額。",
        ],
    )
    can.showPage()
    page(2, "期間別の収益と下落", "同じ口座の現金と保有を引き継ぎ、各区間の開始時点から計算")
    windows = docs[0]["windows"]

    def period_rows(key):
        return [
            [f"{r['start'][:4]}–{r['end'][:4]}", *[pct(d["windows"][i][key]) for d in docs]]
            for i, r in enumerate(windows[1:], 1)
        ]

    widths = [90, 85, 85, 85, 85, 85]
    columns = ["期間（年）", "A", "A・20%", "B", "B・10%", "C"]
    heading(184, "累積収益率")
    table(197, widths, columns, period_rows("return_pct"), 9, 30)
    heading(482, "区間内の最大ドローダウン")
    table(495, widths, columns, period_rows("dd_pct"), 9, 28)
    para(748, ["前後半5年と重複しない2年区間。境界は各プランの基準月日以前の直近立会日引け。"])
    can.showPage()
    page(3, "入力の充足と約定条件", "銘柄選択、履歴の欠測、価格モデルが結果に与える制約")
    heading(181, "日証金の近似を今後の基準に採用")
    para(
        204,
        [
            "2023年10月30日までの取得済みIRBANK日次残高と、以後の公式CSVの全市場合算を使用。",
            "過去の受領時刻は仮定し、日証金の制限措置は空欄扱い。残高が確認できた銘柄で順位を決めた。",
            "旧東証一部・二部・マザーズ・JASDAQの2市場を対象とし、各日の銘柄マスターを使用。",
            f"A・Bは前日と当日の各500銘柄条件を満たさない{blocked:,}判定日で新規買いを見送り、出口を継続。",
            "全銘柄で残高が見つからなかった判定日　" + "、".join(missing),
        ],
    )
    rows = []
    for label, key, span in [
        ("A・B 共通", "AB", gate),
        ("C 逆張りD", "D", cgate),
        ("C 順張りB", "CB", cgate),
    ]:
        total = sum(int(r[key + "_pre_credit"]) for r in span)
        lost = sum(int(r[key + "_no_pair"]) for r in span)
        rows.append([label, f"{total:,}", f"{lost:,}", f"{100 * lost / total:.1f}%"])
    table(
        304,
        [130, 130, 133, 122],
        ["技術条件を満たす候補", "銘柄・日", "残高2日不足", "不足割合"],
        rows,
        8.7,
        25,
    )
    heading(438, "最大下落の期間")
    rows = [[lbl, r["peak"], r["trough"], pct(r["dd_pct"])] for lbl, r in zip(LABELS, full)]
    table(451, [140, 125, 125, 125], ["口座", "直前高値日", "底値日", "最大DD"], rows, 8.5, 23)
    a = docs[0]["issues"]
    c = docs[-1]["issues"]
    para(
        619,
        [
            f"Aの保有中の価格等欠測は延べ{a['held_missing_observations']}件。期末に終値欠測の保有株をゼロ評価すると{yen(a['zero_mark_end'])}円。",
            f"Cの逆張りDで200日平均が初めて計算可能になるのは{c['earliest_200day_signal']}。それまでCは順張りBのみ。",
            "Cの監理・整理指定は保存済み2022～2026年の指定表を適用。以前の指定履歴は一部未反映。",
            f"Cの建玉がある日の最低維持率は{full[-1]['min_maintenance']:.1f}%。現金配当・税・実際の寄付板の配分は未反映。",
            "売買は100株単位。旧単元や併合後の単元未満株にも日足価格を使う仮定を含む。",
            "日足による分割・権利落ち等の事後再構成を含む。未取得銘柄の追加や後日訂正で順位・損益は変わり得る。",
            "各口座の全日次資産と決済台帳を独立に2回再生し照合。日別データ・元資料の指紋はローカルに保存。",
        ],
    )
    can.showPage()
    can.save()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for key in ("root", "final", "dest"):
        parser.add_argument(key, type=Path)
    a = parser.parse_args()
    if a.dest.exists():
        raise FileExistsError(a.dest)
    make(a.root, a.final, a.dest)
