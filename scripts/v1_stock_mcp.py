"""Read-only, local V1 projections. No broker imports, network or user-supplied SQL/paths."""

import hashlib
import json
import math
import re
import sqlite3
import stat
import sys
import time
from collections import Counter
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "data"
PLANS = {
    "E": "E_v2",
    "E_v3": "E_v3",
    "E_v3_cap980": "E_v3_cap980",
    "E_cash_first": "E_cash_first",
    "F": "F",
}
JST = timezone(timedelta(hours=9))
BOOKS = {"rss": "rss-panel", "mufg": "mufg-panel", "sor": "plan-forward/mufg-sor"}
LIMIT = 16 * 1024 * 1024


def require(condition):
    if not condition:
        raise ValueError("invalid or inconsistent source")


def checked(relative, optional=False):
    path = DATA
    require(not path.anchor.startswith(("\\\\", "//")))
    require(
        not any(
            s.casefold() == "onedrive" or s.casefold().startswith("onedrive - ") for s in path.parts
        )
    )
    parts = Path(relative).parts
    require(parts and not Path(relative).anchor and ".." not in parts)
    for i, part in enumerate(("", *parts)):
        if part:
            path = path / part
        try:
            info = path.lstat()
        except FileNotFoundError:
            if optional:
                return None
            raise
        require(
            not stat.S_ISLNK(info.st_mode)
            and not (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        )
        if i < len(parts):
            require(stat.S_ISDIR(info.st_mode))
        else:
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    return path


def content(relative, digest=None):
    path = checked(relative)
    with path.open("rb") as f:
        data = f.read(LIMIT + 1)
    require(len(data) <= LIMIT)
    if digest is not None:
        require(hashlib.sha256(data).hexdigest() == digest)
    return json.loads(data)


@contextmanager
def database(relative):
    path = checked(relative)
    # Never open an uncheckpointed WAL as immutable. Refuse recovery or missing sidecars.
    require(checked(relative + "-journal", optional=True) is None)
    wal = checked(relative + "-wal", optional=True)
    shm = checked(relative + "-shm", optional=True)
    # With no WAL, forbid SQLite from creating one. Discard results if a writer intervened.
    require(bool(wal) == bool(shm))
    before = path.stat()
    uri = path.as_uri() + "?mode=ro" + ("" if wal else "&immutable=1")
    deadline = time.monotonic() + 3
    with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("BEGIN")
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, LIMIT)
        yield db
    after = path.stat()
    require(
        (before.st_ino, before.st_mtime_ns, before.st_size)
        == (after.st_ino, after.st_mtime_ns, after.st_size)
    )
    if not wal:
        require(not checked(relative + "-wal", True) and not checked(relative + "-journal", True))


def day(value):
    require(re.fullmatch(r"\d{4}-\d{2}-\d{2}", value))
    return date.fromisoformat(value).isoformat()


def moment(value):
    t = datetime.fromisoformat(value)
    require(t.utcoffset() is not None)
    return t.astimezone(JST)


def number(x):
    return x if type(x) in (int, float) and math.isfinite(x) else None


def fields(row, keys):
    result = {}
    for key in keys.split():
        v = row.get(key)
        if isinstance(v, str) and re.fullmatch(r"[-+:.a-zA-Z0-9_]{1,64}", v):
            result[key] = v
        elif type(v) is bool:
            result[key] = v
        else:
            result[key] = number(v)
    return result


def coverage(args):
    base = "jquants/daily-snapshots/"
    start, end = date.fromisoformat(args["start"]), date.fromisoformat(args["end"])
    n = (end - start).days + 1
    require(1 <= n <= 366)
    states = Counter()
    observed = []
    gaps = []
    for i in range(n):
        key = (start + timedelta(days=i)).isoformat()
        try:
            rec = content(base + key + "/last_collection.json")
            require(rec["date"] == key)
            state = fields(rec, "state")["state"] or "invalid"
            if state == "complete" and number(rec.get("daily_rows")) is not None:
                observed.append(rec["daily_rows"])
            else:
                gaps.append(key)
        except FileNotFoundError:
            state = "no_receipt"
            gaps.append(key)
        except (OSError, KeyError, TypeError, ValueError):
            state = "invalid"
            gaps.append(key)
        states[state] += 1
    return dict(
        calendar_days=n,
        receipt_states=dict(states),
        days_to_check=gaps,
        daily_rows_sum=sum(observed) if observed else None,
        note="日足受領票。休場日も含む。欠測理由・当時の利用可否は別途照合。",
    )


