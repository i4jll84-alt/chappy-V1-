"""Fixed loss floors for the independently enrolled V21 paper accounts."""

from decimal import ROUND_HALF_EVEN, Decimal


def policy(rate):
    if rate is not None and (type(rate) not in (int, float) or not 0 < rate < 1):
        raise ValueError("invalid_hard_stop_loss_pct")
    return rate


def stop_levels(entry, atr_stop, rate):
    normal = round(atr_stop, 1)
    hard = None
    reason = "stop_loss_atr"
    if rate is not None:
        pct = Decimal(str(rate))
        hard = float(
            (Decimal(str(entry)) * (1 - pct)).quantize(Decimal("0.1"), rounding=ROUND_HALF_EVEN)
        )
        if hard > normal:
            reason = f"stop_loss_hard_{float(pct * 100):g}pct"
    return dict(
        atr_stop_price=normal,
        hard_stop=hard,
        stop_price=max(normal, hard) if hard is not None else normal,
        stop_reason=reason,
    )


def entry_basis(position):
    lots = position["lots"]
    return sum(Decimal(str(lot["unit_price"])) * lot["shares"] for lot in lots) / sum(
        lot["shares"] for lot in lots
    )


def apply_positions(native, orders, rate):
    if rate is None:
        return
    by_code = {}
    for position in native["positions"]:
        levels = stop_levels(entry_basis(position), position["stop_price"], rate)
        position.update(levels)
        by_code[position["code5"]] = levels
    for order in orders:
        if order["区分"] == "保有継続(逆指値設定)":
            levels = by_code[order["コード5桁"]]
            order.update(levels)
            order["指値または逆指値"] = levels["stop_price"]
            if levels["stop_reason"] != "stop_loss_atr":
                order["理由"] = f"固定率損切り下限（買値から{rate:.0%}）"
