"""Read-only Plan E v2 adapter for the existing realized-PnL report packet."""

import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from datetime import datetime

from .. import plan_e_sor as sor
from .. import sor_exits
from . import monitor, store


def _api():
    from .. import forward_report_data

    return forward_report_data


def selection(reader, asof):
    path = reader.project / "config/plan-e-v2.json"
    if not path.is_file():
        return None
    raw = reader.read(path)
    if asof < raw["seed_date"]:
        return None
    cfg = store.config(reader.project)
    return dict(
        id="E",
        adapter="plan_e_v2",
        stage="active",
        start=cfg["seed_date"],
        capital=cfg["capital"],
        version=cfg["version"],
        name="E（D改40%＋V3 60%・逆風時半減）",
        execution_model=sor.MODEL if sor.active(asof) else "rakuten_rss_paper",
    )


def _stamp(value, now):
    r = _api()
    at = datetime.fromisoformat(value)
    if at.tzinfo is None or at > now:
        raise r.ReportInputError("E record unavailable at report time")
    return at


def _connection(reader, store=store):
    path = reader.track(store.roots(reader.project)[0] / "ledger.sqlite")
    wal = path.with_name(path.name + "-wal")
    if wal.exists():
        reader.track(wal)
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)


def _decision(value, day, now, store=store):
    r = _api()
    recorded = _stamp(value["recorded_at"], now)
    cutoff = _stamp(value["cutoff"], now)
    if (
        value["config_hash"] != store.CONFIG_HASH
        or value["target"] != day
        or value["signal"] >= day
        or cutoff > recorded
        or cutoff != datetime.fromisoformat(day + "T08:15:00+09:00")
    ):
        raise r.ReportInputError("E frozen decision identity or cutoff invalid")
    buys = value.get("d_orders", []) + value.get("v_orders", [])
    if buys and (
        not value["prospective"] or recorded >= datetime.fromisoformat(day + "T09:00:00+09:00")
    ):
        raise r.ReportInputError("E purchase decision was not frozen before opening")


