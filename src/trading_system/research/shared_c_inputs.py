"""Receipt-bounded market inputs for the shared C paper account.

Morning decisions never inspect target-day bars. Public JPX announcements are
captured separately; a later download cannot repair an earlier decision cutoff.
"""

import hashlib
import html
import io
import json
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

import duckdb
import httpx
import numpy as np
import pandas as pd

from trading_system.storage.store import atomic_write, canonical

from . import forward_jsf, v21_jsf
from .a0_5_inputs import checked, market_pages, sha
from .daytrade_universe import dated_inputs
from .swing_screen.inputs import Sources

JST = ZoneInfo("Asia/Tokyo")
SUPERVISION = "https://www.jpx.co.jp/listing/market-alerts/supervision/"
EX_RIGHTS = "https://www.jpx.co.jp/listing/others/ex-rights/index.html"
PUBLIC = "data/plan-forward/shared-c/public"
CREDIT = ["Code", "MarginLoan", "StockLoan", "Restriction"]
# J-Quants ExRT: 1 split/free-share allotment, 2 consolidation,
# 3 rights issue. See https://jpx-jquants.com/ja/spec/eq-bars-daily
# Cash dividends, shareholder benefits and meeting votes
# are outside the frozen strategy's ex-rights cancellation rule.
EX_RIGHT_NOTES = {
    "分割": "1",
    "株式分割": "1",
    "株式無償割当": "1",
    "株式無償割当て": "1",
    "併合": "2",
    "株式併合": "2",
    "ライツイシュー": "3",
    "ライツ・イシュー": "3",
    "新株予約権無償割当": "3",
    "新株予約権無償割当て": "3",
    "募集新株予約権の株主割当": "3",
    "新株予約権の株主割当": "3",
    "株主割当増資": "3",
}
NON_ACTION_NOTES = {
    "配当",
    "現金配当",
    "株主優待",
    "優待",
    "臨時総会",
    "定時総会",
    "総会",
    "株主総会",
    "臨時株主総会",
    "定時株主総会",
}


class InputUnavailable(ValueError):
    """A required input is missing, untimely, corrupt, or inconsistent."""

    def __init__(self, reasons, refs=()):
        self.reasons = list(reasons) if not isinstance(reasons, str) else [reasons]
        self.refs = list(refs)
        super().__init__(" / ".join(self.reasons))


def _stamp(value):
    value = datetime.fromisoformat(value) if isinstance(value, str) else value
    if value.utcoffset() is None:
        raise ValueError("timezone_required")
    return value


class MarketSources(Sources):
    """Use existing verified archives without requiring financial-statement jobs."""

    def __init__(self, project, cutoff):
        super().__init__(project, cutoff)
        with closing(
            sqlite3.connect(
                (self.history / "history.sqlite").resolve().as_uri() + "?mode=ro", uri=True
            )
        ) as db:
            self.observed = {
                (key, digest, available): observed
                for key, digest, available, observed in db.execute(
                    "SELECT object_key,sha256,available_at,observed_at FROM bulk_files"
                )
            }

    @lru_cache(maxsize=64)
    def daily(self, day):
        raw, master, refs = dated_inputs(self.root, [day], self.cutoff)
        rec = self.receipts[day]
        receipt = self.root / "daily-snapshots" / day / "last_collection.json"
        master_root = self.root / "reference/master"
        with duckdb.connect(str(master_root / "catalog.duckdb"), read_only=True) as db:
            master_pages = db.execute(
                "SELECT raw_path,raw_sha256,observed_at FROM pages WHERE job_id=?",
                [rec["jobs"]["master"]["job_id"]],
            ).fetchall()
        refs.extend(
            dict(dataset="master", page=rel, sha256=digest, observed_at=observed.isoformat())
            for rel, digest, observed in master_pages
        )
        self.refs["daily/" + day] = dict(
            completed_at=rec["completed_at"],
            receipt_sha256=sha(receipt),
            sources=refs,
            pages=json.loads(Path(rec["daily_manifest"]).read_bytes())["pages"],
        )
        return {
            "bars": [v[0] for v in raw.values()],
            "master": list(master.values()),
        }

    def table(self, name, first, last):
        if name != "index":
            return super().table(name, first, last)
        # TOPIX is a B-only input. Read it on demand so its missing job or
        # page cannot prevent D from receiving the otherwise complete market.
        frame = self.bulk("index", first, last)
        days = [d for d in self.receipts if first <= d <= last]
        extra = []
        for day in days:
            refs = []
            extra.extend(
                market_pages(self.root, self.receipts[day], "topix", "Date", self.cutoff, refs)
            )
            self.refs["topix/" + day] = dict(sources=refs)
        frame = pd.concat(
            [frame.loc[~frame.Date.isin(days)], pd.DataFrame(extra)], ignore_index=True
        )
        if frame.duplicated(["Date"]).any():
            raise ValueError("conflicting source versions: index")
        return frame

    def evidence(self):
        return [
            dict(
                dataset="jquants",
                key=k,
                **v,
                observed_at=self.observed.get((k, v.get("raw"), v.get("available_at"))),
            )
            for k, v in self.refs.items()
        ]


