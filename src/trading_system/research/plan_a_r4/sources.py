"""Receipt-bounded local market and disclosure inputs. Selection never calls a broker."""

import hashlib
import html
import re
from datetime import datetime, timedelta

import pandas as pd
import pyarrow.parquet as pq

from .. import plan_f_sources as files
from .. import shared_c_inputs as public
from ..swing_screen.inputs import digest
from . import signal
from .base import JST, read, root

HISTORY = "2016-10-03"
TAIL = "2026-10-30"
DELISTING = "https://www.jpx.co.jp/listing/stocks/delisted/index.html"


def tail_day(project, kind, day, cutoff, *, required=True):
    return files.daily(
        project,
        kind,
        day,
        cutoff,
        required=required,
        archives=(*files.ARCHIVES, root(project) / "inputs"),
    )


def archive(source, endpoint, fields, first, last, codes=None):
    column = fields[0]
    filters = [(column, ">=", first), (column, "<=", last)]
    if codes is not None:
        filters.append(("Code", "in", codes))
    rows = {}
    for entry in source.parts:
        if entry[0] == endpoint and entry[1] <= last and first <= entry[2]:
            rows[entry[3]] = entry
    if not rows:
        raise ValueError("plan_a_history_missing")
    parts = []
    for _, _, _, obj, raw, raw_sha, parquet, sha, available in rows.values():
        for rel, expected in [(raw, raw_sha), (parquet, sha)]:
            path = (source.history / rel).resolve()
            if not path.is_relative_to(source.history.resolve()) or digest(path) != expected:
                raise ValueError("plan_a_archive_digest")
        source.refs[obj] = dict(raw=raw_sha, parquet=sha, available_at=available)
        parts.append(pq.read_table(path, columns=fields, filters=filters).to_pandas())
    return pd.concat(parts, ignore_index=True).drop_duplicates()


def sessions(project, target, cutoff):
    source = public.MarketSources(project, cutoff)
    end = (datetime.fromisoformat(target) + timedelta(days=16)).date().isoformat()
    # A four-session look-ahead is only for the known exchange calendar.
    days = source.calendar(HISTORY, end)
    days.remove("2020-10-01")
    idx = days.index(target)
    if len(days) - idx < 4:
        raise ValueError("plan_a_future_calendar_short")
    return source, days[:idx], days[idx:]


def domestic(row):
    return row["Code"].endswith("0") and row["Mkt"] in signal.DOMESTIC and row["ProdCat"] == "011"


def daily_market(source, days, codes):
    frames = []
    names = ["Date", "Code", "O", "H", "L", "C", "Vo", "Va", "AdjFactor"]
    if codes:
        hist = archive(source, "/equities/bars/daily", names, days[0], TAIL, codes)
        master = archive(
            source, "/equities/master", ["Date", "Code", "Mkt", "ProdCat"], days[0], TAIL, codes
        )
        master = master[master.Mkt.isin(signal.DOMESTIC) & master.ProdCat.eq("011")]
        frames.append(hist.merge(master[["Date", "Code"]], on=["Date", "Code"], validate="1:1"))
    tail, prev_count = [], None
    for d in days:
        if d <= TAIL:
            continue
        if d not in source.receipts:
            raise ValueError("plan_a_final_bar_receipt_missing")
        data = source.daily(d)
        bars = {row["Code"]: row for row in data["bars"]}
        meta = {row["Code"]: row for row in data["master"] if domestic(row)}
        if (
            not meta
            or len(bars) != len(data["bars"])
            or len(bars) != len(data["master"])
            or prev_count is not None
            and abs(len(bars) / prev_count - 1) > 0.05
        ):
            raise ValueError("plan_a_market_count_anomaly")
        prev_count = len(bars)
        for code in codes:
            if code in meta:
                tail.append(bars[code])
    frames.append(pd.DataFrame(tail, columns=names))
    return pd.concat(frames, ignore_index=True), meta, prev_count


def load_inputs(project, source, dates, cfg, cutoff, refs, *, provisional=False):
    filings = archive(source, "/fins/summary", signal.FIN_FIELDS, dates[0], TAIL)
    schedule_fields = ["PubDate", "Code", "SchDate", "FQName", "FYE"]
    lookback = dates[-380]
    schedule = (
        archive(source, "/fins/earnings-date", schedule_fields, lookback, TAIL)
        if lookback <= TAIL
        else pd.DataFrame(columns=schedule_fields)
    )
    financial, planned, blocked = [], [], set()
    for d in dates:
        if d <= TAIL:
            continue
        for kind, values in (("summary", financial), ("earnings-date", planned)):
            if kind == "earnings-date" and d < lookback:
                continue
            allow_early = provisional and d == dates[-1] and kind == "summary"
            item = tail_day(project, kind, d, cutoff, required=not allow_early)
            if item is None and allow_early:
                from ..a0_5_inputs import market_pages

                rows = market_pages(
                    source.root, source.receipts[d], "financials", "DiscDate", cutoff, refs
                )
                values.extend({k: row.get(k) or "" for k in signal.FIN_FIELDS} for row in rows)
                refs.append(dict(dataset="early_summary", date=d, provisional=True))
                continue
            data, ref = item
            refs.append(ref)
            values.extend(data)
        if d >= dates[-cfg["margin_days"]]:
            data, ref = tail_day(project, "margin-alert", d, cutoff)
            refs.append(ref)
            blocked.update(row["Code"] for row in data if row["TSEMrgnRegCls"] != "001")
    extra = pd.DataFrame(financial, columns=signal.FIN_FIELDS)
    if extra.reindex(columns=["FDivAnn", "NxFDivAnn", "Eq", "FNP", "NxFNp"]).isna().any().any():
        raise ValueError("plan_a_missing_financial_fields")
    records = pd.concat([filings, extra], ignore_index=True)
    schedule = pd.concat(
        [schedule, pd.DataFrame(planned, columns=schedule_fields)], ignore_index=True
    )
    return signal.disclosures(records), schedule, blocked


