"""Rebuildable, read-only Plan E monitoring from the SQLite source journal.

Ratios are fractions, drawdowns are percent, costs are adverse-positive bp.
``market_slip_bp`` uses the market reference; ``theory_slip_bp`` uses the
frozen 10bp execution theory. Only the former plus observed commissions is
compared with 30/50bp. Neither metric proves a real broker execution.
"""

import csv
import io
import json
import math
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from trading_system.plan_schedule import EVENING_CHECK
from trading_system.research import sor_exits
from trading_system.storage.store import atomic_write

JST = ZoneInfo("Asia/Tokyo")

DAILY = """trade_date valuation_status review_reason nav cash investment_ratio cash_ratio
    d_position_count v_position_count d_market_value v_market_value drawdown_pct
    halt_ref_drawdown_pct risk_state halt_active jsf_ready_at_0815 jsf_status
    jsf_d_skip_status jsf_matched_count d_raw_signal_count d_excluded_by_jsf_restrict
    board_missing_hold_count freshness_hold_count special_quote_hold_count
    quantity_hold_count unclassified_hold_count quality_scope order_count pending_order_count
    filled_order_count
    market_slip_bp theory_slip_bp total_cost_bp cost_status resume_count""".split()
ORDERS = """trade_date order_id strategy side session_type code valuation_status
    fill_status reason order_qty filled_qty ref_price limit_price exec_price board_quote_price
    board_quote_qty commission_yen event_at known_at paper_only cost_status theory_price
    market_notional_yen market_slip_yen market_slip_bp theory_slip_bp total_cost_yen
    total_cost_bp""".split()
COSTS = """period_type period start_date end_date day_count unresolved_day_count
    filled_order_count costed_order_count missing_cost_order_count pending_order_count
    market_notional_yen
    market_slip_yen commission_yen total_cost_yen market_slip_bp theory_slip_bp
    total_cost_bp cost_status cost_band""".split()
ALERTS = "trade_date severity code scope value threshold message".split()
FILES = {
    "daily": ("monitor_daily.csv", DAILY),
    "orders": ("monitor_orders.csv", ORDERS),
    "costs": ("monitor_costs.csv", COSTS),
    "alerts": ("monitor_alerts.csv", ALERTS),
}


def _number(value, positive=False):
    return type(value) in (int, float) and math.isfinite(value) and (not positive or value > 0)


def _load(db, table):
    # Names are internal constants; intentionally no access to the mutable state table.
    return {
        day: json.loads(body)
        for day, body in db.execute(f"SELECT day,body FROM {table} ORDER BY day")
    }


def _order(day, raw, confirmed, cfg):
    row = dict(raw, trade_date=day, valuation_status="CONFIRMED" if confirmed else "PENDING_REVIEW")
    row.update(
        {
            k: None
            for k in (
                "theory_price",
                "market_notional_yen",
                "market_slip_yen",
                "market_slip_bp",
                "theory_slip_bp",
                "total_cost_yen",
                "total_cost_bp",
            )
        }
    )
    row["cost_status"] = "PENDING_REVIEW" if not confirmed else "INCOMPLETE"
    if not confirmed:
        return row
    if raw.get("fill_status") == "PENDING_BOARD":
        row["cost_status"] = "PENDING_BOARD"
        return row
    qty = raw.get("filled_qty")
    if qty == 0:
        row["cost_status"] = "NO_FILL"
        return row
    ref, px, charge = raw.get("ref_price"), raw.get("exec_price"), raw.get("commission_yen")
    if not (_number(qty, True) and _number(ref, True) and _number(px, True)):
        return row
    side = raw.get("side")
    if side not in {"BUY", "SELL"}:
        return row
    sign = 1 if side == "BUY" else -1
    notional = ref * qty
    slip = sign * (px - ref) * qty
    row.update(
        market_notional_yen=notional, market_slip_yen=slip, market_slip_bp=slip / notional * 10000
    )
    if side == "BUY":
        limit = raw.get("limit_price")
        theory = min(ref * (1 + cfg["reference_buy_slip"]), limit) if _number(limit, True) else None
    else:
        theory = ref * (1 - cfg["reference_sell_slip"])
    if _number(theory, True):
        row.update(theory_price=theory, theory_slip_bp=sign * (px / theory - 1) * 10000)
    if _number(charge) and charge >= 0:
        row.update(
            total_cost_yen=slip + charge,
            total_cost_bp=(slip + charge) / notional * 10000,
            cost_status="COMPLETE",
        )
    return row