def _market(project, day, cutoff):
    source = MarketSources(project, cutoff)
    lo = (pd.Timestamp(day) - pd.Timedelta(days=450)).date().isoformat()
    sessions = source.calendar(lo, day)
    if not sessions or sessions[-1] != day or len(sessions) < 200:
        raise InputUnavailable(f"market_history_200_sessions_missing:{day}", source.evidence())
    sessions = sessions[-200:]
    bars = source.table("bars", sessions[0], day)
    master = source.table("master", day, day)
    if set(sessions) - set(bars.Date):
        raise InputUnavailable("market_session_missing", source.evidence())
    if master.empty or set(master.Code) != set(bars.loc[bars.Date.eq(day), "Code"]):
        raise InputUnavailable(f"signal_master_price_coverage_mismatch:{day}", source.evidence())
    if day not in source.receipts:
        raise InputUnavailable(f"final_daily_receipt_missing:{day}", source.evidence())
    return source, sessions, bars, master


def _features(bars, sessions, master):
    """Research formulas, split-adjusted to the final day's nominal price units."""
    if bars.duplicated(["Date", "Code"]).any() or master.Code.duplicated().any():
        raise ValueError("duplicate_market_rows")
    codes = sorted(set(master.Code.astype(str)))
    panel = bars.set_index(["Date", "Code"]).unstack().reindex(sessions)

    def field(name):
        return panel[name].reindex(columns=codes).apply(pd.to_numeric, errors="raise")

    c, o, h, low, v, a = (field(k) for k in ("C", "O", "H", "L", "Vo", "AdjFactor"))
    if ((a <= 0) | (a.isna() & c.notna())).any().any():
        raise ValueError("invalid_corporate_action_factor")
    # An absent quote stays absent. Filling factors for an absent quote only
    # keeps the cumulative scaling defined; no price or volume is imputed.
    factor = a.fillna(1).cumprod()
    close, high, adjusted_low = c / factor, h / factor, low / factor
    vol = v * factor
    turnover = c * v
    ma5, ma20 = close.rolling(5).mean(), close.rolling(20).mean()
    lower = ma20 - 2 * close.rolling(20).std(ddof=1)
    change = close.diff()
    up = change.where(change > 0, 0.0).rolling(5).mean()
    down = (-change.where(change < 0, 0.0)).rolling(5).mean()
    rsi = 100 - 100 / (1 + up / down.replace(0, np.nan))
    rsi = rsi.mask((down == 0) & (up > 0), 100).mask((up == 0) & (down > 0), 0)
    tr = np.fmax(
        high - adjusted_low,
        np.fmax((high - close.shift()).abs(), (adjusted_low - close.shift()).abs()),
    )
    ul, ll = field("UL"), field("LL")
    locked = h.eq(low) & o.eq(c) & c.notna()
    values = {
        "Open": o,
        "High": h,
        "Low": low,
        "Close": c,
        "Volume": v,
        "Turnover": turnover,
        "Factor": a,
        "AdjFactor": a,
        "SMA5": ma5 * factor,
        "SMA20": ma20 * factor,
        "SMA200": close.rolling(200).mean() * factor,
        "Ret20": close / close.shift(20) - 1,
        "ATR14": tr.rolling(14).mean() * factor,
        "RSI5": rsi,
        "Avg_Turnover20": turnover.rolling(20).mean(),
        "Prev_Avg_Turnover5": turnover.shift().rolling(5).mean(),
        "Prev_Avg_Vol5": vol.shift().rolling(5).mean() / factor,
        "Prev_Close": close.shift() * factor,
        "Prev_BB_Lower2": lower.shift() * factor,
        "IsLimitUpLock": locked & ul.eq(1),
        "IsLimitDownLock": locked & ll.eq(1),
    }
    result = pd.DataFrame({name: value.iloc[-1] for name, value in values.items()})
    result.index.name = "Code"
    result = result.reset_index().merge(master, on="Code", validate="one_to_one")
    result["IsEligible"] = (
        result.ProdCat.eq("011")
        & result.Mkt.isin(["0111", "0112", "0113"])
        & result.Code.str.endswith("0")
    )
    result["Sector33"] = result.S33
    # Keep missing values in their individual indicators. The frozen strategy
    # decides which fields each D/B condition needs; no common OHLCV-history
    # completeness filter changes either candidate universe.
    ex = panel["ExRT"].reindex(columns=codes).iloc[-1].fillna("").astype(str).str.strip()
    if not ex.isin(["", "0", "1", "2", "3"]).all():
        raise ValueError("unknown_jquants_ex_right_type")
    split = a.iloc[-1].notna() & a.iloc[-1].ne(1)
    result["IsExRightsDay"] = result.Code.map(split | ex.isin(["1", "2", "3"]))
    return result


