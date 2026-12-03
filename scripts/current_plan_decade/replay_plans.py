"""Replay the local frozen A/B daily books and shared C under the named retrospective proxy."""

import argparse
import sys
from bisect import bisect_right
from collections import Counter
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
from build_inputs import dump

AB_SEED, AB_END = "2016-11-30", "2026-11-30"
C_SEED, C_END = "2016-12-02", "2026-12-02"
TRADES = ["code", "entry", "exit", "net", "reason"]


def inputs(out):
    db = duckdb.connect()
    db.execute("SET threads=3")
    db.execute("SET memory_limit='2200MB'")
    for name in ("signals", "bars", "credit"):
        db.read_parquet(str(out / (name + ".parquet"))).create_view(name)
    ix = pd.read_csv(out / "topix.csv").set_index("Date")
    ix["SMA25"] = ix.Close.rolling(25).mean()
    cal = list(ix.index)
    previous = pd.DataFrame({"Date": cal[1:], "previous": cal[:-1]})
    db.register("days", previous)
    breadth = (
        db.sql(
            """SELECT b.Date,count(c.loan) FILTER(WHERE b.close>0) AS n
               FROM bars b LEFT JOIN credit c USING(Date,Code)
               GROUP BY b.Date ORDER BY b.Date"""
        )
        .df()
        .set_index("Date")
        .n
    )
    f = db.sql(
        """SELECT s.*,c.loan,c.stock,p.loan AS prevloan,p.stock AS prevstock
           FROM signals s JOIN days d USING(Date)
           LEFT JOIN credit c ON c.Date=s.Date AND c.Code=s.Code
           LEFT JOIN credit p ON p.Date=d.previous AND p.Code=s.Code
           ORDER BY s.Date,s.Code"""
    ).df()
    for k in ["loan", "stock", "prevloan", "prevstock"]:
        f[k] = f[k].astype(float)
    f["both"] = f[["loan", "stock", "prevloan", "prevstock"]].notna().all(axis=1)
    f["improves"] = f.both & ((f.loan - f.stock) <= (f.prevloan - f.prevstock))
    # The two breadth tests are independent daily counts. The candidate still needs both rows.
    counts = pd.DataFrame(
        {"Date": cal, "breadth": [int(breadth.get(d, 0)) for d in cal]}
    ).set_index("Date")
    counts["breadth_prev"] = counts.breadth.shift().fillna(0).astype(int)
    counts["ab_gate"] = (counts.breadth >= 500) & (counts.breadth_prev >= 500)
    for col in ["AB", "D", "CB"]:
        counts[col + "_pre_credit"] = f[f[col]].groupby("Date").size().reindex(cal, fill_value=0)
        counts[col + "_no_pair"] = (
            f[f[col] & ~f.both].groupby("Date").size().reindex(cal, fill_value=0)
        )
    f = f.loc[f.improves].copy()
    return db, ix, cal, counts, f


def daily(db, cal, seed, end):
    days = cal[cal.index(seed) : cal.index(end) + 1]
    for start in range(0, len(days), 25):
        block = days[start : start + 25]
        x = db.execute(
            "SELECT * FROM bars WHERE Date BETWEEN ? AND ? ORDER BY Date,Code",
            [block[0], block[-1]],
        ).df()
        for (day, g), expected in zip(x.groupby("Date", sort=False), block, strict=True):
            assert day == expected and not g.Code.duplicated().any()
            yield day, g


def report(dest, account, ledger, trades, cal, seed, end, issues):
    dated = pd.DataFrame(ledger).set_index("date")
    assert list(dated.index) == cal[cal.index(seed) : cal.index(end) + 1] and len(dated) - 1 == 2439
    assert np.isfinite(dated[["nav", "cash", "fees", "interest"]]).all().all()
    t = pd.DataFrame(trades)
    dated.to_csv(dest / (account + "-daily.csv"))
    t.to_csv(dest / (account + "-trades.csv"), index=False)
    if not t.empty:
        assert (t.entry <= t.exit).all() and t.net.notna().all()
    start_year = int(seed[:4])
    windows = [("全10年", 0, 10), ("前半5年", 0, 5), ("後半5年", 5, 10)] + [
        (f"第{1 + i // 2}区間", i, i + 2) for i in range(0, 10, 2)
    ]
    rows = []
    for name, a, b in windows:
        first, last = [cal[bisect_right(cal, str(start_year + j) + seed[4:]) - 1] for j in [a, b]]
        e = dated.loc[first:last]
        tx = t[(t.exit > first) & (t.exit <= last)]
        dd = e.nav / e.nav.cummax() - 1
        trough = dd.idxmin()
        peak = e.loc[:trough].nav.idxmax()
        years = (pd.Timestamp(last) - pd.Timestamp(first)).days / 365.2425
        ret = e.nav.iloc[-1] / e.nav.iloc[0]
        losses = -tx.net.clip(upper=0).sum()
        row = dict(
            account=account,
            period=name,
            start=first,
            end=last,
            sessions=len(e) - 1,
            initial=e.nav.iloc[0],
            final=e.nav.iloc[-1],
            return_pct=(ret - 1) * 100,
            cagr_pct=(ret ** (1 / years) - 1) * 100,
            dd_pct=dd.min() * 100,
            peak=peak,
            trough=trough,
            trades=len(tx),
            win_pct=100 * tx.net.gt(0).mean() if len(tx) else None,
            pf=tx.net.clip(lower=0).sum() / losses if losses else None,
            fees=e.fees.iloc[-1] - e.fees.iloc[0],
            interest=float(e.interest.iloc[-1] - e.interest.iloc[0]),
        )
        if "maintenance" in e:
            m = e.maintenance.dropna()
            row["min_maintenance"] = None if m.empty else m.min()
        rows.append(row)
    assert sum(r["sessions"] for r in rows[3:]) == 2439
    dump(dest / (account + "-summary.json"), {"windows": rows, "issues": issues})
    print(account, rows[0], flush=True)