def snapshot(args):
    key, code, at = args["date"], args["code"], moment(args["as_of"])
    folder = "jquants/daily-snapshots/" + key + "/"
    rec = content(folder + "last_collection.json")
    require(rec["date"] == key and rec["state"] == "complete")
    stamp = moment(rec["completed_at"])
    parts = Path(rec["daily_manifest"]).parts
    require(
        len(parts) >= 2
        and re.fullmatch(r"\d{8}T\d{6}Z-[0-9a-f]+", parts[-2])
        and parts[-1] == "manifest.json"
    )
    folder += parts[-2] + "/"
    manifest = content(folder + "manifest.json")
    require(manifest["state"] == "verified" and manifest["params"]["date"] == key)
    pages = manifest["pages"]
    require(0 < len(pages) <= 100 and not pages[-1]["has_next"])
    seen = set()
    found = None
    for i, page in enumerate(pages, 1):
        require(page["file"] == f"page-{i:03}.json" and page["has_next"] == (i < len(pages)))
        stamp = max(stamp, moment(page["observed_at"]), moment(page["available_at"]))
        if stamp > at:
            return {"status": "not_available_as_of"}
        require(re.fullmatch("[0-9a-f]{64}", page["sha256"]))
        rows = content(folder + page["file"], page["sha256"])["data"]
        require(len(rows) == page["rows"])
        for row in rows:
            require(row["Date"] == key and row["Code"] not in seen)
            seen.add(row["Code"])
            if row["Code"] == code + "0":
                found = row
    require(len(seen) == rec["daily_rows"] == manifest["rows"])
    values = [number(found.get(k)) for k in ("O", "H", "L", "C")] if found else []
    move = amplitude = None
    if values and all(v is not None and v > 0 for v in values):
        op, hi, lo, close = values
        require(lo <= min(op, close) <= max(op, close) <= hi)
        move = round(100 * (close / op - 1), 5)
        amplitude = round(100 * (hi - lo) / op, 5)
    return dict(
        status="recorded" if found else "no_match",
        available_at=stamp.isoformat(),
        generation=parts[-2],
        open_close_pct=move,
        range_over_open_pct=amplitude,
    )


def orderbook(args):
    source, code, at = args["source"], args["code"], moment(args["as_of"])
    start = at.replace(hour=0, minute=0, second=0, microsecond=0)
    rss = source == "rss"
    query = (
        "SELECT id,known_at,fields_json FROM rakuten_board_samples WHERE symbol=? "
        if rss
        else "SELECT id,known_at,quality FROM samples WHERE operation='board' AND symbol=? "
    )
    with database(BOOKS[source] + "/research.sqlite") as db:
        # Early rows and newer rows can use different UTC offsets in the same DB.
        # Use the symbol/time index within each offset, then compare actual instants.
        candidates = []
        for zone in (UTC, JST):
            lower = start.astimezone(zone).isoformat()
            upper = at.astimezone(zone).isoformat(timespec="microseconds")
            row = db.execute(
                query + "AND known_at>=? AND known_at<=? AND substr(known_at,-6)=? "
                "ORDER BY known_at DESC,id DESC LIMIT 1",
                (code, lower, upper, upper[-6:]),
            ).fetchone()
            if row:
                candidates.append(row)
        if not candidates:
            return {"status": "missing"}
        sample, known, meta = max(candidates, key=lambda row: (moment(row[1]), row[0]))
        received = moment(known)
        require(start <= received <= at)
        if rss:
            cells = json.loads(meta)
            levels = [
                (number(cells.get(f"最良{s}気配値")), number(cells.get(f"最良{s}気配数量")))
                for s in ("買", "売")
            ]
            quality = "rss_unverified"
        else:
            book = {
                side: (number(p), number(q))
                for side, p, q in db.execute(
                    "SELECT side,price,quantity FROM levels WHERE sample=? AND depth=1", (sample,)
                )
            }
            levels = [book.get(side, (None, None)) for side in ("Buy", "Sell")]
            quality = "observed_book" if meta == "observed_book" else "unverified"
    bid, ask = levels
    valid = all(v is not None and v > 0 for pair in levels for v in pair) and ask[0] >= bid[0]
    return dict(
        status=quality if valid else "incomplete_or_crossed",
        age_seconds=(at - received).total_seconds(),
        known_at=received.isoformat(),
        spread_bps=round(20000 * (ask[0] - bid[0]) / (ask[0] + bid[0]), 4) if valid else None,
        both_sides_positive=valid,
        execution_verified=False,
    )