def _credit(project, signal, target, previous, cutoff, refs):
    frames = []
    for day in (signal, previous):
        ref = forward_jsf.latest_source(project, target, day, cutoff)
        path = project / ref["manifest"]
        raw = v21_jsf.read_archive_day(path.parent.parent, day, cutoff)
        if sha(path) != ref["sha256"]:
            raise ValueError(f"jsf_manifest_changed:{day}")
        raw = raw.loc[raw["市場区分"].eq("東証")].copy()
        frame = pd.DataFrame(
            {
                "Code": raw["銘柄コード"].astype(str) + "0",
                "MarginLoan": pd.to_numeric(
                    raw["融資残高（株）"].str.replace(",", ""), errors="coerce"
                ),
                "StockLoan": pd.to_numeric(
                    raw["貸株残高（株）"].str.replace(",", ""), errors="coerce"
                ),
                "Restriction": raw["制限措置等"],
            }
        )
        if frame.Code.duplicated().any() or frame.empty:
            raise ValueError(f"jsf_empty_or_duplicate:{day}")
        invalid = ~np.isfinite(frame[["MarginLoan", "StockLoan"]]).all(axis=1)
        if invalid.any() or (frame[["MarginLoan", "StockLoan"]] < 0).any().any():
            raise ValueError(f"jsf_invalid_balance:{day}:{int(invalid.sum())}")
        meta = json.loads(path.read_bytes())
        evidence = dict(
            dataset="jsf",
            **ref,
            hashes=meta["hashes"],
            rows=len(frame),
            balance_date=day,
            paired_balance_dates=[signal, previous],
            decision_target=target,
            receipt_cutoff=cutoff.isoformat(),
            finality="as_received_may_include_preliminary_not_verified_final",
        )
        frame.attrs.update(evidence)
        refs.append(evidence)
        frames.append(frame)
    return tuple(frames)