def _weighted(rows, field):
    eligible = [
        r for r in rows if _number(r.get(field)) and _number(r.get("market_notional_yen"), True)
    ]
    if not eligible:
        return None
    return sum(r[field] * r["market_notional_yen"] for r in eligible) / sum(
        r["market_notional_yen"] for r in eligible
    )


def _cost(rows, unresolved):
    # Never mix provisional fills from an atomic rejected close into actual costs.
    filled = [
        r
        for r in rows
        if r["valuation_status"] == "CONFIRMED" and _number(r.get("filled_qty"), True)
    ]
    costed = [r for r in filled if r["cost_status"] == "COMPLETE"]
    missing = len(filled) - len(costed)
    pending = sum(r["cost_status"] in {"PENDING_BOARD", "PENDING_REVIEW"} for r in rows)
    amount = sum(r["market_notional_yen"] for r in costed)
    slip = sum(r["market_slip_yen"] for r in costed)
    fees = sum(r["commission_yen"] for r in costed)
    bp = (slip + fees) / amount * 10000 if amount else None
    return dict(
        filled_order_count=len(filled),
        costed_order_count=len(costed),
        missing_cost_order_count=missing,
        pending_order_count=pending,
        market_notional_yen=amount,
        market_slip_yen=slip if costed else None,
        commission_yen=fees if costed else None,
        total_cost_yen=slip + fees if costed else None,
        market_slip_bp=_weighted(filled, "market_slip_bp"),
        theory_slip_bp=_weighted(filled, "theory_slip_bp"),
        total_cost_bp=bp,
        cost_status="PARTIAL"
        if unresolved or missing or pending
        else "COMPLETE"
        if filled
        else "NO_FILLS",
        cost_band=None
        if bp is None
        else "CRITICAL_50BP"
        if bp >= 50
        else "REVIEW_30BP"
        if bp >= 30
        else "BELOW_30BP",
    )


def _quality(review, confirmed, orders):
    keys = [
        "board_missing_hold_count",
        "freshness_hold_count",
        "special_quote_hold_count",
        "quantity_hold_count",
        "unclassified_hold_count",
    ]
    result = dict.fromkeys(keys, 0 if confirmed or review is not None else None)
    rules = (
        (
            "board_missing_hold_count",
            (
                "no_received_board",
                "event_book_missing",
                "closing_book_missing",
                "opening_receipt_missing",
                "opening_volume_unverified",
                "incomplete_board",
            ),
        ),
        (
            "freshness_hold_count",
            (
                "stale",
                "freshness",
                "quote_too_old",
                "snapshot_unverified",
                "market_date_unverified",
            ),
        ),
        (
            "special_quote_hold_count",
            ("special_quote", "special_flag", "special_bid", "special_ask"),
        ),
        (
            "quantity_hold_count",
            (
                "depth_insufficient",
                "insufficient_depth",
                "quantity_insufficient",
                "opening_volume_insufficient",
                "sell_quantity_unavailable",
                "quantity_missing",
            ),
        ),
    )

    def category(reason):
        return next(
            (key for key, tokens in rules if any(token in reason for token in tokens)), keys[-1]
        )

    # Each instruction has exactly one category, even if its reason repeats.
    # PARTIAL and MISSED_LIQUIDITY explicitly establish insufficient depth.
    for row in orders:
        if row.get("fill_status") in {"PARTIAL", "MISSED_LIQUIDITY"}:
            result["quantity_hold_count"] += 1
        elif row.get("fill_status") == "PENDING_BOARD":
            result[category(str(row.get("reason", "")))] += 1
    if review is not None:
        # An atomic rejected close retains only the first exception. Count the
        # affected pending instructions, not the raw snapshot references.
        pending = [
            r
            for r in orders
            if r.get("fill_status") != "PENDING_BOARD"
            and (r.get("fill_status") is None or r.get("filled_qty") is None)
        ]
        if pending or not any(result.values()):
            result[category(str(review.get("reason", "")))] += max(1, len(pending))
    return dict(
        result,
        quality_scope="RECORDED_REASONS_ONLY"
        if confirmed or review is not None
        else "NOT_OBSERVED",
    )


def _alert(day, severity, code, scope, value, threshold, message):
    return dict(
        trade_date=day,
        severity=severity,
        code=code,
        scope=scope,
        value=value,
        threshold=threshold,
        message=message,
    )