def account(reader, plan, asof, required, *, store=store, credit=False):
    r = _api()
    cfg = store.config(reader.project)
    lots, trades, fees = {}, [], []
    cash = float(cfg["capital"])
    state = dict(cash=cash, nav=cash, last_mark=cfg["seed_date"], positions=[])
    if credit:
        state.update(
            margin_account=True, margin_notional=0.0, maint_ratio=None, total_accrued_interest=0.0
        )
    calendar_cache = {}
    mixed = cfg.get("funding_policy") == "reserve_v_then_cash_first"
    managed = "capital_management" in cfg
    if managed:
        state.update(store.initial_fields(cfg), peak=cash, halt_ref_peak=cash, halt_active=False)
    with closing(_connection(reader, store)) as db:
        db.execute("BEGIN")
        latest = store.get_state(db)
        rows = db.execute(
            "SELECT day,body FROM closes WHERE day<=? ORDER BY day", (asof,)
        ).fetchall()
        if [day for day, _ in rows] != list(required):
            raise r.ReportInputError("E missing or extra confirmed session close")
        for day, body in rows:
            close = json.loads(body)
            at = _stamp(close["recorded_at"], reader.now)
            if at < datetime.fromisoformat(day + "T16:30:00+09:00"):
                raise r.ReportInputError("E close predates confirmation cutoff")
            if (
                close["config_hash"] != store.CONFIG_HASH
                or close["audit"]["valuation_status"] != "CONFIRMED"
            ):
                raise r.ReportInputError("E unconfirmed close or config mismatch")
            decision_row = db.execute("SELECT body FROM decisions WHERE day=?", (day,)).fetchone()
            if not decision_row:
                raise r.ReportInputError("E confirmed close has no saved decision")
            decision = json.loads(decision_row[0])
            _decision(decision, day, reader.now, store)
            if decision["signal"] != state["last_mark"]:
                raise r.ReportInputError("E nonconsecutive account close")
            # The corporate operations used by execution are explicitly embedded
            # in the committed close evidence; cost and fees remain unchanged.
            for proof in close["evidence"]:
                if proof.get("kind") != "observed_corporate_action":
                    continue
                action = proof["action"]
                if action not in decision.get("corporate_actions", []):
                    raise r.ReportInputError("E corporate action lacks frozen decision source")
                if action["type"] not in {"split", "transfer"}:
                    continue
                for key in list(lots):
                    lot = lots[key]
                    if key[1] == action["code"]:
                        ratio = r.number(action["ratio"])
                        if ratio <= 0:
                            raise r.ReportInputError("E invalid corporate ratio")
                        lot["shares"] *= ratio
                        lot["entry_price"] /= ratio
                        if action["type"] == "transfer":
                            del lots[key]
                            new_key = key[0], action["new_code"]
                            if new_key in lots:
                                raise r.ReportInputError("E corporate position collision")
                            lots[new_key] = lot
            store.validate_orders(day, close["orders"])
            sor_exits.validate_proofs(day, decision, close["orders"], close["evidence"])
            for order in close["orders"]:
                qty = r.number(order["filled_qty"])
                if not qty:
                    continue
                if not order["paper_only"]:
                    raise r.ReportInputError("E report requires paper fills")
                event, known = (
                    _stamp(order["event_at"], reader.now),
                    _stamp(order["known_at"], reader.now),
                )
                if event.date().isoformat() != day or not event <= known <= at:
                    raise r.ReportInputError("E fill receipt time invalid")
                price, paid = r.number(order["exec_price"]), r.number(order["commission_yen"])
                if price <= 0:
                    raise r.ReportInputError("E invalid fill price")
                r.same(paid, sor.expected_commission(day, order, cfg), "E fill fee mismatch")
                proof = [
                    p
                    for p in close["evidence"]
                    if p.get("kind") == "observed_board_and_estimated_fill"
                    and all(
                        p.get(k) == order[k]
                        for k in ("code", "strategy", "side", "event_at", "known_at")
                    )
                    and p.get("estimated_fill_price") == price
                    and p.get("estimated_fill_qty") == qty
                ]
                if len(proof) != 1:
                    raise r.ReportInputError("E fill board evidence missing or ambiguous")
                financed = credit and order["strategy"] == "D"
                if mixed and financed:
                    if order["side"] == "BUY":
                        pick = next(
                            (x for x in decision["d_orders"] if x["code"] == order["code"]), {}
                        )
                        if pick.get("funding") not in {"cash", "margin"}:
                            raise r.ReportInputError("E unknown preopen funding")
                        financed = pick["funding"] == "margin"
                    else:
                        held_lot = lots.get(("D", order["code"]), {})
                        financed = held_lot.get("trade_type") == "MARGIN_LONG"
                if credit and order["trade_type"] != ("MARGIN_LONG" if financed else "SPOT"):
                    raise r.ReportInputError("E credit fill funding mismatch")
                if not financed or order["side"] == "SELL":
                    fees.append(dict(date=day, fee=paid))
                key = order["strategy"], order["code"]
                if order["side"] == "BUY":
                    candidates = decision.get("d_orders" if key[0] == "D" else "v_orders", [])
                    picks = [p for p in candidates if p["code"] == key[1]]
                    if len(picks) != 1 or price > picks[0]["limit_price"]:
                        raise r.ReportInputError("E fill lacks frozen buy instruction")
                    if key in lots:
                        raise r.ReportInputError("E duplicate entry lot")
                    lots[key] = dict(shares=qty, entry_price=price, entry_fee=paid, entry_date=day)
                    if mixed:
                        lots[key]["trade_type"] = order["trade_type"]
                    if managed:
                        r.same(
                            order["cash_effect_yen"],
                            0.0 if financed else -(qty * price + paid),
                            "E purchase cash effect",
                        )
                    if not financed:
                        cash -= qty * price + paid
                else:
                    lot = lots.get(key)
                    if lot is None or qty > lot["shares"]:
                        raise r.ReportInputError("E sale has no verified entry basis")
                    entry_fee = lot["entry_fee"] * qty / lot["shares"]
                    interest = r.number(order["interest_yen"]) if financed else 0.0
                    if financed:
                        r.same(
                            interest,
                            store.interest(lot, day, cfg),
                            "E credit settlement interest mismatch",
                        )
                    net = (price - lot["entry_price"]) * qty - entry_fee - paid - interest
                    trades.append(
                        dict(
                            code=key[1][:4],
                            source_code=key[1],
                            strategy=key[0],
                            entry_date=lot["entry_date"],
                            exit_date=day,
                            shares=qty,
                            net=net,
                            entry_price=lot["entry_price"],
                            exit_price=price,
                            fees=entry_fee + paid,
                            **(
                                {"interest": interest, "trade_type": order["trade_type"]}
                                if credit
                                else {}
                            ),
                        )
                    )
                    if managed:
                        r.same(
                            order["cash_effect_yen"],
                            net if financed else qty * price - paid,
                            "E sale cash effect",
                        )
                    if financed:
                        r.same(entry_fee, order["entry_fee_yen"], "E credit settled entry fee")
                        fees.append(dict(date=day, fee=entry_fee))
                        cash += net
                    else:
                        cash += qty * price - paid
                    lot["shares"] -= qty
                    lot["entry_fee"] -= entry_fee
                    if not lot["shares"]:
                        del lots[key]
            new = close["state"]
            if new["last_mark"] != day:
                raise r.ReportInputError("E mark date mismatch")
            held = {(p["strategy"], p["code"]): p for p in new["positions"]}
            if len(held) != len(new["positions"]) or held.keys() != lots.keys():
                raise r.ReportInputError("E positions differ from confirmed fills")
            for key, p in held.items():
                lot = lots[key]
                for field in ("shares", "entry_price", "entry_fee"):
                    r.same(p[field], lot[field], "E holding cost basis mismatch")
                if credit:
                    financed = lot["trade_type"] == "MARGIN_LONG" if mixed else key[0] == "D"
                    if p["trade_type"] != ("MARGIN_LONG" if financed else "SPOT"):
                        raise r.ReportInputError("E holding funding mismatch")
                    if financed:
                        amount = store.interest(lot, day, cfg)
                        r.same(p["accrued_interest"], amount, "E credit accrued interest mismatch")
                        if p.get("interest_last_calc_date") != day:
                            raise r.ReportInputError("E credit accrual date mismatch")
                        lot.update(accrued_interest=amount, interest_last_calc_date=day)
                if p["entry_date"] != lot["entry_date"]:
                    raise r.ReportInputError("E holding entry date mismatch")
            if managed:
                marked = store.metrics({"positions": list(held.values()), "cash": cash}, cfg)["nav"]
                cash = store.replay_capital(
                    day,
                    state,
                    list(held.values()),
                    cash,
                    marked,
                    close["orders"],
                    decision,
                    close["audit"],
                    new,
                    cfg,
                    store.verified_calendar(reader, day, at, close["refs"], calendar_cache),
                )
            r.same(new["cash"], cash, "E cash differs from confirmed fills")
            r.same(
                new["nav"],
                cash
                + sum(
                    (r.number(p["mark"]) - r.number(p["entry_price"])) * r.number(p["shares"])
                    - r.number(p["accrued_interest"])
                    if credit and p["trade_type"] == "MARGIN_LONG"
                    else r.number(p["mark"]) * r.number(p["shares"])
                    for p in held.values()
                ),
                "E marked NAV mismatch",
            )
            if credit:
                values = store.metrics(new, cfg)
                for name in ("margin_notional", "total_accrued_interest", "maint_ratio"):
                    for snapshot in (new, close["audit"]):
                        if values[name] is None and snapshot.get(name) is None:
                            continue
                        r.same(snapshot[name], values[name], "E credit account metric mismatch")
            r.same(close["audit"]["cash_recon_diff_yen"], 0, "E cash audit unresolved")
            r.same(close["audit"]["ending_equity"], new["nav"], "E close audit NAV mismatch")
            state = deepcopy(new)
        if latest["last_mark"] == asof:
            for field in ("cash", "nav"):
                r.same(latest[field], state[field], "E current state and confirmed closes disagree")
            if managed:
                for field in (
                    "hwm_equity",
                    "locked_withdrawal_cash",
                    "cumulative_withdrawn",
                    "dd_peak_equity",
                    "total_wealth",
                ):
                    r.same(latest[field], state[field], "E cap980 latest capital mismatch")
            if latest["positions"] != state["positions"]:
                raise r.ReportInputError("E latest holdings and confirmed close disagree")
    # The seed has a verified balance but no trading-session observations.
    session_costs = {}
    quality_count = jsf = None
    dd = 0.0 if asof == cfg["seed_date"] else None
    if rows:
        day_orders = [monitor._order(asof, o, True, cfg) for o in close["orders"]]
        session_costs = monitor._cost(day_orders, False)
        quality = monitor._quality(None, True, day_orders)
        quality_count = sum(n for key, n in quality.items() if key.endswith("_hold_count"))
        jsf = decision.get("gate", {}).get("jsf_ready_at_0815")
        dd = close["audit"].get("drawdown_pct")
    state["paper_monitor"] = dict(
        drawdown_pct=dd,
        jsf_ready=jsf,
        board_hold_count=quality_count,
        theory_slip_bp=session_costs.get("theory_slip_bp"),
        total_cost_bp=session_costs.get("total_cost_bp"),
    )
    if credit:
        state["margin_account"] = True
        state["paper_monitor"].update(
            maint_ratio=state.get("maint_ratio"),
            margin_notional=state.get("margin_notional"),
            total_accrued_interest=state.get("total_accrued_interest"),
        )
    state["realized"] = sum(t["net"] for t in trades)
    state["unrealized"] = sum(
        (p["mark"] - p["entry_price"]) * p["shares"]
        - (p["accrued_interest"] if credit and p["trade_type"] == "MARGIN_LONG" else p["entry_fee"])
        for p in state["positions"]
    )
    r.same(
        state["nav"] + (state["cumulative_withdrawn"] if managed else 0.0),
        cfg["capital"] + state["realized"] + state["unrealized"],
        "E total PnL mismatch",
    )
    return state, trades, fees, []


