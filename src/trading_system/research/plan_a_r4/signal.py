"""R4_M2 selection on point-in-time matrices. No trade P&L or parameter search."""

import numpy as np
import pandas as pd

DOMESTIC = {"0101", "0102", "0104", "0106", "0107", "0111", "0112", "0113"}
FIN_FIELDS = (
    "DiscDate DiscTime Code DiscNo CurPerType FDivAnn NxFDivAnn Eq FNP NxFNp "
    "CurFYEn DivFY Div2Q FDivFY FDiv2Q"
).split()


def disclosures(frame):
    f = frame[FIN_FIELDS].copy()
    f = f[f.Code.str.fullmatch("[0-9][0-9A-Z][0-9][0-9A-Z]0", na=False)]
    if f.duplicated(["DiscDate", "Code", "DiscNo"]).any():
        raise ValueError("ambiguous_disclosure_version")
    f = f.sort_values(["Code", "DiscDate", "DiscTime", "DiscNo"]).reset_index(drop=True)
    for field in ("FDivAnn", "NxFDivAnn", "Eq", "FNP", "NxFNp"):
        f[field] = pd.to_numeric(f[field], errors="coerce")
    fy = f.CurPerType.eq("FY")
    f["div"] = f.FDivAnn.where(~fy, f.NxFDivAnn.fillna(f.FDivAnn))
    f["roe"] = f.FNP.where(~fy, f.NxFNp.fillna(f.FNP)) / f.Eq.where(f.Eq.gt(0))
    return f


def filing_events(f, factor):
    # A weekend disclosure belongs to the next session. Include splits on the
    # filing session itself, as in the original cumulative-counter definition.
    f = f.loc[f.Code.isin(factor.columns)].copy()
    index = factor.index.searchsorted(f.DiscDate)
    f = f.iloc[index < len(factor)].copy()
    index = index[index < len(factor)]
    f["session"] = factor.index.take(index)
    counts = np.cumsum(~np.isclose(factor.to_numpy(), 1, atol=1e-9, rtol=0), axis=0)
    f["splits"] = counts[index, factor.columns.get_indexer(f.Code)]
    d = f.loc[f["div"].notna()].copy()
    prev = d.groupby("Code", sort=False)[["div", "splits", "DiscNo", "DiscDate"]].shift()
    d["previous_id"] = prev.DiscNo
    d["previous_date"] = prev.DiscDate
    d["previous_div"] = prev["div"]
    d["revision"] = (d["div"] - prev["div"]) / prev["div"].where(
        prev["div"].gt(0) & prev.splits.eq(d.splits)
    )
    return d.dropna(subset=["revision"]), f.dropna(subset=["roe"])


def matrix(records, column, template, limit):
    data = records.drop_duplicates(["session", "Code"], keep="last")
    return (
        data.pivot(index="session", columns="Code", values=column)
        .reindex_like(template)
        .ffill(limit=limit)
    )


def atr(tr, period):
    # Wilder with arithmetic seed. A missing observation discards that seed.
    raw = tr.to_numpy(dtype=float)
    result = np.full_like(raw, np.nan)
    age = np.zeros(raw.shape[1], dtype=int)
    val = np.zeros(raw.shape[1])
    for i, x in enumerate(raw):
        good = np.isfinite(x)
        age = np.where(good, age + 1, 0)
        val = np.where(good, np.where(age <= period, val + x / period, val + (x - val) / period), 0)
        result[i] = np.where(age >= period, val, np.nan)
    return pd.DataFrame(result, index=tr.index, columns=tr.columns)


def features(prices, factor, cfg):
    n = cfg["window"]
    non_integer = ~(
        np.isclose(factor, np.rint(factor), atol=1e-7, rtol=0)
        | np.isclose(1 / factor, np.rint(1 / factor), atol=1e-7, rtol=0)
    )
    scale = factor.mask(non_integer, 1).shift(-1, fill_value=1).iloc[::-1].cumprod().iloc[::-1]
    # Express the full history in one share unit. ATR and liquidity are converted
    # back to the as-traded price unit on the relevant session.
    h, lo, c = [prices[name].mask(non_integer) * scale for name in ("H", "L", "C")]
    v = prices["Vo"].mask(non_integer) / scale
    tr = np.maximum(h - lo, np.maximum((h - c.shift()).abs(), (lo - c.shift()).abs()))
    return dict(
        above=c.gt(c.rolling(cfg["trend_window"], min_periods=cfg["trend_min"]).mean()),
        trend=c.rolling(cfg["trend_window"], min_periods=cfg["trend_min"]).mean() / scale,
        clv=(c - lo) / (h - lo).where(h.gt(lo)),
        rv=v / v.rolling(n).median().shift(),
        hv=np.log(c / c.shift()).rolling(n).std(ddof=0),
        atr=atr(tr, cfg["atr_window"]) / scale,
        adv=prices["Va"].rolling(n).median().shift(),
        prior=prices["C"].shift(),
    )