def capture_public(project, *, client=None):
    """Archive official linked JPX files now; never backdate their acquisition."""
    project = Path(project)
    if any(
        (project / root / "STOP").exists()
        for root in ("data/plan-forward", "data/plan-forward/shared-c", "data/free-market/public")
    ):
        raise ValueError("stopped")
    folder = (
        project / PUBLIC / (datetime.now(UTC).strftime("%Y%m%dT%H%M%S") + "-" + uuid4().hex[:8])
    )
    sources = []

    def fetch(url, label):
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.netloc != "www.jpx.co.jp"
            or not (
                parsed.path.startswith("/listing/market-alerts/supervision/")
                or parsed.path.startswith("/listing/others/ex-rights/")
            )
        ):
            raise ValueError("unexpected_jpx_url")
        response = session.get(url)
        response.raise_for_status()
        if str(response.url) != url or len(response.content) > 20_000_000:
            raise ValueError("unexpected_jpx_response")
        observed = datetime.now(UTC)
        digest = hashlib.sha256(response.content).hexdigest()
        name = digest + (Path(parsed.path).suffix or ".html")
        atomic_write(folder / name, response.content)
        sources.append(
            dict(
                label=label,
                url=url,
                path=name,
                sha256=digest,
                observed_at=observed.isoformat(),
                available_at=(observed + timedelta(seconds=1)).isoformat(),
                source_published_at=None,
            )
        )
        return response.content

    with (
        httpx.Client(timeout=35, follow_redirects=False)
        if client is None
        else _borrow(client) as session
    ):
        fetch(SUPERVISION + "index.html", "supervision-current")
        fetch(SUPERVISION + "01.html", "supervision-history")
        body = fetch(EX_RIGHTS, "ex-rights-index").decode("utf-8-sig")
        links = re.findall(r'href=[\'"]([^\'"]+\.(?:xls|xlsx))[\'"]', body)
        if not links:
            raise ValueError("jpx_ex_rights_attachment_missing")
        # Only URLs actually linked by JPX. Save all five published versions so
        # the source publication date is available without trusting filesystem time.
        for link in dict.fromkeys(links):
            fetch(urljoin(EX_RIGHTS, html.unescape(link)), "ex-rights")
    meta = dict(
        state="complete", sources=sources, completed_at=max(x["available_at"] for x in sources)
    )
    atomic_write(folder / "manifest.json", canonical(meta).encode())
    return folder / "manifest.json"


class _borrow:
    def __init__(self, client):
        self.client = client

    def __enter__(self):
        return self.client

    def __exit__(self, *args):
        return False