def ab(project, out, dest, db, ix, cal, counts, f):
    from strategy_lab.plan_b_v22 import Book

    from trading_system.research.v21_stops import stop_levels

    class WithFloor(Book):
        def effective_stop(self, entry, atr_stop, reason):
            if self.price_fraction is None:
                return super().effective_stop(entry, atr_stop, reason)
            levels = stop_levels(entry, atr_stop, float(1 - self.price_fraction))
            return levels["stop_price"], (
                "pct_" + reason if levels["stop_reason"] != "stop_loss_atr" else reason
            )

    class Sectors:
        def __init__(self):
            self.sectors = {}

        def lookup(self, day, code, *, carried=False):
            return self.sectors[code]

    pools = {}
    eleg = (
        f.AB
        & ((f.loan > 0) | (f.stock > 0) | (f.prevloan > 0) | (f.prevstock > 0))
        & f.Date.map(counts.ab_gate)
    )
    for day, g in (
        f[eleg]
        .sort_values(["Date", "RetAB", "Code"], ascending=[True, False, True])
        .groupby("Date", sort=False)
    ):
        pools[day] = list(
            g.rename(columns={"Code": "code5", "Close": "close", "ATR14": "atr14"})[
                ["code5", "close", "atr14"]
            ].itertuples(index=False)
        )
    accounts = {"A": (False, 0), "A20": (False, 20), "B": (True, 0), "B10": (True, 10)}
    books = {}
    sectors = Sectors()
    for name, (is_b, stop) in accounts.items():
        b = WithFloor(
            5000000 if is_b else 3000000,
            is_b,
            is_b,
            alloc_ratio=0.045,
            max_cap_yen=400000,
            operating_cap=8500000 if is_b else None,
            stop_pct=stop,
        )
        b.equity[0].update(date=AB_SEED, fees=0.0, interest=0.0)
        books[name] = b
    previous = {}
    yesterday = None
    for day, g in daily(db, cal, AB_SEED, AB_END):
        today = {
            r.Code: r
            for r in g[["Code", "open", "low", "close", "adj_factor", "atr14", "ma5"]].itertuples(
                index=False
            )
        }
        if yesterday is not None:
            bullish = ix.at[yesterday, "Close"] > ix.at[yesterday, "SMA25"]
            for name, b in books.items():
                b.session(
                    cal.index(day),
                    day,
                    pools.get(yesterday, []),
                    previous,
                    today,
                    bullish,
                    master=sectors if accounts[name][0] else None,
                )
                b.equity[-1].update(fees=b.fees, interest=0.0)
        sectors.sectors.update(zip(g.Code, g.S33))
        yesterday = day
        previous = today
    for name, b in books.items():
        sales = [
            dict(
                code=r["code"],
                entry=r["entry_date"],
                exit=r["exit_date"],
                net=r["net"],
                reason=r["reason"],
                shares=r["shares"],
                price=r["price"],
            )
            for r in b.trades
        ]
        pd.DataFrame(b.missing).to_csv(dest / (name + "-missing.csv"), index=False)
        report(
            dest,
            name,
            b.equity,
            sales,
            cal,
            AB_SEED,
            AB_END,
            {
                "held_missing_observations": len(b.missing),
                "end_positions": len(b.positions),
                "zero_mark_end": b.equity[-1]["zero_nav"],
            },
        )


