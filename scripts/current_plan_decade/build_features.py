"""Compute split-aware daily features on the contemporaneous market membership."""

import argparse
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

MARKETS = {"0101", "0102", "0104", "0106", "0107", "0111", "0112", "0113"}


def build(out):
    db = duckdb.connect()
    db.execute("SET threads=3")
    db.execute("SET memory_limit='2100MB'")
    db.execute("SET temp_directory=?", [str(out / "spill")])
    db.read_parquet(str(out / "market.parquet")).create_view("market")
    cal = pd.Index(pd.read_csv(out / "topix.csv").Date, name="Date")
    codes = [r[0] for r in db.execute("select distinct Code from market order by 1").fetchall()]
    parts = out / "features"
    parts.mkdir(exist_ok=True)
    for n in range(0, len(codes), 64):
        batch = codes[n : n + 64]
        x = db.execute(
            "select * from market where Code between ? and ? order by Date,Code",
            [batch[0], batch[-1]],
        ).df()
        x["eligible"] = x.Mkt.isin(MARKETS) & x.ProdCat.eq("011")
        x["aeligible"] = x.eligible & ~x.CoName.fillna("").str.contains("優先")
        x = x.drop(columns=["Mkt", "ProdCat", "CoName"])
        wide = x.set_index(["Date", "Code"]).unstack().reindex(cal)
        close, op, high, low, volume, factor, va = [
            wide[k] for k in ["C", "O", "H", "L", "Vo", "AdjFactor", "Va"]
        ]
        assert not ((factor <= 0) | (factor.isna() & close.notna())).any().any()
        scale = factor.fillna(1).cumprod()
        c, h, adjusted_low = close / scale, high / scale, low / scale
        vol = volume * scale
        tr = np.fmax(
            h - adjusted_low, np.fmax((h - c.shift()).abs(), (adjusted_low - c.shift()).abs())
        )
        ma5 = c.rolling(5).mean() * scale
        ma20 = c.rolling(20).mean() * scale
        ret = c / c.shift(20) - 1
        atr = tr.rolling(14).mean() * scale
        lower = c.rolling(20).mean() - 2 * c.rolling(20).std(ddof=1)
        prior = c.shift()
        change = c.diff()
        up = change.where(change > 0, 0).rolling(5).mean()
        down = (-change.where(change < 0, 0)).rolling(5).mean()
        rsi = (100 - 100 / (1 + up / down.replace(0, np.nan))).mask((down == 0) & (up > 0), 100)
        # Split-adjusted floating point can perturb an exact inclusive RSI threshold.
        for threshold in (15.0, 75.0):
            rsi = rsi.mask((rsi - threshold).abs() < 1e-10, threshold)
        turnover = close * volume
        prevturn = turnover.shift().rolling(5).mean()
        vol5 = vol.shift().rolling(5).mean() / scale
        av20 = turnover.rolling(20).mean()
        ma200 = c.rolling(200).mean() * scale
        domestic = wide["eligible"].eq(True)
        liquid = domestic & (close >= 300) & (turnover >= 1e8) & (atr > 0)
        dc = (
            liquid
            & (av20 >= 5e8)
            & (close > ma200)
            & (rsi <= 15)
            & (prior < lower.shift())
            & ((close > op) | (volume > 1.5 * vol5))
        )
        bc = liquid & (ret > 0) & (close > ma5) & (ma5 > ma20) & (rsi <= 75) & (turnover > prevturn)
        # For signal eligibility V21 rejects the 21 observations spanning any split.
        fac_ok = factor.eq(1).astype(float).rolling(21).min().eq(1)
        retab = close / close.shift(20) - 1
        ab = wide["aeligible"].eq(True) & close.ge(300) & close.le(4000)
        ab &= (
            fac_ok
            & (retab > 0)
            & (close > close.rolling(5).mean())
            & (close.rolling(5).mean() > close.rolling(20).mean())
            & (va >= 1e8)
            & (va > va.shift().rolling(5).mean())
            & (atr > 0)
        )
        ab &= ~factor.shift(-1).fillna(1).ne(1)

        # Index selected coordinates directly. No forward fill of prices or credit.
        def material(mask, fields):
            i, j = np.nonzero(mask.to_numpy())
            values = {"Date": cal.to_numpy()[i], "Code": np.asarray(batch)[j]}
            for key, mat in fields.items():
                values[key] = mat.to_numpy()[i, j]
            return pd.DataFrame(values)

        candidate = material(
            ab | dc | bc,
            dict(
                AB=ab,
                D=dc,
                CB=bc,
                Close=close,
                Open=op,
                ATR14=atr,
                SMA5=ma5,
                SMA20=ma20,
                SMA200=ma200,
                RSI5=rsi,
                Ret20=ret,
                RetAB=retab,
                Turnover=turnover,
                Avg_Turnover20=av20,
                Prev_Avg_Turnover5=prevturn,
                Volume=volume,
                Prev_Avg_Vol5=vol5,
                Prev_Close=prior * scale,
                Prev_BB_Lower2=lower.shift() * scale,
                Sector33=wide["S33"],
            ),
        )
        candidate.to_parquet(parts / f"signal{n:05}.parquet", index=False)
        # Retain every observed security, including halted and subsequently delisted names.
        bar = material(
            wide["S33"].notna(),
            dict(
                open=op,
                high=high,
                low=low,
                close=close,
                atr14=atr,
                ma5=ma5,
                adj_factor=factor,
                S33=wide["S33"],
                ExRT=wide["ExRT"],
                UL=wide["UL"],
                LL=wide["LL"],
            ),
        )
        bar.to_parquet(parts / f"bar{n:05}.parquet", index=False)
        if n % 640 == 0:
            print("technical features", n, len(codes), flush=True)
    for prefix, dest in (("bar", "bars"), ("signal", "signals")):
        db.read_parquet(str(parts / (prefix + "*.parquet"))).create_view(
            "source_data", replace=True
        )
        db.execute(
            "COPY (select * from source_data where Date>='2016-11-28' order by Date,Code) "
            "TO ? (FORMAT PARQUET,ROW_GROUP_SIZE 18000)",
            [str(out / (dest + ".parquet"))],
        )
    print("technical inputs ready", len(codes), flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("output", type=Path)
    build(p.parse_args().output)