def supply(args):
    record = content("irbank_jsf/" + args["code"] + ".json")
    require(str(record["code"]) == args["code"])
    row = record["days"].get(args["date"])
    if not row:
        return dict(status="missing")
    require(row["date"] == args["date"])
    loan, stock = number(row["loan_balance"]), number(row["stock_loan_balance"])
    return dict(
        status="historical_only",
        usable_as_of=None,
        net_balance=loan - stock if None not in (loan, stock) else None,
        loan_to_stock_ratio=round(loan / stock, 5) if loan is not None and stock else None,
        note="日証金の履歴。受領時刻と当時の規制は未照合。",
    )


def disclosures(args):
    with database("irbank_jsf/disclosures/archive.sqlite") as db:
        rows = db.execute(
            """SELECT d.state, d.metadata, b.receipt FROM document_codes c
            JOIN documents d ON d.doc_id=c.doc_id LEFT JOIN bodies b ON b.doc_id=c.doc_id
            WHERE c.code=?""",
            (args["code"],),
        )
        states = Counter()
        available = undated = 0
        for state, meta, receipt in rows:
            m = json.loads(meta)
            if not m.get("filing_date"):
                undated += 1
                continue
            if m["filing_date"] != args["date"]:
                continue
            states[
                state
                if state in ("complete", "pending", "empty", "error", "quarantined")
                else "other"
            ] += 1
            if receipt and json.loads(receipt).get("retrieved_at"):
                available += 1
    return dict(
        status="matches" if states else "no_record",
        by_state=dict(states),
        with_receipt=available,
        undated_for_code=undated,
        historical_availability_verified=False,
    )


def plan_status(args):
    base = "plan-forward/"
    common = any(checked(path, True) for path in (base + "STOP", "swing-forward/STOP"))
    plans = {}
    for key, folder in PLANS.items():
        root = base + "accounts/" + folder + "/"
        stopped = common or checked(root + "STOP", True) is not None
        try:
            rec = content(root + ("status.json" if key == "F" else "batch-status.json"))
            plans[key] = dict(
                fields(
                    rec,
                    "status checked_at last_mark last_decision decision_recorded_at "
                    "halt_active gate_errors missed d_candidates v_candidates",
                ),
                stop_file=stopped,
            )
        except (OSError, TypeError, ValueError, AttributeError):
            plans[key] = dict(status="missing_or_invalid", stop_file=stopped)
    return dict(saved_only=True, plans=plans)


def packet():
    latest = content("forward-reports/latest.json")
    key, uid = day(latest["asof"]), latest["publication_id"]
    require(
        re.fullmatch("[0-9a-f]{64}", uid) and re.fullmatch("[0-9a-f]{64}", latest["packet_sha256"])
    )
    doc = content(
        "forward-reports/runs/" + key + "/" + uid + "/packet.json", latest["packet_sha256"]
    )
    require(doc["asof"] == key and doc["status"] == latest["status"])
    require(set(doc["active_plan_ids"]) == set(doc["plans"]) and set(doc["plans"]) <= set(PLANS))
    require(len(doc["active_plan_ids"]) == len(doc["plans"]))
    require(all(row["id"] == key for key, row in doc["plans"].items()))
    return doc