def holdings(state, prices, master, asof):
    r = _api()
    rows = []
    for p in sorted(state["positions"], key=lambda p: (p["code"], p["strategy"])):
        code = p["code"]
        price = prices.get(code, {})
        if price.get("Date") != asof or state["last_mark"] != asof:
            raise r.ReportInputError("E holding official close missing or stale")
        current = r.number(price["C"])
        r.same(current, p["mark"], "E official and saved close disagree")
        financed = p.get("trade_type") == "MARGIN_LONG"
        cost = p["shares"] * p["entry_price"] + (
            p["accrued_interest"] if financed else p["entry_fee"]
        )
        value = p["shares"] * current
        rows.append(
            dict(
                code=code[:4],
                source_code=code,
                strategy=p["strategy"],
                name=(master.get(code, {}).get("CoName") or "名称未確認") + " / " + p["strategy"],
                shares=p["shares"],
                entry_date=p["entry_date"],
                entry_price=p["entry_price"],
                current_price=current,
                price_date=asof,
                cost=cost,
                market_value=value,
                entry_fee=p["entry_fee"],
                unrealized_jpy=value - cost,
                unrealized_pct=(value / cost - 1) * 100,
                note="制度信用買い。未払金利控除後、往復手数料は返済時に計上"
                if financed
                else "取得費用込み。将来の売却費用は未控除",
                **(
                    {
                        "trade_type": p["trade_type"],
                        "accrued_interest": p.get("accrued_interest", 0),
                    }
                    if "trade_type" in p
                    else {}
                ),
            )
        )
    r.same(sum(p["unrealized_jpy"] for p in rows), state["unrealized"], "E unrealized mismatch")
    return rows