def _public(
    project,
    signal,
    target,
    cutoff,
    refs,
    relevant_codes=None,
    unrelated_notes=None,
    other_rights=None,
    cash_dividends=None,
):
    choices = []
    for path in (project / PUBLIC).glob("*/manifest.json"):
        meta = json.loads(path.read_bytes())
        completed = _stamp(meta["completed_at"])
        if meta["state"] == "complete" and completed <= cutoff:
            choices.append((completed, str(path), meta))
    if not choices:
        raise ValueError("no_timely_jpx_public_receipt")
    _, name, meta = max(choices)
    path = Path(name)
    documents = {}
    for row in meta["sources"]:
        observed, available = (_stamp(row[k]) for k in ("observed_at", "available_at"))
        if (
            not observed <= available <= cutoff
            or observed.astimezone(JST).date().isoformat() < signal
        ):
            raise ValueError("stale_or_untimely_jpx_public_receipt")
        body = checked(path.parent, row["path"], row["sha256"]).read_bytes()
        documents.setdefault(row["label"], []).append((row, body))
        refs.append(
            dict(
                dataset="jpx",
                **row,
                manifest=path.relative_to(project).as_posix(),
                manifest_sha256=sha(path),
            )
        )
    ranges = []
    for label in ("supervision-history", "supervision-current"):
        if label not in documents:
            raise ValueError("jpx_supervision_receipt_missing")
        for _, body in documents[label]:
            parsed = _designations(body, history=label.endswith("history"))
            seen = {(code, start) for code, start, _ in ranges}
            ranges.extend(r for r in parsed if (r[0], r[1]) not in seen)
    blocked = {c for c, start, end in ranges if start <= target and (end is None or target < end)}
    if "ex-rights" not in documents:
        raise ValueError("jpx_ex_rights_receipt_missing")
    eligible = []
    for row, body in documents["ex-rights"]:
        match = re.search(r"/(\d{8})\.xls[x]?$", row["url"])
        if not match:
            raise ValueError("jpx_ex_rights_publication_date_missing")
        publication = datetime.strptime(match[1], "%Y%m%d").date().isoformat()
        if publication == signal:
            eligible.append((row, body))
    if len(eligible) != 1:
        raise ValueError(f"jpx_ex_rights_signal_publication_missing:{signal}")
    ex_codes = _ex_rights(
        eligible[0][1],
        target,
        signal,
        relevant_codes,
        unrelated_notes,
        other_rights,
        cash_dividends,
    )
    return blocked, ex_codes


def _designations(body, *, history):
    text = body.decode("utf-8-sig")
    if "指定年月日" not in text or (history and "解除年月日" not in text):
        raise ValueError("invalid_jpx_supervision_header")
    result = []
    for tr in re.findall(r"<tr\b[^>]*>(.*?)</tr>", text, re.S):
        fields = [
            html.unescape(re.sub(r"<[^>]+>", "", c)).strip()
            for c in re.findall(r"<td\b[^>]*>(.*?)</td>", tr, re.S)
        ]
        if not fields or not re.fullmatch(r"\d{4}/\d{2}/\d{2}", fields[0]):
            continue
        if len(fields) < (7 if history else 6) or not re.fullmatch(r"[0-9A-Z]{4}", fields[2]):
            raise ValueError("invalid_jpx_supervision_row")
        end = fields[4] if history else "-"
        if end != "-" and not re.fullmatch(r"\d{4}/\d{2}/\d{2}", end):
            raise ValueError("invalid_jpx_supervision_release")
        result.append(
            (
                fields[2] + "0",
                fields[0].replace("/", "-"),
                None if end == "-" else end.replace("/", "-"),
            )
        )
    if not result:
        raise ValueError("empty_jpx_supervision_table")
    return result


def _right_note_kinds(note, *, allow_other=False):
    # JPX's 備考 legend includes both free shares and subscription rights in
    # その他. Only a reader able to quarantine the code can accept this label.
    if allow_other and note == "その他":
        return {"other"}
    if note in EX_RIGHT_NOTES:
        return {EX_RIGHT_NOTES[note]}
    if note in NON_ACTION_NOTES:
        return set()
    parts = re.split(r"[、,，・/／＋+&＆]", note)
    if len(parts) == 1 or any(not part for part in parts):
        raise ValueError("unknown_kind:" + note)
    return set().union(*(_right_note_kinds(part, allow_other=allow_other) for part in parts))


class UnknownRights(ValueError):
    """Relevant labels that prevented confirmation, alongside known share actions."""

    def __init__(self, notes, actions):
        self.notes = notes
        self.actions = actions
        code, note = notes[0]
        super().__init__(f"jpx_ex_rights_unknown_kind:{code}:{note}")