def strategy_report(args):
    doc = packet()
    rows = {}
    for key in PLANS:
        if key not in doc["plans"]:
            rows[key] = {"status": "not_in_packet"}
            continue
        item = doc["plans"][key]
        period = (item.get("periods") or {}).get("inception") or {}
        rows[key] = dict(
            fields(
                item,
                "status history_status next_plan_status version start "
                "realized_jpy unrealized_jpy nav",
            ),
            inception=fields(
                period,
                "effective_start end trade_count return_pct "
                "max_drawdown_pct topix_return_pct partial short_history",
            ),
        )
    return dict(
        asof=doc["asof"], status=doc["status"], basis="paper_realized_inception", plans=rows
    )


def trades(args):
    doc = packet()
    item = doc["plans"].get(args["account"], {})
    require(args["start"] <= args["end"] <= doc["asof"])
    if item.get("history_status") != "complete" or not isinstance(item.get("closed_trades"), list):
        return dict(status="history_unavailable")
    require(args["start"] >= day(item["start"]))
    rows = [t for t in item["closed_trades"] if args["start"] <= day(t["exit_date"]) <= args["end"]]
    values = [number(t["net"]) for t in rows]
    require(None not in values)
    return dict(
        status="paper_closed_only",
        asof=doc["asof"],
        count=len(rows),
        net_yen=math.fsum(values),
        wins=sum(v > 0 for v in values),
        losses=sum(v < 0 for v in values),
        breakeven=values.count(0),
    )


def audit(args):
    raw = content("offline-verification/stock-audit/" + args["study"] + ".json")
    require(raw["study"] == args["study"])
    return audit_study(raw)


def audit_study(doc):
    """Check a predeclared family. No backtest or trading-system imports."""
    ids = doc["candidate_ids"]
    require(isinstance(ids, list) and 0 < len(ids) <= 10000 and len(set(ids)) == len(ids))
    require(all(isinstance(i, str) and i for i in ids))
    trials = doc["trials"]
    require(isinstance(trials, list) and len(trials) <= 10000)
    completed = {}
    issues = Counter()
    if doc.get("preregistered") is not True or doc.get("holdout_reused") is not False:
        issues["exploratory_or_unknown"] += 1
    if doc.get("point_in_time_verified") is not True:
        issues["point_in_time_unverified"] += 1
    if doc.get("all_periods_included") is not True:
        issues["coverage_unverified"] += 1
    seen = set()
    family = set(ids)
    for trial in trials:
        key = trial["id"]
        if key not in family or key in seen:
            issues["extra_or_duplicate"] += 1
        seen.add(key)
        if trial.get("status") != "complete":
            issues["incomplete"] += 1
            continue
        if (
            trial.get("slippage_bps_per_side") != 10
            or trial.get("fees_once") is not True
            or (trial.get("margin_interest") not in ("once", "not_applicable"))
        ):
            issues["costs_unverified"] += 1
        if trial.get("paired_out_of_sample") is not True or (
            trial.get("serial_dependence_accounted") is not True
        ):
            issues["test_design_unverified"] += 1
        p = number(trial.get("p_value"))
        if p is None or not 0 <= p <= 1:
            issues["unusable_p_value"] += 1
            continue
        completed[key] = p
    if set(ids) - seen:
        issues["missing"] += len(set(ids) - seen)
    alpha = number(doc.get("alpha"))
    require(alpha is not None and 0 < alpha < 1)
    count = None
    if not issues:
        count = 0
        for index, p in enumerate(sorted(completed.values())):
            if p > alpha / (len(ids) - index):
                break
            count += 1
    return dict(
        status="review_required" if issues else "summary_checked",
        family=len(ids),
        reported=len(trials),
        flags=dict(issues),
        alpha=alpha,
        holm_rejections=count,
        note="入力申告を点検。元の時系列・p値は未再計算。戦略採用の判定は行わない。",
    )