def before_evening(day, now):
    local = now.astimezone(JST)
    return day == local.date().isoformat() and time(8, 15) <= local.time() < EVENING_CHECK


def routine_wait(latest, decision, now):
    """Only a verified, timely decision can make today's unvalued close routine."""
    day = latest["trade_date"]
    if latest["valuation_status"] != "AWAITING_CLOSE" or not before_evening(day, now):
        return False
    try:
        recorded = datetime.fromisoformat(decision["recorded_at"])
    except (KeyError, TypeError, ValueError):
        return False
    if recorded.tzinfo is None or recorded > now:
        return False
    stamp = recorded.astimezone(JST)
    return (
        stamp.date().isoformat() == day == decision.get("target")
        and time(8, 15) <= stamp.time() < time(9)
        and decision.get("prospective") is True
        and decision.get("d_ready") is True
        and decision.get("v_ready") is True
        and decision.get("halt_at_decision") is False
        and decision.get("errors") == []
        and latest["jsf_ready_at_0815"] is True
        and decision["gate"].get("batch_error_count") == 0
    )


def _display_messages(active, close):
    """Explain one confirmed board hold while retaining both audit alerts."""
    messages = [a["message"] for a in active]
    orders = (close or {}).get("orders", [])
    if len(orders) != 1 or {a["code"] for a in active} != {"COST_INCOMPLETE", "EXECUTION_QUALITY"}:
        return messages
    order = orders[0]
    code, qty = order.get("code"), order.get("order_qty")
    if not (
        order.get("fill_status") == "PENDING_BOARD"
        and order.get("reason") in {"mufg_ordinary_book_unavailable", "exit_depth_insufficient"}
        and order.get("side") == "SELL"
        and order.get("session_type") == "OPEN"
        and order.get("filled_qty") == 0
        and code
        and _number(qty, True)
        and any(
            p.get("code") == code
            and p.get("strategy") == order.get("strategy")
            and p.get("shares") == qty
            and p.get("sell_next_open") is True
            for p in close.get("state", {}).get("positions", [])
        )
    ):
        return messages
    symbol = code[:4] if len(code) == 5 and code.endswith("0") else code
    reason = "寄付の通常板を確認できず"
    if order["reason"] == "exit_depth_insufficient":
        depth = order.get("board_quote_qty")
        if type(depth) is not int or not 0 <= depth < qty:
            return messages
        reason = f"寄付の買い板残り{depth:,}株、{qty - depth:,}株不足で"
    return [f"{symbol} {qty:,}株　{reason}売却保留。保有継続・次の寄付で再判定。売却費用は未確定。"]


def _exit_alerts(day, close, streaks, limit):
    """Count confirmed sessions with a retained position, once per lot and day."""
    pending = {
        (o["strategy"], o["code"]): o
        for o in close.get("orders", [])
        if o.get("side") == "SELL" and o.get("filled_qty") == 0
    }
    current = {}
    alerts = []
    for p in close.get("state", {}).get("positions", []):
        key = p.get("strategy"), p.get("code")
        identity = (*key, p.get("entry_date"))
        order = pending.get(key)
        if order and p.get("sell_next_open") and order.get("order_qty") == p.get("shares"):
            current[identity] = streaks.get(identity, 0) + 1
        if day < sor_exits.START or not key[1] or not p.get("shares"):
            continue
        scope = f"{key[0]}:{key[1]}"
        label = f"{key[1][:4]} {p['shares']:,}株"
        age = p.get("hold_days")
        if key[0] == "D" and limit and _number(age) and age >= limit:
            status = "保有期限到達" if age == limit else "保有期限超過"
            alerts.append(
                _alert(
                    day,
                    "CRITICAL",
                    "EXIT_OVERDUE",
                    scope,
                    age,
                    limit,
                    f"{label}　{status}（{age}日目）。残高と決済記録を確認。",
                )
            )
        if identity in current:
            count = current[identity]
            reason = order.get("reason", "")
            action = (
                "約定判定保留。同日再売却なし。"
                if order.get("fill_status") == "PENDING_BOARD"
                else "保有継続。次の寄付で再判定。"
            )
            alerts.append(
                _alert(
                    day,
                    "WARNING",
                    "EXIT_CARRY",
                    scope,
                    count,
                    None,
                    f"{label}　売却未成立が{count}営業日連続。{action}（{reason}）",
                )
            )
    return current, alerts