def planned(reader, plan, state, next_day, master, *, store=store, credit=False):
    r = _api()
    with closing(_connection(reader, store)) as db:
        row = db.execute("SELECT body FROM decisions WHERE day=?", (next_day,)).fetchone()
    if not row:
        raise r.ReportInputError("翌立会日08:15の買付判定は未記録です。")
    decision = json.loads(row[0])
    _decision(decision, next_day, reader.now, store)
    if decision["signal"] != state["last_mark"]:
        raise r.ReportInputError("E next decision uses stale account")
    book, _ = store.roots(reader.project)
    stopped = any(
        p.exists()
        for p in (
            book / "STOP",
            reader.project / "data/plan-forward/STOP",
            reader.project / "data/swing-forward/STOP",
        )
    )
    rows = []
    for strategy, field in (("D", "d_orders"), ("V", "v_orders")):
        for pick in decision.get(field, []):
            code = pick["code"]
            rows.append(
                dict(
                    code=code[:4],
                    source_code=code,
                    strategy=strategy,
                    name=(master.get(code, {}).get("CoName") or "名称未確認") + " / " + strategy,
                    shares=pick.get("shares"),
                    prev_close=None,
                    limit_price=pick["limit_price"],
                    rank=None,
                    target=next_day,
                    status="canceled_stopped" if stopped else "conditional",
                    reason="停止スイッチにより新規停止"
                    if stopped
                    else (
                        "寄付板・信用余力・維持率で数量確定"
                        if strategy == "D" and pick.get("funding") != "cash"
                        else "寄付板・寄付前現金で数量確定"
                    )
                    if credit
                    else "寄付板・売却後現金・手数料確認後に数量確定。模擬指示",
                )
            )
    reason = (
        "停止スイッチにより新規停止"
        if stopped
        else None
        if rows
        else "保存済み朝判定で買付予定なし"
    )
    return rows, reason, decision
