"""Spot/margin Plan E v3 PAPER settlement from retained Rakuten RSS observations.

This module has no broker interface and performs no writes. Received books are
facts; simulated fills at their best side are estimates, bounded by displayed
quantity shared across both sleeves. Unknown evidence raises an atomic review.
"""

import copy
import math
from datetime import date

from .. import plan_e_sor as sor
from .. import shared_c_execution as shared
from ..plan_e_v2.books import BoardHold, event_book
from . import accounting

MODEL = "plan_e_rakuten_spot_margin_paper_v3"


class PlanEReview(ValueError):
    """The caller must preserve the prior ledger and retain these raw references."""

    def __init__(self, reason, evidence=None, orders=None):
        super().__init__(f"plan_e_review:{reason}")
        self.evidence = evidence or []
        self.orders = orders or []


def fee(value, cfg):
    return cfg["fee_fixed"] + value * cfg["fee_rate"]


def _review(reason, evidence):
    raise PlanEReview(reason, copy.deepcopy(evidence))


def _positive(value, name):
    return shared._number(value, name)


def _order_id(day, strategy, side, code, session):
    return f"E-{day}-{strategy}-{side}-{code}-{session}"


def _pending(day, item, side=None, session=None, qty=None, event=None, ref=None, limit=None):
    return dict(
        trade_date=day,
        order_id=_order_id(day, item["strategy"], side, item["code"], session)
        if side and session
        else None,
        strategy=item["strategy"],
        side=side,
        session_type=session,
        code=item["code"],
        limit_price=limit,
        ref_price=ref,
        board_quote_price=None,
        board_quote_qty=None,
        order_qty=qty,
        filled_qty=None,
        fill_status=None,
        exec_price=None,
        slip_bp=None,
        commission_yen=None,
        event_at=event.isoformat() if event else None,
        known_at=None,
        paper_only=True,
        trade_type=accounting.trade_type(item["strategy"]),
        interest_yen=0.0,
        cash_effect_yen=0.0,
    )


def settle(
    project, decision, state, close_frame, cfg, *, accountant=accounting, capital_policy=None
):
    """Return new state, order rows, updated V audit, cash components, evidence.

    Never mutate inputs. Sale proceeds are reserved until the next session; D entries are financed.
    Stop and closing sale proceeds are never used for opening purchases.
    """
    evidence = [
        dict(
            model=sor.MODEL if sor.active(decision["target"]) else MODEL,
            paper_only=True,
            execution="tse_auction_or_displayed_proxy"
            if sor.active(decision["target"])
            else "estimated_best_displayed_side",
            timing_assumption="sale_then_d_then_v_no_sale_cash_reuse",
        )
    ]
    orders = []
    try:
        return _settle(
            project, decision, state, close_frame, cfg, evidence, orders, accountant, capital_policy
        )
    except PlanEReview as exc:
        exc.orders = copy.deepcopy(orders)
        raise
    except (
        shared.SharedCReview,
        ValueError,
        KeyError,
        TypeError,
        OverflowError,
    ) as exc:
        extra = getattr(exc, "evidence", [])
        if isinstance(extra, dict):
            extra = [extra]
        raise PlanEReview(str(exc), [*evidence, *extra], copy.deepcopy(orders)) from exc