def qualifies(x, revision, roe, cfg):
    return (
        x["above"]
        & x["adv"].ge(cfg["min_adv"])
        & x["prior"].ge(cfg["min_price"])
        & x["atr"].gt(0)
        & np.isfinite(x["atr"])
        & revision.ge(cfg["min_dv"])
        & revision.le(cfg["max_dv"])
        & roe.ge(cfg["min_roe"])
        & np.isfinite(roe)
        & x["clv"].ge(cfg["min_clv"])
        & x["rv"].ge(cfg["min_rv"])
        & x["hv"].ge(cfg["min_hv"])
        & x["hv"].le(cfg["max_hv"])
    )


def price_frames(daily, dates, codes):
    if daily.duplicated(["Date", "Code"]).any():
        raise ValueError("plan_a_duplicate_bar")
    data = daily.set_index(["Date", "Code"]).sort_index()
    names = ["O", "H", "L", "C", "Vo", "Va", "AdjFactor"]
    data = data[names].apply(pd.to_numeric, errors="coerce")
    if (data.AdjFactor.isna() | (data.AdjFactor <= 0) | ~np.isfinite(data.AdjFactor)).any():
        raise ValueError("plan_a_adjustment_missing")
    bad = (
        ~np.isfinite(data[["O", "H", "L", "C", "Vo"]]).all(axis=1)
        | data.Vo.le(0)
        | data.L.le(0)
        | data.H.lt(data[["O", "C"]].max(axis=1))
        | data.L.gt(data[["O", "C"]].min(axis=1))
    )
    data.loc[bad, ["O", "H", "L", "C", "Vo"]] = np.nan
    panels = {k: data[k].unstack().reindex(index=dates, columns=codes) for k in names}
    # Empty cells are outside this symbol's trading history, not synthetic bars.
    factor = panels.pop("AdjFactor").fillna(1.0)
    return panels, factor


def ex_dividend(f, upcoming):
    blocked = set()
    latest = f.dropna(subset=["CurFYEn"]).drop_duplicates("Code", keep="last")
    for i in (0, 1):
        # The second-last session of a month is the modelled ex-dividend day.
        if upcoming[i][:7] != upcoming[i + 1][:7] or upcoming[i][:7] == upcoming[i + 2][:7]:
            continue
        month = int(upcoming[i][5:7])
        fy_month = pd.to_numeric(latest.CurFYEn.str[5:7], errors="coerce")
        for offset, cols in [(0, ["DivFY", "FDivFY"]), (6, ["Div2Q", "FDiv2Q"])]:
            paid = latest[cols].apply(pd.to_numeric, errors="coerce").gt(0).any(axis=1)
            blocked.update(latest.loc[((fy_month + offset - 1) % 12 + 1).eq(month) & paid, "Code"])
    return blocked


def screen(f, daily, dates, codes, master, cfg):
    if not codes:
        return []
    prices, factor = price_frames(daily, dates, codes)
    dv, quality = filing_events(f, factor)
    revision = matrix(dv, "revision", factor, cfg["revision_fill"])
    roe = matrix(quality, "roe", factor, cfg["roe_fill"])
    x = features(prices, factor, cfg)
    chosen = qualifies(x, revision, roe, cfg).iloc[-1]
    orders = []
    for code in chosen.index[chosen]:
        record = dv.loc[dv.Code.eq(code)].iloc[-1]
        profit = quality.loc[quality.Code.eq(code)].iloc[-1]
        meta = master[code]
        if not meta.get("S33") or meta["S33"] == "9999":
            raise ValueError("plan_a_missing_sector")
        orders.append(
            dict(
                code=code,
                name=meta["CoName"],
                sector=str(meta["S33"]),
                score=float(record.revision),
                close=float(prices["C"][code].iloc[-1]),
                roe=float(profit.roe),
                roe_filing=profit.DiscNo,
                filing=record.DiscNo,
                previous_filing=record.previous_id,
                filing_date=record.DiscDate,
                previous_date=record.previous_date,
                dividend=float(record["div"]),
                prior_dividend=float(record.previous_div),
                **{
                    k: float(x[k][code].iloc[-1])
                    for k in ("clv", "rv", "hv", "trend", "atr", "adv")
                },
            )
        )
    return sorted(orders, key=lambda item: (-item["score"], item["code"]))