def shared(project, lab, out, dest, db, ix, cal, counts, f):
    from strategy_lab.final_shared import Audit, final_configs
    from strategy_lab.plan_d_step1 import designations, restricted

    bt = Audit(final_configs()[2])
    eligibility, refs = designations(lab / "runs/plan-d-step1-20261202/jpx")
    filt = f.D | f.CB
    f = f.loc[filt].copy()
    f = f.loc[[not restricted(eligibility, code, day) for day, code in zip(f.Date, f.Code)]]
    f["IsEligible"] = True
    groups = dict(list(f.groupby("Date", sort=False)))
    none = f.iloc[0:0].copy()
    ledger = []
    costs = 0.0
    interest = 0
    missing = Counter()
    actions = []
    for day, g in daily(db, cal, C_SEED, C_END):
        choices = groups.get(day, none)
        held = set(bt.d_positions) | set(bt.b_positions)
        needed = held | {o["code"] for o in bt.d_orders + bt.b_orders} | set(choices.Code)
        base = (
            g[g.Code.isin(needed)]
            .set_index("Code")
            .reindex(sorted(needed))
            .rename_axis("Code")
            .reset_index()
        )
        base = base.rename(
            columns={
                "open": "Open",
                "high": "High",
                "low": "Low",
                "close": "Close",
                "atr14": "ATR14",
                "ma5": "SMA5",
                "adj_factor": "Factor",
                "S33": "Sector33",
            }
        )
        base["IsLimitUpLock"] = base.High.eq(base.Low) & base.UL.eq(1)
        base["IsLimitDownLock"] = base.High.eq(base.Low) & base.LL.eq(1)
        base["IsExRightsDay"] = ~base.ExRT.fillna("0").astype(str).isin(
            ["", "0", "0.0"]
        ) | base.Factor.fillna(1).ne(1)
        base["IsEligible"] = base.Code.isin(choices.Code)
        frame = base.merge(
            choices[
                [
                    "Code",
                    "SMA20",
                    "SMA200",
                    "RSI5",
                    "Ret20",
                    "Turnover",
                    "Avg_Turnover20",
                    "Prev_Avg_Turnover5",
                    "Volume",
                    "Prev_Avg_Vol5",
                    "Prev_Close",
                    "Prev_BB_Lower2",
                ]
            ],
            how="left",
            on="Code",
            validate="one_to_one",
        )
        for r in frame[frame.Code.isin(held)].itertuples():
            if pd.isna(r.Close):
                missing["held_without_close"] += 1
            if pd.isna(r.Factor) or r.Factor == 1:
                continue
            for book in (bt.d_positions, bt.b_positions):
                if r.Code not in book:
                    continue
                pos = book[r.Code]
                new = pos.shares / r.Factor
                if abs(new - round(new)) > 1e-6:
                    raise ValueError(f"Fractional holding on {day} {r.Code}")
                actions.append([day, r.Code, pos.shares, new, r.Factor])
                pos.shares = round(new)
                for attr in ("entry_price", "last_known_close", "stop_price", "highest_close"):
                    setattr(pos, attr, getattr(pos, attr) * r.Factor)
            frame.loc[frame.Code.eq(r.Code), "Factor"] = 1.0
        curr = (
            choices[["Code", "loan", "stock"]]
            .rename(columns={"loan": "MarginLoan", "stock": "StockLoan"})
            .assign(Restriction="")
        )
        prev = (
            choices[["Code", "prevloan", "prevstock"]]
            .rename(columns={"prevloan": "MarginLoan", "prevstock": "StockLoan"})
            .assign(Restriction="")
        )
        start = len(bt.trades)
        bt.advance(day, frame, curr, prev, ix.loc[cal[cal.index(day) - 1]])
        rec = bt.daily_records[-1]
        for t in bt.trades[start:]:
            costs += t["Fees"]
            interest += t["Interest"]
        heldpos = list(bt.d_positions.values()) + list(bt.b_positions.values())
        fees = costs + sum(v.entry_fee for v in heldpos)
        ledger.append(
            dict(
                date=day,
                nav=rec["NetEquity"],
                cash=rec["Cash"],
                positions=len(heldpos),
                fees=fees,
                interest=interest,
                maintenance=rec["MaintRatio(%)"] if heldpos else None,
            )
        )
    sales = [
        dict(
            code=r["Code"],
            entry=r["EntryDate"],
            exit=r["ExitDate"],
            net=r["PnL"],
            reason=r["Reason"],
            shares=r["Shares"],
            interest=r["Interest"],
            fees=r["Fees"],
            strategy=r["Strategy"],
            entry_price=r["EntryPrice"],
            exit_price=r["ExitPrice"],
        )
        for r in bt.trades
    ]
    report(
        dest,
        "C",
        ledger,
        sales,
        cal,
        C_SEED,
        C_END,
        {
            "held_missing": dict(missing),
            "corporate_actions": actions,
            "end_positions": ledger[-1]["positions"],
            "earliest_200day_signal": cal[199],
            "jpx_register": refs,
        },
    )


if __name__ == "__main__":
    arg = argparse.ArgumentParser()
    arg.add_argument("plan", choices=("ab", "c"))
    for key in ("project", "lab", "input", "dest"):
        arg.add_argument(key, type=Path)
    a = arg.parse_args()
    wt = "abc-stop-limits-20261201" if a.plan == "ab" else "final-shared-interest-20261202"
    sys.path[:0] = [str(a.project / "src"), str(a.lab / "runs/git-worktrees" / wt)]
    data = inputs(a.input)
    a.dest.mkdir(exist_ok=True)
    data[3].to_csv(a.dest / ("coverage-" + a.plan + ".csv"))
    if a.plan == "ab":
        ab(a.project, a.input, a.dest, *data)
    else:
        shared(a.project, a.lab, a.input, a.dest, *data)