def _settle(
    project, decision, state, close_frame, cfg, evidence, rows_log, accountant, capital_policy
):
    day, signal = decision["target"], decision["signal"]
    if date.fromisoformat(day) <= date.fromisoformat(signal) or state["last_mark"] != signal:
        _review("state_or_target_date_mismatch", evidence)
    lot = cfg["lot"]
    if type(lot) is not int or lot <= 0:
        raise ValueError("invalid_lot")
    shared._number(cfg["fee_fixed"], "fee_fixed", zero=True)
    shared._number(cfg["fee_rate"], "fee_rate", zero=True)
    base_cfg = cfg
    cfg = sor.order_config(day, cfg)
    result = copy.deepcopy(state)
    if decision.get("corporate_unresolved"):
        _review(
            "held_corporate_actions_unresolved",
            [*evidence, dict(unresolved_codes=decision["corporate_unresolved"])],
        )
    positions = result["positions"]
    if any(
        type(result[k]) not in (int, float) or not math.isfinite(result[k]) for k in ("cash", "nav")
    ):
        raise ValueError("invalid_account_value")
    bars = shared._bars(close_frame)
    audit = copy.deepcopy(decision.get("v_audit", []))
    for row in audit:
        row["code"] = shared._code(row["code"])
    flows = dict(
        open_cash_before_buy=result["cash"],
        d_buy_used_cash=0.0,
        v_buy_used_cash=0.0,
        intraday_close_sell_cash=0.0,
    )
    opening_sales, used_depth, entry_known = [], {}, {}
    prior_metrics = accountant.metrics(state, cfg)
    basis_equity = capital_policy.effective_equity(state, cfg) if capital_policy else state["nav"]
    locked_cash = state.get("locked_withdrawal_cash", 0.0) if capital_policy else 0.0
    cash_budget = result["cash"] - locked_cash
    headwind = decision.get("gate", {}).get("regime_headwind", False)
    gross_limit = basis_equity * (
        0.4 if headwind else cfg.get("allocation", {}).get("max_gross_leverage", 1.2)
    )
    flows.update(
        open_sell_cash_reserved=0.0,
        margin_realized_pnl=0.0,
        margin_interest_paid=0.0,
        margin_fees_paid=0.0,
    )
    initial_keys = set()
    for p in positions:
        p["code"] = shared._code(p["code"])
        key = p["strategy"], p["code"]
        if p["strategy"] not in {"D", "V"} or key in initial_keys:
            raise ValueError("invalid_or_duplicate_position")
        initial_keys.add(key)
        if type(p["shares"]) is not int or p["shares"] <= 0:
            raise ValueError("invalid_position_shares")
        _positive(p["entry_price"], "entry_price")
        _positive(p["mark"], "mark")
        if p.get("trade_type") != accountant.trade_type(p["strategy"]):
            raise ValueError("plan_e_position_trade_type")
        if p["strategy"] == "D":
            p["accrued_interest"] = accountant.interest(p, day, cfg)
            p["interest_last_calc_date"] = day
            if accountant.maturity_due(p, day, decision.get("trading_calendar", [])):
                p.update(sell_next_open=True, sell_reason="standard_margin_maturity_guard")
                evidence.append(
                    dict(
                        kind="standard_margin_maturity_guard",
                        code=p["code"],
                        maturity=accountant.maturity(p).isoformat(),
                        calendar=decision.get("trading_calendar", []),
                        execution="last_confirmed_session_or_calendar_gap_conservative_exit",
                    )
                )
            _positive(p["atr14"], "signal_atr14")
            _positive(p["stop_price"], "stop_price")

    # Only explicitly sourced corporate actions may alter quantity/cost basis.
    for action in decision.get("corporate_actions", []):
        if action["effective_date"] != day:
            continue
        known = shared.market.timestamp(action.get("known_at"))
        cutoff = shared.market.timestamp(decision.get("cutoff"))
        if (
            not action.get("source_ref")
            or known is None
            or (known > cutoff if cutoff else known.date().isoformat() > signal)
        ):
            _review("corporate_action_not_known_at_cutoff", evidence)
        code = shared._code(action["code"])
        for p in positions:
            if p["code"] != code:
                continue
            if action["type"] in {"split", "transfer"}:
                ratio = _positive(action["ratio"], "corporate_ratio")
                new_shares = p["shares"] * ratio
                if not math.isclose(new_shares, round(new_shares), abs_tol=1e-8):
                    _review("fractional_corporate_shares_unresolved", evidence)
                p["shares"] = round(new_shares)
                for key in ("entry_price", "mark", "stop_price", "atr14"):
                    if key in p:
                        p[key] /= ratio
                if action["type"] == "transfer":
                    p["code"] = shared._code(action["new_code"])
            elif action["type"] == "exit":
                p["corporate_exit_close"] = day
            else:
                _review("unsupported_corporate_action", evidence)
            evidence.append(dict(kind="observed_corporate_action", action=action))
    flows["corporate_actions"] = [
        copy.deepcopy(a)
        for a in decision.get("corporate_actions", [])
        if a["effective_date"] == day
    ]
    keys = [(p["strategy"], p["code"]) for p in positions]
    if len(keys) != len(set(keys)):
        _review("corporate_position_collision", evidence)
    blocked_keys = set(keys)
    halted = state.get("halt_active", False) or state.get("risk_state") == "RED_HALT_NEW"
    candidates = []
    for strategy, field in (("D", "d_orders"), ("V", "v_orders")):
        seen = set()
        for raw in decision.get(field, []):
            o = dict(raw, strategy=strategy, code=shared._code(raw["code"]))
            key = strategy, o["code"]
            if key in seen:
                raise ValueError("duplicate_order")
            seen.add(key)
            _positive(o["limit_price"], "limit")
            margin_block = strategy == "D" and (
                headwind
                or (
                    prior_metrics.get("entry_maint_ratio", prior_metrics["maintenance_ratio"])
                    is not None
                    and prior_metrics.get("entry_maint_ratio", prior_metrics["maintenance_ratio"])
                    < cfg.get("margin", {}).get("min_maint_ratio_for_new_entry", 1.0)
                )
            )
            if halted or key in blocked_keys or margin_block:
                evidence.append(
                    dict(
                        code=o["code"],
                        strategy=strategy,
                        outcome="risk_halt"
                        if halted
                        else "margin_entry_blocked"
                        if margin_block
                        else "no_pyramiding",
                    )
                )
                continue
            if strategy == "D":
                _positive(o["atr14"], "signal_atr14")
                if type(o["shares"]) is not int or o["shares"] <= 0 or o["shares"] % lot:
                    raise ValueError("invalid_order_shares")
                _positive(o["reserve"], "reserve")
                needed = o["limit_price"] * o["shares"]
                if o["reserve"] + 1e-6 < needed + fee(needed, cfg):
                    raise ValueError("underreserved_d_order")
            candidates.append(o)
    observations = {}
    missing = {}
    sell_codes = {shared._code(code) for code in decision.get("v_sell", [])}
    required = {}
    for code in dict.fromkeys([p["code"] for p in positions] + [o["code"] for o in candidates]):
        bar = bars.get(code)
        if bar is None:
            _review(f"daily_bar_missing:{code}", evidence)
        for field in ("Open", "Low", "Close"):
            _positive(bar.get(field), f"daily_{field.lower()}")
        factor = bar.get("Factor", bar.get("AdjustmentFactor", 1))
        if (
            not shared.market.positive(factor)
            or (factor != 1 or shared._ex_rights(bar))
            and not any(
                a["effective_date"] == day and shared._code(a["code"]) == code
                for a in decision.get("corporate_actions", [])
            )
        ):
            _review(f"corporate_action_unresolved:{code}", evidence)
    for item in candidates:
        required.setdefault(item["code"], []).append(
            (item, "BUY", "OPEN", bars[item["code"]]["Open"])
        )
    for p in positions:
        bar = bars[p["code"]]
        session, reference = None, None
        if not bar.get("IsLimitDownLock", False):
            if (
                p.get("sell_next_open", False)
                or (p["strategy"] == "V" and p["code"] in sell_codes)
                or (p["strategy"] == "D" and bar["Open"] <= p["stop_price"])
            ):
                session, reference = "OPEN", bar["Open"]
            elif p["strategy"] == "D" and bar["Low"] <= p["stop_price"]:
                session, reference = "INTRADAY_STOP", p["stop_price"]
            elif p.get("corporate_exit_close") == day or (
                p["strategy"] == "D"
                and p.get("hold_days", 1) + (p.get("entry_date") != day) >= cfg["d"]["max_days"]
            ):
                session, reference = "CLOSE", bar["Close"]
        if session:
            required.setdefault(p["code"], []).append((p, "SELL", session, reference))
        else:
            evidence.append(
                dict(
                    kind="confirmed_daily_mark_without_execution",
                    code=p["code"],
                    strategy=p["strategy"],
                    open=bar["Open"],
                    low=bar["Low"],
                    close=bar["Close"],
                )
            )
    sor_day = sor.active(day)
    caps = sor.preopen_caps(decision, state, cfg) if sor_day else {}
    policy = None
    if required:
        policy = sor.QUOTE_POLICY if sor_day else shared.rss.quote_policy(project)
        if (not sor_day and policy != cfg["board_quote_policy"]) or cfg[
            "quote_max_age_seconds"
        ] != shared.market.MAX_AGE.total_seconds():
            _review("frozen_quote_policy_mismatch", evidence)
    for code, requests in required.items():
        try:
            observations[code] = shared._observations(
                project,
                day,
                code,
                bars[code],
                policy,
                evidence,
                source=sor.snapshots if sor_day else None,
            )
        except shared.SharedCReview as exc:
            reason = str(exc).removeprefix("shared_c_review:").split(":")[0]
            if reason not in {
                "no_received_board",
                "opening_receipt_missing",
                "snapshot_unverified",
                "market_date_unverified",
            }:
                raise
            missing[code] = reason
            evidence.extend(r for r in exc.evidence if r not in evidence)

    def audit_fill(code, action, quantity, allocation=None):
        actions = {"NEW_BUY", "BUY"} if action == "BUY" else {"DROP_SELL", "HEADWIND_SELL", "SELL"}
        for row in audit:
            if row["code"] == code and row["action"].upper() in actions:
                row["exec_qty"] = (row.get("exec_qty") or 0) + quantity
                if allocation is not None:
                    row["recalc_alloc_yen"] = allocation
                break

    def log(
        strategy,
        side,
        session,
        code,
        qty,
        status,
        event,
        ref,
        limit=None,
        px=None,
        filled=0,
        quote_px=None,
        quote_qty=None,
        known=None,
        reason="",
    ):
        charge = fee(px * filled, cfg) if filled else 0.0
        row = dict(
            trade_date=day,
            order_id=_order_id(day, strategy, side, code, session),
            strategy=strategy,
            side=side,
            session_type=session,
            code=code,
            limit_price=limit,
            ref_price=ref,
            board_quote_price=quote_px,
            board_quote_qty=quote_qty,
            order_qty=qty,
            filled_qty=filled,
            fill_status=status,
            exec_price=px if filled else None,
            slip_bp=((px / ref - 1) * 10000 if side == "BUY" else (1 - px / ref) * 10000)
            if filled
            else None,
            commission_yen=charge,
            event_at=event.isoformat() if event else None,
            known_at=known.isoformat() if known else None,
            reason=reason,
            paper_only=True,
            trade_type=accountant.trade_type(strategy),
            interest_yen=0.0,
            cash_effect_yen=0.0,
        )
        if sor_day:
            row.update(sor.instruction(side, session, strategy == "D", reason))
        rows_log.append(row)
        return charge

    def hold(item, side, session, event, ref, qty, reason, limit=None):
        row = _pending(day, item, side, session, qty, event, ref, limit)
        if sor_day:
            row.update(
                sor.instruction(side, session, item["strategy"] == "D", item.get("sell_reason"))
            )
        row.update(fill_status="PENDING_BOARD", filled_qty=0, reason=reason, commission_yen=0)
        rows_log.append(row)
        if side == "SELL":
            item.update(sell_next_open=True, sell_reason=reason)

    def execution(item, side, session, event, ref_price, qty, limit=None, reason=""):
        code, strategy = item["code"], item["strategy"]
        pending = _pending(
            day,
            item,
            side,
            session,
            qty,
            event,
            item["stop_price"] if session == "INTRADAY_STOP" else ref_price,
            limit,
        )
        rows_log.append(pending)
        try:
            if code in missing:
                raise BoardHold(missing[code])
            check_time = None
            if sor_day:
                if side == "SELL" and strategy == "D" and item.get("paper_entry_exchange") != 9:
                    raise BoardHold("sor_margin_position_origin_unconfirmed")
                check_time = sor.check(
                    project, code, event, side, strategy == "D", qty, limit, session
                )
            selected = event_book(
                observations[code][0],
                event,
                ref_price,
                policy,
                session,
                opening_sell=sor_day and side == "SELL" and reason != "stop_gap_open",
            )
        except BoardHold as exc:
            rows_log.remove(pending)
            hold(item, side, session, event, pending["ref_price"], qty, str(exc), limit)
            return None, 0, 0.0, None
        at, board, raw, levels = selected
        quote_side = "Sell1" if side == "BUY" else "Buy1"
        quote_price, depth = levels[1 if side == "BUY" else 0]
        auction = sor_day and session in ("OPEN", "CLOSE") and reason != "stop_gap_open"
        px = ref_price if auction else quote_price
        pending.update(
            board_quote_price=quote_price, board_quote_qty=depth, known_at=at.isoformat()
        )
        key = code, quote_side, board[quote_side]["Time"], quote_price, depth
        remaining = max(0, depth - used_depth.get(key, 0))
        if side == "SELL" and remaining < qty:
            if "opening_sell_rule" in raw:
                evidence.append(
                    dict(
                        raw,
                        kind="opening_sell_depth_insufficient",
                        code=code,
                        strategy=strategy,
                        requested=qty,
                        remaining=remaining,
                        observed_bid=levels[0],
                    )
                )
            rows_log.remove(pending)
            hold(
                item,
                side,
                session,
                event,
                pending["ref_price"],
                qty,
                "exit_depth_insufficient",
                limit,
            )
            rows_log[-1].update(
                board_quote_price=quote_price, board_quote_qty=remaining, known_at=at.isoformat()
            )
            return None, 0, 0.0, at
        filled = qty if side == "SELL" else min(qty, remaining // lot * lot)
        status = "FILLED" if filled == qty else "PARTIAL" if filled else "MISSED_LIQUIDITY"
        if side == "BUY" and px > limit:
            filled, status = 0, "MISSED_LIMIT"
        used_depth[key] = used_depth.get(key, 0) + filled
        rows_log.remove(pending)
        charge = log(
            strategy,
            side,
            session,
            code,
            qty,
            status,
            event,
            item["stop_price"] if session == "INTRADAY_STOP" else ref_price,
            limit,
            px,
            filled,
            quote_price,
            depth,
            at,
            reason,
        )
        if sor_day:
            rows_log[-1].update(broker_checked_at=check_time)
            if session == "INTRADAY_STOP" or reason == "stop_gap_open":
                rows_log[-1]["stop_trigger_price"] = item["stop_price"]
        evidence.append(
            dict(
                raw,
                kind="observed_board_and_estimated_fill",
                code=code,
                strategy=strategy,
                side=side,
                event_at=event.isoformat(),
                known_at=at.isoformat(),
                observed_trade_price=ref_price,
                observed_bid=levels[0],
                observed_ask=levels[1],
                estimated_fill_price=px if filled else None,
                estimated_fill_qty=filled,
                displayed_depth_remaining=remaining,
                paper_only=True,
            )
        )
        return px, filled, charge, at

    def sell(p, event, ref, session, reason):
        px, quantity, charge, known = execution(
            p, "SELL", session, event, ref, p["shares"], reason=reason
        )
        if not quantity:
            return
        proceeds = px * quantity - charge
        if p["strategy"] == "D":
            interest = accountant.interest(p, day, cfg)
            entry_fee = p.get("entry_fee")
            if entry_fee is None:
                entry_fee = fee(
                    p["entry_price"] * quantity, sor.order_config(p["entry_date"], base_cfg)
                )
            realized = (px - p["entry_price"]) * quantity
            proceeds = realized - entry_fee - charge - interest
            flows["margin_realized_pnl"] += realized
            flows["margin_interest_paid"] += interest
            flows["margin_fees_paid"] += entry_fee + charge
            rows_log[-1].update(
                interest_yen=interest,
                entry_fee_yen=entry_fee,
                realized_pnl_yen=realized,
                entry_price=p["entry_price"],
                entry_date=p["entry_date"],
            )
        rows_log[-1]["cash_effect_yen"] = proceeds
        result["cash"] += proceeds
        if session == "OPEN":
            flows["open_sell_cash_reserved"] += proceeds
            opening_sales.append(
                dict(
                    event=event,
                    known=known,
                    proceeds=proceeds,
                    strategy=p["strategy"],
                    exposure=(p["entry_price"] if p["strategy"] == "D" else p["mark"]) * quantity,
                )
            )
        else:
            flows["intraday_close_sell_cash"] += proceeds
        p["shares"] -= quantity
        if p["strategy"] == "V":
            original = p.get("v_exit_audit")
            if original and not any(
                r["code"] == p["code"] and r["action"] in {"DROP_SELL", "HEADWIND_SELL", "SELL"}
                for r in audit
            ):
                carried = copy.deepcopy(original)
                carried["exec_date"], carried["exec_qty"] = day, None
                audit.append(carried)
            if original:
                rows_log[-1].update(
                    v_rebalance_id=p.get("v_exit_rebalance_id"),
                    v_judge_date=original.get("judge_date"),
                    v_original_exec_date=original.get("exec_date"),
                )
            audit_fill(p["code"], "SELL", quantity)
        if p["shares"] == 0:
            positions.remove(p)
        else:
            p["sell_next_open"], p["sell_reason"] = True, reason

    events = []
    for p in positions:
        px = bars[p["code"]]["Open"]
        wants = p.get("sell_next_open", False)
        reason = p.get("sell_reason") or "scheduled_exit"
        if p["strategy"] == "D" and not wants and px <= p["stop_price"]:
            wants, reason = True, "stop_gap_open"
        if p["strategy"] == "V" and p["code"] in sell_codes:
            wants, reason = (
                True,
                "v_retreat"
                if decision.get("gate", {}).get("regime_headwind", False)
                else "v_non_target",
            )
        if wants:
            event = observations[p["code"]][1][0] if p["code"] in observations else None
            if p["strategy"] == "V" and not p.get("v_exit_audit"):
                original = next(
                    (
                        r
                        for r in audit
                        if r["code"] == p["code"]
                        and r["action"] in {"DROP_SELL", "HEADWIND_SELL", "SELL"}
                    ),
                    None,
                )
                if original:
                    p["v_exit_audit"] = copy.deepcopy(original)
                    p["v_exit_rebalance_id"] = decision.get(
                        "rebalance_id", original.get("judge_date")
                    )
            if bars[p["code"]].get("IsLimitDownLock", False):
                p["sell_next_open"], p["sell_reason"] = True, reason
                log(
                    p["strategy"],
                    "SELL",
                    "OPEN",
                    p["code"],
                    p["shares"],
                    "DEFERRED_STOP_LOW",
                    event,
                    px,
                    reason=reason,
                )
            elif p["code"] in missing:
                hold(p, "SELL", "OPEN", None, px, p["shares"], missing[p["code"]])
            else:
                p["sell_reason"] = reason
                events.append((event, 0 if p["strategy"] == "D" else 1, 0, p, px))
    for o in candidates:
        if o["code"] in missing:
            hold(
                o,
                "BUY",
                "OPEN",
                None,
                bars[o["code"]]["Open"],
                o.get("shares"),
                missing[o["code"]],
                o["limit_price"],
            )
    candidates = [o for o in candidates if o["code"] not in missing]
    for rank, o in enumerate(candidates):
        event, px = observations[o["code"]][1]
        events.append((event, 2 if o["strategy"] == "D" else 3, rank, o, px))
    remaining_v = sum(o["strategy"] == "V" for o in candidates)
    v_buy_fees = 0.0
    v_capital = min(
        decision.get("v_capital", basis_equity * cfg["v_weight"]),
        basis_equity * (0.4 if headwind else cfg["v_weight"]),
    )
    d_capital = min(
        decision.get("d_capital", basis_equity * cfg["d_weight"]),
        basis_equity * (0.0 if headwind else cfg["d_weight"]),
    )
    slots = cfg["v"]["slots"]
    target_alloc = v_capital / slots
    # Sales, then D, then V; proceeds remain reserved for the whole session.
    for event, priority, _, item, px in sorted(events, key=lambda x: (x[1], x[0], x[2])):
        if priority < 2:
            sell(item, event, px, "OPEN", item.get("sell_reason") or "scheduled_exit")
            continue
        strategy, code = item["strategy"], item["code"]
        actual_cash = max(
            0.0,
            min(
                cash_budget - flows["v_buy_used_cash"],
                result["cash"] - max(0.0, flows["open_sell_cash_reserved"]) - locked_cash,
            ),
        )
        future_sales = [
            s for s in opening_sales if sor_day or (s["event"] != event and s["known"] > event)
        ]
        gross = sum(
            p["shares"] * (p["entry_price"] if p["strategy"] == "D" else p["mark"])
            for p in positions
        ) + sum(s["exposure"] for s in future_sales)
        gross_room = max(0.0, gross_limit - gross)
        sleeve = sum(
            p["shares"] * (p["entry_price"] if strategy == "D" else p["mark"])
            for p in positions
            if p["strategy"] == strategy
        )
        sleeve += sum(s["exposure"] for s in future_sales if s["strategy"] == strategy)
        if strategy == "V":
            allocation = min(
                target_alloc,
                max(0.0, v_capital - sleeve - v_buy_fees) / remaining_v,
                actual_cash / remaining_v,
                gross_room,
            )
            remaining_v -= 1
            if sum(p["strategy"] == "V" for p in positions) >= slots:
                evidence.append(dict(code=code, strategy=strategy, outcome="v_slots_full"))
                continue
            quantity = max(
                0,
                math.floor(
                    (allocation - cfg["fee_fixed"]) / (item["limit_price"] * (1 + cfg["fee_rate"]))
                )
                // lot
                * lot,
            )
            audit_fill(code, "BUY", 0, allocation)
        else:
            notional = item["shares"] * item["limit_price"]
            risk = item["shares"] * cfg["d"]["stop_atr"] * item["atr14"]
            if notional > cfg["d"]["position_cap"] + 1e-6 or risk > cfg["d"]["risk_cap"] + 1e-6:
                _review(f"d_order_exceeds_frozen_capacity:{code}", evidence)
            allocation = min(max(0.0, d_capital - sleeve), gross_room)
            projected = copy.deepcopy(result)
            projected["cash"] = min(
                state["cash"], result["cash"] - max(0.0, flows["open_sell_cash_reserved"])
            )
            proposed = dict(
                strategy="D",
                shares=item["shares"],
                mark=item["limit_price"],
                entry_price=item["limit_price"],
                entry_date=day,
            )
            proposed["accrued_interest"] = accountant.interest(proposed, day, cfg)
            projected["positions"].append(proposed)
            projected_metrics = accountant.metrics(projected, cfg)
            maintenance = projected_metrics.get(
                "entry_maint_ratio", projected_metrics["maintenance_ratio"]
            )
            quantity = (
                item["shares"]
                if not headwind
                and allocation + 1e-6 >= notional
                and not future_sales
                and maintenance >= cfg.get("margin", {}).get("min_maint_ratio_for_new_entry", 1.0)
                else 0
            )
        if sor_day:
            quantity = min(
                quantity, caps[strategy, code], item.get("sor_preopen_max_qty", quantity)
            )
        if not quantity:
            log(
                strategy,
                "BUY",
                "OPEN",
                code,
                item.get("shares", lot),
                "SKIPPED_CASH",
                event,
                px,
                item["limit_price"],
                reason="cash_or_sleeve_capacity",
            )
            continue
        if bars[code].get("IsLimitUpLock", False):
            evidence.append(dict(code=code, strategy=strategy, outcome="limit_up_skip"))
            continue
        if px > item["limit_price"]:
            log(
                strategy,
                "BUY",
                "OPEN",
                code,
                quantity,
                "MISSED_LIMIT",
                event,
                px,
                item["limit_price"],
            )
            continue
        price, quantity, charge, known = execution(
            item, "BUY", "OPEN", event, px, quantity, item["limit_price"]
        )
        if not quantity:
            continue
        cost = price * quantity + charge
        if (cost if strategy == "V" else price * quantity) > allocation + 1e-6:
            _review("purchase_exceeds_reserved_cash", evidence)
        if strategy == "V":
            result["cash"] -= cost
            flows["v_buy_used_cash"] += cost
            v_buy_fees += charge
        rows_log[-1]["cash_effect_yen"] = -cost if strategy == "V" else 0.0
        rows_log[-1]["deferred_entry_fee_yen"] = charge if strategy == "D" else 0.0
        p = dict(
            strategy=strategy,
            code=code,
            shares=quantity,
            mark=price,
            entry_price=price,
            entry_date=day,
            hold_days=1,
            sell_next_open=False,
            sell_reason="",
            entry_fee=charge,
            trade_type=accountant.trade_type(strategy),
            accrued_interest=0.0,
        )
        if strategy == "D":
            p.update(
                atr14=item["atr14"],
                stop_price=round(price - cfg["d"]["stop_atr"] * item["atr14"], 1),
            )
            _positive(p["stop_price"], "stop_price")
            p["accrued_interest"] = accountant.interest(p, day, cfg)
            p["interest_last_calc_date"] = day
            if sor_day:
                p["paper_entry_exchange"] = 9
        positions.append(p)
        entry_known[(strategy, code)] = known
        if strategy == "V":
            audit_fill(code, "BUY", quantity)

    # All opening buying is finished before any intraday or close sale is posted.
    for p in list(positions):
        code = p["code"]
        bar = bars[code]
        close_price = _positive(bar.get("Close"), "daily_close")
        if bars[code].get("IsLimitDownLock", False):
            if p.get("corporate_exit_close") == day and not p.get("sell_next_open", False):
                p["sell_next_open"], p["sell_reason"] = True, "corporate_exit_limit_down"
                event = shared.market.timestamp(f"{day}T15:30:00+09:00")
                log(
                    p["strategy"],
                    "SELL",
                    "CLOSE",
                    code,
                    p["shares"],
                    "DEFERRED_STOP_LOW",
                    event,
                    close_price,
                    reason=p["sell_reason"],
                )
            if p["strategy"] == "D" and not p.get("sell_next_open", False):
                days = p.get("hold_days", 1) + (p.get("entry_date") != day)
                stop_hit = _positive(bar.get("Low"), "daily_low") <= p["stop_price"]
                timed_exit = days >= cfg["d"]["max_days"] or p.get("corporate_exit_close") == day
                if stop_hit or timed_exit:
                    p["sell_next_open"] = True
                    p["sell_reason"] = "stop_limit_down" if stop_hit else "day8_limit_down"
                    # This is a deferred instruction, never an assumed fill.
                    event = shared.market.timestamp(f"{day}T15:30:00+09:00")
                    log(
                        "D",
                        "SELL",
                        "INTRADAY_STOP" if stop_hit else "CLOSE",
                        code,
                        p["shares"],
                        "DEFERRED_STOP_LOW",
                        event,
                        p["stop_price"] if stop_hit else close_price,
                        reason=p["sell_reason"],
                    )
            p["mark"] = close_price
            p["hold_days"] = p.get("hold_days", 1) + (p.get("entry_date") != day)
            continue
        if p["strategy"] == "D":
            low = _positive(bar.get("Low"), "daily_low")
            if low <= p["stop_price"] and not p.get("sell_next_open", False):
                hits = []
                for at, board, _ in observations.get(code, ([], None))[0]:
                    for field in ("LowPrice", "CurrentPrice"):
                        hit = shared.market.receipt(board, field, at, day)
                        bought = entry_known.get((p["strategy"], code))
                        if (
                            hit
                            and hit[1] <= p["stop_price"]
                            and (bought is None or hit[0] > bought)
                        ):
                            hits.append(hit)
                if not hits:
                    hold(
                        p,
                        "SELL",
                        "INTRADAY_STOP",
                        None,
                        p["stop_price"],
                        p["shares"],
                        missing.get(code, "stop_execution_unresolved"),
                    )
                else:
                    event, px = min(hits)
                    sell(p, event, px, "INTRADAY_STOP", "stop_touch")
                if p not in positions:
                    continue
            days = p.get("hold_days", 1) + (p.get("entry_date") != day)
            p["hold_days"] = days
            if days >= cfg["d"]["max_days"] and not p.get("sell_next_open", False):
                event = shared.market.timestamp(f"{day}T15:30:00+09:00")
                sell(p, event, close_price, "CLOSE", "day8_close")
                if p not in positions:
                    continue
            elif close_price >= p["entry_price"] + cfg["d"]["target_atr"] * p["atr14"]:
                p["sell_next_open"], p["sell_reason"] = True, "target_next_open"
        else:
            p["hold_days"] = p.get("hold_days", 1) + (p.get("entry_date") != day)
        if p.get("corporate_exit_close") == day and p in positions and not p.get("sell_next_open"):
            event = shared.market.timestamp(f"{day}T15:30:00+09:00")
            sell(p, event, close_price, "CLOSE", "corporate_exit")
            if p not in positions:
                continue
        p["mark"] = close_price
    result["nav"] = accountant.metrics(result, cfg)["nav"]
    result["peak"] = max(result.get("peak", state["nav"]), result["nav"])
    result["last_mark"] = day
    evidence.append(
        dict(
            kind="cash_ledger_check",
            prior_cash=state["cash"],
            final_cash=result["cash"],
            holdings_marked=sum(p["shares"] * p["mark"] for p in positions),
            components=copy.deepcopy(flows),
        )
    )
    return result, rows_log, audit, flows, evidence


execute = settle
