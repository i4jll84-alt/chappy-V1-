"""Paper fills from retained, timestamped Rakuten RSS observations; never places orders."""

import hashlib
import json
import math
import re
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta

from . import c500_mufg as shared

MODEL = "rakuten_rss_board_v1"
PREFIX = "c500_rakuten"


def board_accounts(project):
    path = project / "config/forward-plans.json"
    if not path.is_file():
        return []
    return [
        p["id"]
        for p in json.loads(path.read_bytes())["plans"]
        if p.get("adapter") == "plan_c500"
        and p.get("stage") == "active"
        and p.get("execution_model") == MODEL
    ]


def enabled(project):
    return bool(
        board_accounts(project)
        or _shared_enabled(project)
        or (project / "config/plan-e-v2.json").is_file()
        or (project / "config/plan-e-v3.json").is_file()
        or (project / "config/plan-e-v3-cap980.json").is_file()
        or (project / "config/plan-e-v1.json").is_file()
    )


def _shared_enabled(project):
    path = project / "config/forward-plans.json"
    plans = json.loads(path.read_bytes())["plans"] if path.is_file() else []
    return any(
        p.get("adapter") == "shared_c_forward"
        and p.get("stage") == "active"
        and p.get("execution_model") == "shared_c_rakuten_paper_v1"
        for p in plans
    )


def _pending(decision):
    return [
        p
        for p in decision.get("native", {}).get("pending_orders", [])
        if p.get("target_trade_date") == decision["target"]
        and p.get("status") in {"OPEN", "PARTIAL", "PARTIALLY_FILLED"}
    ]


def watch_codes(decision):
    native = decision.get("native", {})
    codes = [p["code5"] for p in native.get("positions", [])]
    codes += [p["code5"] for p in _pending(decision)]
    codes += [p["コード5桁"] for p in decision.get("orders", [])]
    codes += [p["code"] for p in decision.get("picks", [])]
    codes += [p["code"] for p in decision.get("ranked", [])]
    if any(not isinstance(c, str) or not re.fullmatch(r"[0-9][0-9A-Z]{3}0", c) for c in codes):
        raise ValueError("c500_rakuten_invalid_board_symbol")
    return list(dict.fromkeys(c[:4] for c in codes))


def capture_codes(project, day):
    """All frozen accounts' holdings/orders first, then all ranked candidates; no cap."""
    decisions = []
    for account in board_accounts(project):
        path = project / "data/plan-forward/accounts" / account / "sessions" / day / "decision.json"
        if not path.is_file():
            continue
        decision = json.loads(path.read_bytes())
        if decision.get("target") != day or decision.get("strategy") != "c500-topix25-sector3-v1":
            raise ValueError("c500_rakuten_capture_decision_mismatch")
        # Validate the complete symbol set before selecting its priority order.
        watch_codes(decision)
        decisions.append(decision)
    urgent, candidates = [], []
    for decision in decisions:
        native = decision.get("native", {})
        urgent += [p["code5"][:4] for p in native.get("positions", [])]
        urgent += [p["code5"][:4] for p in _pending(decision)]
        urgent += [p["コード5桁"][:4] for p in decision.get("orders", [])]
        urgent += [p["code"][:4] for p in decision.get("picks", [])]
        candidates += [p["code"][:4] for p in decision.get("ranked", [])]
    if _shared_enabled(project):
        from .shared_c_forward import watch_codes as shared_codes

        extra = shared_codes(project, day)
        if any(not isinstance(c, str) or not re.fullmatch(r"[0-9][0-9A-Z]{3}0", c) for c in extra):
            raise ValueError("shared_c_invalid_board_symbol")
        urgent.extend(c[:4] for c in extra)
    from . import plan_e_sor

    if plan_e_sor.active(day) and (project / "config/plan-e-v2.json").is_file():
        return list(dict.fromkeys([*urgent, *candidates]))
    if (project / "config/plan-e-v2.json").is_file():
        from .plan_e_v2.forward import watch_codes as current_codes

        urgent.extend(current_codes(project, day))
    elif (project / "config/plan-e-v1.json").is_file():
        from .plan_e_forward import watch_codes as plan_e_codes

        urgent.extend(plan_e_codes(project, day))
    if (project / "config/plan-e-v3.json").is_file():
        from .plan_e_v3.forward import watch_codes as margin_codes

        urgent.extend(margin_codes(project, day))
    if (project / "config/plan-e-v3-cap980.json").is_file():
        from .plan_e_v3_cap980.forward import watch_codes as capped_codes

        urgent.extend(capped_codes(project, day))
    return list(dict.fromkeys([*urgent, *candidates]))