def earnings_guard(schedule, f, signal_day, upcoming, cfg):
    valid = schedule.loc[schedule.PubDate.le(signal_day)].copy()
    blocked = set(
        valid.loc[
            valid.SchDate.gt(signal_day) & valid.SchDate.le(upcoming[cfg["earnings_days"] - 1]),
            "Code",
        ]
    )
    # An empty SchDate is an announced postponement. Preserve uncertainty for
    # this issuer until a replacement schedule or the actual result arrives.
    latest = valid.sort_values("PubDate", kind="stable").drop_duplicates(
        ["Code", "FQName", "FYE"], keep="last"
    )
    missing = latest[latest.SchDate.fillna("").eq("")]
    if not missing.empty:
        reported = f.groupby(["Code", "CurPerType"]).DiscDate.max().to_dict()
        for item in missing.itertuples():
            if reported.get((item.Code, item.FQName), "") <= item.PubDate:
                blocked.add(item.Code)
    return blocked


def parse_delistings(raw):
    text = raw.decode("utf-8-sig")
    if "上場廃止銘柄一覧" not in text or "上場廃止日" not in text or "</html>" not in text.lower():
        raise ValueError("plan_a_delisting_header")
    out = {}
    for line in re.findall(r"<tr\b[^>]*>(.*?)</tr>", text, re.S):
        fields = [
            html.unescape(re.sub(r"<[^>]+>", "", t)).strip()
            for t in re.findall(r"<td\b[^>]*>(.*?)</td>", line, re.S)
        ]
        if not fields or not re.match(r"^\d{4}/", fields[0]):
            continue
        if len(fields) < 5 or not re.fullmatch(r"[0-9A-Z]{4}", fields[2]):
            raise ValueError("plan_a_delisting_row")
        out[fields[2] + "0"] = datetime.strptime(fields[0], "%Y/%m/%d").date().isoformat()
    if not out:
        raise ValueError("plan_a_delisting_empty")
    return out


def delistings(project, signal_day, cutoff, refs):
    folder = root(project) / "inputs/delistings"
    for path in sorted(folder.glob("*.json"), reverse=True):
        info = read(path)
        known = files.timestamp(info["available_at"])
        if known > cutoff:
            continue
        observed = files.timestamp(info["observed_at"])
        if (
            observed.astimezone(JST).date().isoformat() < signal_day
            or observed + timedelta(seconds=1) > known
            or info["url"] != DELISTING
        ):
            break
        raw = path.with_suffix(".html").read_bytes()
        if hashlib.sha256(raw).hexdigest() != info["sha256"]:
            raise ValueError("plan_a_delisting_digest")
        refs.append(dict(info, receipt=path.relative_to(project).as_posix()))
        return parse_delistings(raw)
    raise ValueError("plan_a_delisting_receipt_missing")


def company_guards(project, signal_day, target, cutoff, refs, relevant):
    other = {}
    cash = set()
    try:
        blocked, rights = public._public(
            project, signal_day, target, cutoff, refs, relevant, [], other, cash
        )
    except public.UnknownRights as exc:
        # Keep the decisions for other instruments independent of an unknown note.
        for code, note in exc.notes:
            other.setdefault(code, set()).add(note)
        others = set(other)
        blocked, rights = public._public(
            project, signal_day, target, cutoff, refs, set(relevant) - others, [], other, cash
        )
    delisted = delistings(project, signal_day, cutoff, refs)
    return dict(
        supervised=sorted(blocked),
        dividend_today=sorted(cash.intersection(relevant)),
        rights=sorted(rights),
        other=sorted(other),
        delisting={k: v for k, v in delisted.items() if k in relevant},
    )


def select(project, target, cutoff, cfg, holdings, *, provisional=False):
    source, days, upcoming = sessions(project, target, cutoff)
    last = days[-1]
    refs = []
    f, schedule, margin = load_inputs(
        project, source, days, cfg, cutoff, refs, provisional=provisional
    )
    # Only new dividend guidance within the frozen event window can generate a
    # signal. Do not use today's winners, survivors or any future price filter.
    first = days[-cfg["revision_fill"] - 2]
    codes = sorted(f.loc[f.DiscDate.gt(first) & f["div"].notna(), "Code"].unique())
    bars, master, count = daily_market(source, days, codes)
    codes = [c for c in codes if c in master]
    signals = signal.screen(f, bars, days, codes, master, cfg)
    company = company_guards(
        project, last, target, cutoff, refs, set(holdings) | {row["code"] for row in signals}
    )
    exclusions = {
        "earnings": earnings_guard(schedule, f, last, upcoming, cfg),
        "margin_alert": margin,
        "ex_dividend": signal.ex_dividend(f, upcoming),
        **{k: set(codes) for k, codes in company.items()},
    }
    for row in signals:
        row["exclusions"] = [k for k, members in exclusions.items() if row["code"] in members]
    return dict(
        signal=last,
        target=target,
        checked_at=cutoff.isoformat(),
        signals=signals,
        early_summary=any(ref.get("provisional") for ref in refs),
        market_rows=count,
        disclosure_rows=len(f),
        schedule_rows=len(schedule),
        input_refs=refs + source.evidence(),
        company=company,
        following=upcoming[1],
    )