def _ex_rights(
    body,
    target,
    publication,
    relevant_codes=None,
    unrelated_notes=None,
    other_rights=None,
    cash_dividends=None,
):
    table = pd.read_excel(io.BytesIO(body), header=None, dtype=object)
    expected = f"{int(publication[:4])}/{int(publication[5:7])}/{int(publication[8:])}公表分"
    if table.empty or str(table.iat[0, 0]).strip() != expected:
        raise ValueError("jpx_ex_rights_internal_publication_mismatch")
    coverage = re.search(
        r"(\d{4}/\d{1,2}/\d{1,2})[～〜~](\d{4}/\d{1,2}/\d{1,2})",
        str(table.iat[1, 0]).replace(" ", "").replace("　", ""),
    )
    if not coverage or not pd.Timestamp(coverage[1]) <= pd.Timestamp(target) <= pd.Timestamp(
        coverage[2]
    ):
        raise ValueError("jpx_ex_rights_target_outside_coverage")
    rows = table.apply(lambda row: [re.sub(r"\s", "", str(v)) for v in row], axis=1)
    header = [i for i, row in rows.items() if "銘柄コード" in row and "権利落日（普通取引）" in row]
    if len(header) != 1:
        raise ValueError("jpx_ex_rights_header_missing")
    names = rows[header[0]]
    code_col, date_col, note_col = (
        names.index(k) for k in ("銘柄コード", "権利落日（普通取引）", "備考")
    )
    result = set()
    unknown = []
    for _, row in table.iloc[header[0] + 1 :].iterrows():
        if row.isna().all():
            continue
        raw_code = row.iloc[code_col]
        code = (
            str(int(raw_code))
            if isinstance(raw_code, (int, float)) and pd.notna(raw_code)
            else str(raw_code).strip()
        )
        if not re.fullmatch(r"[0-9A-Z]{4}0", code):
            raise ValueError("jpx_ex_rights_invalid_code")
        date = row.iloc[date_col]
        if isinstance(date, (int, float)):
            date = pd.Timestamp("1899-12-30") + pd.Timedelta(days=date)
        date = pd.Timestamp(date)
        if pd.isna(date):
            raise ValueError("jpx_ex_rights_invalid_date")
        if date.date().isoformat() != target:
            continue
        note = re.sub(r"\s", "", str(row.iloc[note_col]))
        # A known non-action never cancels an entry. Unknown publisher labels
        # cannot be silently converted to either an action or a safe absence.
        try:
            kinds = _right_note_kinds(note, allow_other=other_rights is not None)
        except ValueError as exc:
            if relevant_codes is not None and code not in relevant_codes:
                if unrelated_notes is not None:
                    unrelated_notes.append({"code": code, "note": note})
                continue
            if unrelated_notes is None:
                raise ValueError(f"jpx_ex_rights_unknown_kind:{code}:{note}") from exc
            # Finish checking all rows so a candidate cannot mask a held security.
            unknown.append((code, note))
            continue
        # Cash distributions remain non-dilutive for the existing readers.
        if cash_dividends is not None and {"配当", "現金配当"}.intersection(
            re.split(r"[、,，・/／＋+&＆]", note)
        ):
            cash_dividends.add(code)
        if "other" in kinds:
            other_rights.setdefault(code, set()).add(note)
            if (
                unrelated_notes is not None
                and relevant_codes is not None
                and code not in relevant_codes
            ):
                unrelated_notes.append({"code": code, "note": note})
        if kinds - {"other"}:
            result.add(code)
    if unknown:
        raise UnknownRights(unknown, result)
    return result


def prepare(project, signal: str, target: str, cutoff: datetime):
    """Normalize all required-input failures to an explicit decision hold."""
    try:
        return _prepare(project, signal, target, cutoff)
    except InputUnavailable:
        raise
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        sqlite3.Error,
        duckdb.Error,
    ) as exc:
        raise InputUnavailable(f"shared_c_prepare_unavailable:{exc}") from exc