def _date(value):
    # Excel Value2 may retain a genuine date serial; never coerce strings/errors.
    if type(value) in (int, float) and 36526 <= value <= 73000 and int(value) == value:
        return (date(1899, 12, 30) + timedelta(days=int(value))).isoformat()
    if not isinstance(value, str):
        return None
    for fmt in ("%Y/%m/%d", "%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _event(fields, key, day, at):
    """Detailed RSS timestamps are HH:MM:SS. No invented seconds or source dates."""
    value = fields.get(key)
    if type(value) in (int, float) and math.isfinite(value) and 0 <= value < 1:
        # Detailed fields carry seconds. Accept integral seconds represented by
        # Excel's binary fractional day, without inventing missing minute seconds.
        seconds = value * 86400
        if not math.isclose(seconds, round(seconds), abs_tol=1e-5, rel_tol=0):
            return None
        value = (datetime(2000, 1, 1) + timedelta(seconds=round(seconds))).strftime("%H:%M:%S")
    if not isinstance(value, str) or not re.fullmatch(r"\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?", value):
        return None
    try:
        event = datetime.combine(
            datetime.fromisoformat(day).date(), time.fromisoformat(value), shared.JST
        )
    except ValueError:
        return None
    return event.isoformat() if shared.session(event, day) and event <= at else None


def _identity(value, symbol):
    if isinstance(value, str):
        return value == symbol
    return symbol.isdigit() and type(value) in (int, float) and value == int(symbol)


def _normalize(fields, symbol, day, at):
    capture = fields.get("_capture")
    if (
        not isinstance(capture, dict)
        or capture.get("requested_symbol") != symbol + ".T"
        or not _identity(fields.get("銘柄コード"), symbol)
        or fields.get("市場コード") != "T"
    ):
        raise ValueError("c500_rakuten_board_identity")
    errors = capture.get("error_fields")
    errors_known = isinstance(errors, list) and all(isinstance(k, str) for k in errors)
    errors = set(errors) if errors_known else set()
    if errors & {"銘柄コード", "市場コード"}:
        raise ValueError("c500_rakuten_board_identity")
    ready = (
        capture.get("formula_verified") is True
        and capture.get("excel_ready") is True
        and capture.get("calculation_done") is True
        and errors_known
        and capture.get("subscription_changed") is not True
    )
    market_day = _date(fields.get("現在日付"))
    date_trusted = "現在日付" not in errors and errors_known
    today = date_trusted and market_day == day

    def cell(key):
        # A collector error is authoritative even if the retained raw looks numeric.
        return fields.get(key) if ready and today and key not in errors else None

    # Unknown current-day observations cannot disappear during replay once a
    # trade may have occurred. Prior-day and genuinely not-yet-opened rows may.
    possible_event = any(
        shared.positive(fields.get(field)) and _event(fields, field + "詳細時刻", day, at)
        for field in ("始値", "安値", "現在値")
    )
    relevant_event = possible_event and (
        market_day == day or not date_trusted or market_day is None
    )
    issue = None
    if relevant_event and not ready:
        issue = "snapshot_unverified"
    elif relevant_event and not today:
        issue = "market_date_unverified"
    board = {
        "Symbol": symbol,
        "Exchange": 1,
        "_rss_event_seen": bool(relevant_event),
        "_rss_replay_issue": issue,
    }
    for dest, field in (("OpeningPrice", "始値"), ("LowPrice", "安値"), ("CurrentPrice", "現在値")):
        board[dest] = cell(field)
        board[dest + "Time"] = (
            _event(fields, field + "詳細時刻", day, at)
            if cell(field + "詳細時刻") is not None
            else None
        )
    # Available non-special flags are blank but cannot rule out K. Require
    # captured cells and live, verified formulas, never .get(..., "").
    ordinary = all(
        isinstance(cell(key), str) and not cell(key).strip()
        for key in ("特別買気配フラグ", "特別売気配フラグ")
    )
    for dest, side in (("Buy1", "買"), ("Sell1", "売")):
        field = "最良" + side + "気配"
        board[dest] = dict(
            Price=cell(field + "値"),
            Qty=cell(field + "数量"),
            Time=_event(fields, field + "詳細時刻", day, at)
            if cell(field + "詳細時刻") is not None
            else None,
        )
    flags = [cell(key) for key in ("特別買気配フラグ", "特別売気配フラグ")]
    board["_rss_special"] = any(isinstance(value, str) and bool(value.strip()) for value in flags)
    board["_rss_non_special"] = ordinary
    return board


def quote_policy(project):
    path = project / "config/forward-plans.json"
    cfg = json.loads(path.read_bytes()) if path.is_file() else {}
    value = cfg.get("rakuten_board", {}).get("ordinary_quote_policy", "strict")
    if value not in {"strict", "observed_non_special"}:
        raise ValueError("c500_rakuten_invalid_quote_policy")
    return value


def displayed(board, at, *, policy="strict"):
    if not board.get("_rss_non_special"):
        return None
    levels = []
    for field in ("Buy1", "Sell1"):
        level = board[field]
        when = shared.timestamp(level.get("Time"))
        if not (
            shared.session(when, at.date().isoformat())
            and shared.same_trading_period(when, at)
            and timedelta(0) <= at - when <= shared.MAX_AGE
            and shared.positive(level.get("Price"))
            and shared.positive(level.get("Qty"))
            and float(level["Qty"]).is_integer()
        ):
            return None
        levels.append((float(level["Price"]), int(level["Qty"])))
    if levels[0][0] > levels[1][0]:
        return None
    if policy == "strict":
        raise ValueError("c500_rakuten_quote_condition_unverified")
    return levels


def snapshots(project, day, code, *, policy=None, include_close=False):
    policy = quote_policy(project) if policy is None else policy
    path = project / "data/rss-panel/research.sqlite"
    start = datetime.combine(datetime.fromisoformat(day).date(), time(), shared.JST)
    end = start + timedelta(days=1)
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            rows = db.execute(
                "SELECT id,known_at,fields_json FROM rakuten_board_samples "
                "WHERE symbol=? AND known_at>=? AND known_at<? ORDER BY known_at,id",
                (code[:4], start.astimezone(UTC).isoformat(), end.astimezone(UTC).isoformat()),
            )
            for seq, known_at, raw in rows:
                at = shared.timestamp(known_at)
                # Closing-auction prints arrive after their 15:30 event timestamp.
                # Existing callers keep the intraday-only receipt window.
                closing_window = (
                    include_close
                    and at is not None
                    and at.date().isoformat() == day
                    and time(15, 30) < at.time() <= time(15, 35)
                )
                if not shared.session(at, day) and not closing_window:
                    continue
                ref = dict(
                    source=MODEL,
                    sample_id=seq,
                    known_at=at.isoformat(),
                    sha256=hashlib.sha256(raw.encode("utf-8")).hexdigest(),
                    ordinary_condition="unverified",
                    ordinary_quote_policy=policy,
                )
                try:
                    fields = json.loads(raw)
                    if not isinstance(fields, dict):
                        raise ValueError("c500_rakuten_invalid_raw")
                    board = _normalize(fields, code[:4], day, at)
                    ref["error_fields"] = fields["_capture"].get("error_fields")
                    ref["current_price_flag"] = fields.get("現在値フラグ")
                    ref["special_quote_flags"] = {
                        k: fields.get(k) for k in ("特別買気配フラグ", "特別売気配フラグ")
                    }
                    ref["quote_condition_coverage"] = fields["_capture"].get(
                        "quote_condition_coverage"
                    )
                except ValueError as exc:
                    exc.evidence = ref
                    raise
                yield at, board, ref
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        if str(exc).startswith("c500_rakuten_"):
            raise
        error = ValueError(f"c500_rakuten_data_unavailable:{code}")
        error.evidence = getattr(exc, "evidence", {})
        raise error from exc


def coverage(project, decision):
    result = {}
    policy = quote_policy(project)
    for symbol in watch_codes(decision):
        evidence = dict(source=MODEL, issue="no_received_quote", qualified=False)
        try:
            for at, board, ref in snapshots(
                project, decision["target"], symbol + "0", policy=policy
            ):
                evidence = dict(
                    ref,
                    qualified=False,
                    issue=board.get("_rss_replay_issue") or "incomplete_or_unavailable_book",
                )
                trade = shared.receipt(board, "CurrentPrice", at, decision["target"])
                if not trade or at - trade[0] > shared.MAX_AGE:
                    continue
                try:
                    levels = displayed(board, at, policy=policy)
                except ValueError:
                    evidence.update(issue="quote_condition_unverified")
                    break
                if levels:
                    evidence.update(qualified=True, issue=None)
                    break
        except ValueError as exc:
            evidence.update(getattr(exc, "evidence", {}))
            evidence.update(issue=str(exc), qualified=False)
        result[symbol] = evidence
    return result


def order(project, day, row, daily, atr, multiple, *, hard_stop_loss_pct=None):
    policy = quote_policy(project)

    def replay(source_project, source_day, code):
        for at, board, ref in snapshots(source_project, source_day, code, policy=policy):
            issue = board.get("_rss_replay_issue")
            opening = shared.receipt(board, "OpeningPrice", at, source_day)
            if issue:
                raise ValueError(f"{PREFIX}_{issue}:{code}")
            if not opening and board.get("_rss_event_seen"):
                if row["区分"].startswith("買い#") or row["区分"] == "売り(成行・寄付)":
                    raise ValueError(f"{PREFIX}_open_missing:{code}")
                threshold = float(row["指値または逆指値"])
                if any(
                    (trade := shared.receipt(board, field, at, source_day))
                    and trade[1] <= threshold
                    for field in ("LowPrice", "CurrentPrice")
                ):
                    raise ValueError(f"{PREFIX}_stop_event_open_unverified:{code}")
            yield at, board, ref

    return shared.order(
        project,
        day,
        row,
        daily,
        atr,
        multiple,
        hard_stop_loss_pct=hard_stop_loss_pct,
        snapshot_source=replay,
        displayed_source=lambda board, at: displayed(board, at, policy=policy),
        error_prefix=PREFIX,
    )