def export(db, out, cfg, *, now=None):
    """Rebuild four CSVs and monitor_status.json; perform no ledger mutations.

    Caller holds the account's writer lock to obtain a consistent source view.
    Returned latest/active_alerts/messages are intended for CLI/status/GUI.
    Alerts are local visible records, never messages sent to another service.
    All historical metrics reflect the currently retained journal, including
    later reconciliations; this is not a historic as-of reconstruction.
    """
    managed = "capital_management" in cfg
    credit = managed or cfg.get("plan_id") in {"plan_e_v3", "plan_e_cash_first"}
    credit_fields = (
        "spot_market_value margin_notional maint_ratio total_accrued_interest "
        "margin_interest_paid margin_fees_paid collateral_value gross_leverage"
    ).split()
    if managed:
        credit_fields += [
            "equity_cap",
            "hwm_equity",
            "locked_withdrawal_cash",
            "dd_peak_equity",
            "cumulative_withdrawn",
            "effective_equity",
            "usable_cash",
            "total_wealth",
            "actual_withdraw",
            "entry_maint_ratio",
        ]
    out = Path(out)
    decisions, closes, reviews = (_load(db, t) for t in ("decisions", "closes", "reviews"))
    resumes = [json.loads(r[0]) for r in db.execute("SELECT body FROM resumes ORDER BY id")]
    days = sorted(set(decisions) | set(closes) | set(reviews))
    daily, orders, alerts = [], [], []
    streaks = {}
    last_exits = []
    for day in days:
        dec, close = decisions.get(day, {}), closes.get(day)
        review = reviews.get(day) if close is None else None
        gate = dec.get("gate", {})
        status = (
            "CONFIRMED"
            if close is not None
            else "PENDING_REVIEW"
            if review is not None
            else "AWAITING_CLOSE"
        )
        day_orders = [
            _order(day, r, close is not None, cfg)
            for r in (close or review or {}).get("orders", [])
        ]
        orders.extend(day_orders)
        row = dict.fromkeys(DAILY)
        row.update(
            trade_date=day,
            valuation_status=status,
            review_reason=(review or {}).get("reason"),
            order_count=len(day_orders) if close is not None or review is not None else None,
            resume_count=sum(r.get("executed_at", "")[:10] == day for r in resumes),
        )
        ready = gate.get("jsf_ready_at_0815")
        row.update(
            jsf_ready_at_0815=ready,
            jsf_status="READY" if ready is True else "FAILED" if ready is False else "UNKNOWN",
            jsf_d_skip_status="JSF_UNAVAILABLE_D_SKIPPED"
            if ready is False
            else "NOT_SKIPPED_BY_JSF"
            if ready is True
            else "UNKNOWN",
        )
        for key in ("jsf_matched_count", "d_raw_signal_count", "d_excluded_by_jsf_restrict"):
            row[key] = gate.get(key)
        row.update(_quality(review, close is not None, day_orders))
        if close is not None:
            streaks, last_exits = _exit_alerts(
                day, close, streaks, cfg.get("d", {}).get("max_days")
            )
            alerts.extend(last_exits)
            audit = close.get("audit", {})
            row.update(nav=audit.get("ending_equity"), cash=audit.get("ending_cash"))
            for key in (
                "d_market_value",
                "v_market_value",
                "drawdown_pct",
                "halt_ref_drawdown_pct",
                "risk_state",
                "halt_active",
            ):
                row[key] = audit.get(key)
            positions = close.get("state", {}).get("positions")
            if positions is not None:
                for strategy in ("D", "V"):
                    row[strategy.lower() + "_position_count"] = sum(
                        p["strategy"] == strategy for p in positions
                    )
            if _number(row["nav"], True):
                if _number(row["cash"]):
                    row["cash_ratio"] = row["cash"] / row["nav"]
                if all(_number(row[k]) for k in ("d_market_value", "v_market_value")):
                    row["investment_ratio"] = (row["d_market_value"] + row["v_market_value"]) / row[
                        "nav"
                    ]
            if credit:
                row.update({key: audit.get(key) for key in credit_fields})
                row["investment_ratio"] = audit.get("gross_leverage")
                threshold = cfg["margin"]["min_maint_ratio_for_new_entry"]
                if _number(row["maint_ratio"]) and row["maint_ratio"] < threshold:
                    alerts.append(
                        _alert(
                            day,
                            "WARNING",
                            "MARGIN_HOLD",
                            "D",
                            row["maint_ratio"],
                            threshold,
                            "引け維持率が100%未満。翌営業日のD新規信用買いを停止。",
                        )
                    )
            cost = _cost(day_orders, 0)
            for key in (
                "pending_order_count",
                "filled_order_count",
                "market_slip_bp",
                "theory_slip_bp",
                "total_cost_bp",
                "cost_status",
            ):
                row[key] = cost[key]
            yellow, red = cfg["risk"]["yellow_pct"], cfg["risk"]["red_pct"]
            if row["halt_active"] is True or (
                _number(row["halt_ref_drawdown_pct"]) and row["halt_ref_drawdown_pct"] <= red
            ):
                alerts.append(
                    _alert(
                        day,
                        "CRITICAL",
                        "DD_HALT",
                        "ACCOUNT",
                        row["halt_ref_drawdown_pct"],
                        red,
                        "DD停止中。D/Vの新規買付停止を維持し、既存保有の出口と日次点検を継続。再開は明示承認が必要。",
                    )
                )
            elif _number(row["drawdown_pct"]) and row["drawdown_pct"] <= yellow:
                alerts.append(
                    _alert(
                        day,
                        "WARNING",
                        "DD_WARNING",
                        "ACCOUNT",
                        row["drawdown_pct"],
                        yellow,
                        "DD警戒水準。データ・執行・資金配分を点検。",
                    )
                )
        else:
            row["cost_status"] = status
            row["pending_order_count"] = len(day_orders) if review is not None else None
            if "halt_at_decision" in dec:
                row["halt_active"] = dec["halt_at_decision"]
            if row["halt_active"] is True:
                alerts.append(
                    _alert(
                        day,
                        "CRITICAL",
                        "DD_HALT",
                        "ACCOUNT",
                        None,
                        cfg["risk"]["red_pct"],
                        "朝の判定時点でDD停止中。引け評価は未確定。",
                    )
                )
            alerts.append(
                _alert(
                    day,
                    "WARNING",
                    "VALUATION_PENDING",
                    "ACCOUNT",
                    None,
                    None,
                    row["review_reason"] or "引け評価待ち。未観測を損益ゼロとして扱わない。",
                )
            )
        if ready is False:
            alerts.append(
                _alert(
                    day,
                    "WARNING",
                    "JSF_UNAVAILABLE",
                    "D",
                    None,
                    None,
                    "日証金08:15証跡が不成立。D新規買付見送り。",
                )
            )
        if row["cost_status"] == "PARTIAL":
            alerts.append(
                _alert(
                    day,
                    "WARNING",
                    "COST_INCOMPLETE",
                    "ORDERS",
                    None,
                    None,
                    "未確定注文または費用欠測あり。総コストは観測済み部分に限る。",
                )
            )
        if ready is None:
            alerts.append(
                _alert(
                    day,
                    "WARNING",
                    "JSF_UNKNOWN",
                    "D",
                    None,
                    None,
                    "日証金08:15成否が未観測。成功・ゼロ件として扱わない。",
                )
            )
        quality_total = sum(
            row[k] or 0
            for k in (
                "board_missing_hold_count",
                "freshness_hold_count",
                "special_quote_hold_count",
                "quantity_hold_count",
                "unclassified_hold_count",
            )
        )
        if quality_total:
            alerts.append(
                _alert(
                    day,
                    "WARNING",
                    "EXECUTION_QUALITY",
                    "ORDERS",
                    quality_total,
                    None,
                    "板証跡・鮮度・特殊気配・数量に関する保留または不足あり。注文CSVと記録理由を確認。",
                )
            )
        daily.append(row)
    costs = []
    periods = [
        ("MONTH", month, [d for d in days if d.startswith(month)])
        for month in sorted({d[:7] for d in days})
    ]
    if days:
        periods.append(("TOTAL", "ALL", days))
    for kind, period, selected in periods:
        chosen = set(selected)
        unresolved = sum(
            d["valuation_status"] != "CONFIRMED" for d in daily if d["trade_date"] in chosen
        )
        cost = _cost([r for r in orders if r["trade_date"] in chosen], unresolved)
        cost.update(
            period_type=kind,
            period=period,
            start_date=selected[0],
            end_date=selected[-1],
            day_count=len(selected),
            unresolved_day_count=unresolved,
        )
        costs.append(cost)
        if cost["total_cost_bp"] is not None and cost["total_cost_bp"] >= 30:
            severe = cost["total_cost_bp"] >= 50
            alerts.append(
                _alert(
                    selected[-1],
                    "CRITICAL" if severe else "WARNING",
                    "COST_50BP" if severe else "COST_30BP",
                    f"{kind}:{period}",
                    cost["total_cost_bp"],
                    50 if severe else 30,
                    "市場基準の不利滑り＋片道手数料が総コスト閾値に到達。執行条件を点検。",
                )
            )
    for resume in resumes:
        alerts.append(
            _alert(
                resume.get("executed_at", "")[:10],
                "INFO",
                "MANUAL_RESUME",
                "ACCOUNT",
                resume.get("halt_ref_peak"),
                None,
                resume.get("reason"),
            )
        )
    alerts.sort(key=lambda r: (r["trade_date"], r["scope"], r["code"]))
    paths = {}
    for key, rows in (("daily", daily), ("orders", orders), ("costs", costs), ("alerts", alerts)):
        name, columns = FILES[key]
        if credit and key == "daily":
            columns = columns + credit_fields
        if credit and key == "orders":
            columns = columns + [
                "trade_type",
                "interest_yen",
                "entry_fee_yen",
                "deferred_entry_fee_yen",
                "cash_effect_yen",
                "realized_pnl_yen",
            ]
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(
            stream, fieldnames=columns, extrasaction="ignore", lineterminator="\n"
        )
        writer.writeheader()
        writer.writerows(rows)
        atomic_write(out / name, stream.getvalue().encode("utf-8"), sharing_retries=3)
        paths[key] = str(out / name)
    latest_day = days[-1] if days else None
    active = [a for a in alerts if a["trade_date"] == latest_day and a["code"] != "MANUAL_RESUME"]
    if latest_day not in closes:
        # Keep a still-open exit visible during the next session's routine close wait.
        active.extend(last_exits)
    latest_resume = resumes[-1] if resumes else None
    current_halt = daily[-1]["halt_active"] if daily else None
    current_risk = daily[-1]["risk_state"] if daily else None
    latest_event = (closes.get(latest_day) or decisions.get(latest_day) or {}).get("recorded_at")
    resume_at = latest_resume.get("executed_at") if latest_resume else None
    resumed_latest = bool(
        resume_at
        and latest_event
        and datetime.fromisoformat(resume_at) > datetime.fromisoformat(latest_event)
    )
    if resumed_latest:
        current_halt = False
        active = [a for a in active if a["code"] not in {"DD_HALT", "DD_WARNING"}]
        resumed_close = closes.get(latest_resume.get("last_mark"), {})
        dd = resumed_close.get("audit", {}).get("drawdown_pct")
        warning = _number(dd) and dd <= cfg["risk"]["yellow_pct"]
        current_risk = "YELLOW_INSPECT" if warning else "NORMAL" if _number(dd) else None
        if warning:
            active.append(
                _alert(
                    latest_day,
                    "WARNING",
                    "DD_WARNING",
                    "ACCOUNT",
                    dd,
                    cfg["risk"]["yellow_pct"],
                    "明示再開済み。開始来DDは警戒水準のため点検を継続。",
                )
            )
    # Keep the full CSV audit. Separate only the routine wait from actionable notices.
    latest = daily[-1] if daily else None
    wait = None
    if latest and routine_wait(latest, decisions.get(latest_day, {}), now or datetime.now(JST)):
        wait = next((a for a in active if a["code"] == "VALUATION_PENDING"), None)
        active = [a for a in active if a is not wait]
    status = "EMPTY" if not days else "ATTENTION" if active else "OK"
    result = dict(
        status="AWAITING_CLOSE" if wait and not active else status,
        latest=latest,
        close_wait=wait,
        active_alerts=active,
        messages=_display_messages(active, closes.get(latest_day)),
        paths=paths,
        total_cost=costs[-1] if costs else None,
        paper_only=True,
        current_halt_active=current_halt,
        current_risk_state=current_risk,
        latest_resume=latest_resume,
        quality_scope="RECORDED_REASONS_ONLY",
        counts=dict(days=len(days), orders=len(orders), alerts=len(alerts)),
    )
    status_path = out / "monitor_status.json"
    result["paths"]["status"] = str(status_path)
    atomic_write(
        status_path,
        json.dumps(result, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2).encode(
            "utf-8"
        ),
        sharing_retries=3,
    )
    return result