def _prepare(project, signal: str, target: str, cutoff: datetime):
    """Return the research screen's frame and both dated JSF balances at 08:15."""
    project = Path(project)
    cutoff = min(_stamp(cutoff), datetime.combine(pd.Timestamp(target).date(), time(8, 15), JST))
    refs = []
    source, sessions, bars, master = _market(project, signal, cutoff)
    calendar = source.calendar(signal, target)
    if calendar != [signal, target]:
        raise InputUnavailable("signal_target_not_adjacent_sessions", source.evidence())
    frame = _features(bars, sessions, master)
    refs.extend(source.evidence())
    failures = []
    try:
        jsf_today, jsf_prev = _credit(project, signal, target, sessions[-2], cutoff, refs)
    except (OSError, ValueError, KeyError) as exc:
        failures.append(str(exc))
    try:
        index = (
            source.table("index", sessions[-25], signal).set_index("Date").reindex(sessions[-25:])
        )
        closes = pd.to_numeric(index.C, errors="raise")
        if len(closes) != 25 or not np.isfinite(closes).all():
            raise ValueError("topix_25_sessions_missing")
        topix_ok = bool(closes.iloc[-1] > closes.mean())
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, duckdb.Error) as exc:
        topix_ok = False
        refs.append(
            dict(
                dataset="topix",
                state="unavailable",
                reason=str(exc),
                signal_date=signal,
                blocked_strategy="B1-A",
                d_screen_available=True,
            )
        )
    finally:
        refs.extend(x for x in source.evidence() if x not in refs)
    try:
        blocked, ex_codes = _public(
            project, signal, target, cutoff, refs, set(frame.loc[frame.IsEligible, "Code"])
        )
        frame["IsEligible"] &= ~frame.Code.isin(blocked)
        frame["IsExRightsDay"] = frame.Code.isin(ex_codes)
    except (OSError, ValueError, KeyError, ImportError) as exc:
        failures.append(str(exc))
    if failures:
        raise InputUnavailable(failures, refs)
    return frame, jsf_today, jsf_prev, topix_ok, ex_codes, refs


def close_frame(project, day, cutoff, tracked_codes):
    """Return evaluation inputs or an explicit hold for the account ledger."""
    try:
        return _close_frame(project, day, cutoff, tracked_codes)
    except InputUnavailable:
        raise
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        sqlite3.Error,
        duckdb.Error,
    ) as exc:
        raise InputUnavailable(f"shared_c_close_unavailable:{exc}") from exc


def _close_frame(project, day, cutoff, tracked_codes):
    """Post-close evaluation only. No opening decision is made from this frame."""
    cutoff = _stamp(cutoff)
    if cutoff.astimezone(JST) < datetime.combine(pd.Timestamp(day).date(), time(16, 30), JST):
        raise InputUnavailable("close_frame_requires_post_close_cutoff")
    source, sessions, bars, master = _market(Path(project), day, cutoff)
    result = _features(bars, sessions, master)
    result = result.loc[result.Code.isin(set(tracked_codes))].copy()
    missing = set(tracked_codes) - set(result.Code)
    if missing:
        raise InputUnavailable(
            "tracked_close_missing:" + ",".join(sorted(missing)), source.evidence()
        )
    prices = result[["Open", "High", "Low", "Close"]]
    partial = prices.isna().any(axis=1) & ~prices.isna().all(axis=1)
    invalid = (~np.isfinite(prices).all(axis=1) & ~prices.isna().all(axis=1)) | partial
    invalid |= prices.notna().all(axis=1) & (
        prices.le(0).any(axis=1)
        | result.High.lt(result.Low)
        | result.High.lt(result.Open)
        | result.High.lt(result.Close)
        | result.Low.gt(result.Open)
        | result.Low.gt(result.Close)
    )
    if invalid.any():
        raise InputUnavailable(
            "tracked_close_invalid:" + ",".join(result.loc[invalid, "Code"]), source.evidence()
        )
    result.attrs["refs"] = source.evidence()
    result.attrs["no_trade_codes"] = result.loc[prices.isna().all(axis=1), "Code"].tolist()
    return result
