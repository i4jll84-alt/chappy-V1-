"""Plan E target and maturity rules shared by cash and margin paper settlement."""

from .. import c500_mufg as market
from .. import sor_exits


def remaining(
    p, day, bar, cfg, positions, observations, entry_known, missing, released, sell, hold
):
    code = p["code"]
    close_price = bar["Close"]
    if day < sor_exits.START:
        # Preserve the archived execution contract for dated journal rechecks.
        if p["strategy"] == "D":
            low = bar["Low"]
            if low <= p["stop_price"] and not p.get("sell_next_open", False):
                hits = []
                for at, board, _ in observations.get(code, ([], None))[0]:
                    for field in ("LowPrice", "CurrentPrice"):
                        hit = market.receipt(board, field, at, day)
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
                    return
            days = p.get("hold_days", 1) + (p.get("entry_date") != day)
            p["hold_days"] = days
            if days >= cfg["d"]["max_days"] and not p.get("sell_next_open", False):
                event = market.timestamp(f"{day}T15:30:00+09:00")
                sell(p, event, close_price, "CLOSE", "day8_close")
                if p not in positions:
                    return
            elif close_price >= p["entry_price"] + cfg["d"]["target_atr"] * p["atr14"]:
                p["sell_next_open"], p["sell_reason"] = True, "target_next_open"
        else:
            p["hold_days"] = p.get("hold_days", 1) + (p.get("entry_date") != day)
        if p.get("corporate_exit_close") == day and p in positions and not p.get("sell_next_open"):
            event = market.timestamp(f"{day}T15:30:00+09:00")
            sell(p, event, close_price, "CLOSE", "corporate_exit")
            if p not in positions:
                return
        return
    key = p["strategy"], code
    days = p.get("hold_days", 1) + (p.get("entry_date") != day)
    p["hold_days"] = days
    if p.get("sell_next_open") and key not in released:
        return
    is_d = p["strategy"] == "D"
    deadline = None
    if is_d and days >= cfg["d"]["max_days"]:
        deadline = "day8_close"
    elif p.get("corporate_exit_close") == day:
        deadline = "corporate_exit"
    try:
        action = sor_exits.next_exit(
            day,
            observations.get(code, ([], None))[0],
            low=bar["Low"],
            close=close_price,
            stop=p["stop_price"] if is_d else None,
            deadline=deadline,
            after=released.get(key) or entry_known.get(key),
        )
    except sor_exits.BoardHold as exc:
        hold(
            p,
            "SELL",
            "INTRADAY_STOP",
            None,
            p["stop_price"],
            p["shares"],
            missing.get(code, str(exc)),
        )
        return
    if action:
        sell(p, *action)
    elif (
        is_d
        and not p.get("sell_next_open")
        and (close_price >= p["entry_price"] + cfg["d"]["target_atr"] * p["atr14"])
    ):
        p["sell_next_open"], p["sell_reason"] = True, "target_next_open"