TOOLS = {
    "get_data_coverage": (coverage, "start end", "日足受領状況を暦日別に集計。最長366日。"),
    "get_market_snapshot": (snapshot, "code date as_of", "指定日時までに受領した日足の1銘柄分。"),
    "get_orderbook": (
        orderbook,
        "source code as_of",
        "当日直近の受信板の鮮度とスプレッド。約定は未検証。",
    ),
    "get_supply_demand": (supply, "code date", "日証金の履歴残高。当時の利用可否は別途検証。"),
    "get_disclosures": (disclosures, "code date", "指定銘柄・提出日のIRBANK文書収録件数。"),
    "get_plan_status": (plan_status, "", "E各口座・Fの保存状態とSTOPの有無。"),
    "get_trade_history": (trades, "account start end", "保存済み仮想決済の期間集計。"),
    "compare_strategies": (strategy_report, "", "最新レポートから全口座を各開始来で比較。"),
    "audit_backtest": (audit, "study", "専用の検証要約を照合。実行、条件変更、採用判断なし。"),
}

PROPERTIES = {
    "source": {"enum": list(BOOKS)},
    "account": {"enum": list(PLANS)},
    "code": {"pattern": "^[0-9][0-9A-Z][0-9][0-9A-Z]$"},
    "study": {"pattern": "^[a-z0-9][a-z0-9_-]{0,47}$"},
    "as_of": {"format": "date-time", "description": "ISO 8601 with UTC offset"},
    **{field: {"format": "date"} for field in ("date", "start", "end")},
}


def catalog():
    tools = []
    for name, (_, params, description) in TOOLS.items():
        keys = params.split()
        props = {k: dict(type="string", **PROPERTIES[k]) for k in keys}
        tools.append(
            dict(
                name=name,
                description=description,
                inputSchema=dict(
                    type="object", properties=props, required=keys, additionalProperties=False
                ),
                annotations=dict(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
            )
        )
    return tools


def invoke(name, args):
    require(isinstance(name, str) and name in TOOLS and isinstance(args, dict))
    call, params, _ = TOOLS[name]
    require(set(args) == set(params.split()))
    for k, v in args.items():
        require(isinstance(v, str) and len(v) <= 64)
        spec = PROPERTIES[k]
        if "enum" in spec:
            require(v in spec["enum"])
        if "pattern" in spec:
            require(re.fullmatch(spec["pattern"], v))
        if spec.get("format") == "date":
            day(v)
        if k == "as_of":
            moment(v)
        if k == "study":
            require(v not in {"con", "prn", "aux", "nul"} and not re.fullmatch(r"(com|lpt)\d", v))
    return call(args)


def dispatch(msg):
    if (
        not isinstance(msg, dict)
        or msg.get("jsonrpc") != "2.0"
        or not isinstance(msg.get("method"), str)
    ):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid request"},
        }
    if "id" not in msg:
        return None
    reply = {"jsonrpc": "2.0", "id": msg["id"]}
    method = msg["method"]
    params = msg.get("params", {})
    if not isinstance(params, dict):
        return dict(reply, error=dict(code=-32602, message="Invalid parameters"))
    if method == "initialize":
        supported = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
        v = params.get("protocolVersion")
        result = dict(
            protocolVersion=v if v in supported else supported[0],
            capabilities={"tools": {"listChanged": False}},
            serverInfo={"name": "v1-stock", "version": "1.0.0"},
        )
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": catalog()}
    elif method == "tools/call":
        try:
            payload = invoke(params["name"], params.get("arguments", {}))
            data = json.dumps(payload, ensure_ascii=False, allow_nan=False)
            require(len(data.encode()) < 32768)
            result = dict(content=[dict(type="text", text=data)], isError=False)
        except (
            KeyError,
            ValueError,
            TypeError,
            IndexError,
            OverflowError,
            AttributeError,
            RecursionError,
            sqlite3.Error,
            OSError,
        ):
            result = dict(
                content=[dict(type="text", text="入力または保存記録が未確認。判定保留。")],
                isError=True,
            )
    else:
        return dict(reply, error=dict(code=-32601, message="Method not found"))
    return dict(reply, result=result)


def main():
    stream = sys.stdin.buffer
    while line := stream.readline(65537):
        if len(line) > 65536:
            return
        try:
            reply = dispatch(json.loads(line))
        except (ValueError, RecursionError):
            reply = dict(jsonrpc="2.0", id=None, error=dict(code=-32700, message="Parse error"))
        if reply is not None:
            print(json.dumps(reply, ensure_ascii=True, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    main()
