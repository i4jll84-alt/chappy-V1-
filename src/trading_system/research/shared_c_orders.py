"""Frozen 2026-12-03 D5-2 / B1-A screening and 100-share orders."""

import math

import pandas as pd

VERSION = "shared-c-d52-b1a-140-20261203"
CAPITAL = 5_000_000
ACCOUNT = "C_SHARED"


def screen(frame, today, previous, state):
    """Rank and size orders at the signal close for allocation at the next open."""
    if any(df.Code.duplicated().any() for df in (frame, today, previous)):
        raise ValueError("duplicate_shared_c_input")
    cols = ["Code", "MarginLoan", "StockLoan"]
    credit = today.loc[today.Restriction.fillna("").astype(str).str.strip().eq(""), cols].merge(
        previous[cols], on="Code", suffixes=("", "Prev"), validate="one_to_one"
    )
    for c in credit.columns.drop("Code"):
        credit[c] = pd.to_numeric(credit[c], errors="raise")
    credit = credit.loc[
        (credit.MarginLoan - credit.StockLoan).le(credit.MarginLoanPrev - credit.StockLoanPrev)
    ]
    df = frame.loc[
        frame.IsEligible & frame.Close.ge(300) & frame.ATR14.gt(0) & frame.Turnover.ge(1e8)
    ]
    df = df.merge(credit, on="Code", validate="one_to_one")
    d = df.loc[
        df.Avg_Turnover20.ge(5e8)
        & df.Close.gt(df.SMA200)
        & df.RSI5.le(15)
        & df.Prev_Close.lt(df.Prev_BB_Lower2)
        & (df.Close.gt(df.Open) | df.Volume.gt(df.Prev_Avg_Vol5 * 1.5))
    ]
    b = df.loc[
        (df.MarginLoan.gt(0) | df.StockLoan.gt(0))
        & (df.MarginLoanPrev.gt(0) | df.StockLoanPrev.gt(0))
        & df.Ret20.gt(0)
        & df.Close.gt(df.SMA5)
        & df.SMA5.gt(df.SMA20)
        & df.Turnover.gt(df.Prev_Avg_Turnover5)
        & df.RSI5.le(75)
    ]
    d = d.sort_values(["RSI5", "Turnover", "Code"], ascending=[True, False, True])
    b = b.sort_values(["Ret20", "Code"], ascending=[False, True]).head(5)
    held = {(p["strategy"], p["code"]) for p in state["positions"]}
    b_budget = min(min(state["nav"] * 0.40, 3_500_000) * 0.075, 250_000)
    orders = {"D5-2": [], "B1-A": []}
    for label, ranked, budget, mult in (("D5-2", d, 800_000, 1.010), ("B1-A", b, b_budget, 1.015)):
        for rank, row in enumerate(ranked.itertuples(), 1):
            if (label, row.Code) in held:
                continue
            limit = math.floor(row.Close * mult)
            unit = limit * 100
            lots = int(budget // (unit * 1.0005 + 10))
            if label == "D5-2":
                lots = min(lots, int(55_000 // (row.ATR14 * 2.0 * 100)))
            if lots < 1:
                continue
            shares = 100 * lots
            order = {
                "code": row.Code,
                "rank": rank,
                "prev_close": float(row.Close),
                "limit_price": limit,
                "shares": shares,
                "reserve_amount": limit * shares * 1.0005 + 10,
                "signal_atr14": float(row.ATR14),
            }
            if label == "B1-A":
                if pd.isna(row.Sector33):
                    raise ValueError("missing_shared_c_sector")
                order["sector33"] = str(row.Sector33)
            orders[label].append(order)
    return orders["D5-2"], orders["B1-A"]
