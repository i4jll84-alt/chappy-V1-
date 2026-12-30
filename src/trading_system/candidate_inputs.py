"""Read the closing archives in a dedicated process. Never run a decision or order writer."""

import json
import math
import sqlite3
import sys
from contextlib import closing
from datetime import date, datetime, timedelta
from importlib import import_module
from pathlib import Path

from trading_system.plan_e_accounts import present_specs
from trading_system.research import plan_e_inputs as rules
from trading_system.research import plan_e_sor as sor
from trading_system.research import plan_f_report, plan_f_sources
from trading_system.research import shared_c_inputs as shared


def read(path):
    return json.loads(path.read_bytes())


def view(rows, notes, *, complete=True, **extra):
    return dict(rows=rows, notes=notes, complete=complete, **extra)


def pending(reason):
    return view([], [reason], complete=False)


def d_estimate(row, cfg, off, state, v_orders=(), v_capital=None, eligible=False):
    """One name in isolation. No invented JSF values or entry permissions."""
    d = cfg["d"]
    lot = cfg["lot"]
    price = math.floor(row.Close * d["limit_mult"])
    if off is None:
        return price, None, "地合い未確認"
    if state and state["halt_active"]:
        return price, 0, "口座の新規停止"
    if state and any(p["strategy"] == "D" and p["code"] == row.Code for p in state["positions"]):
        return price, 0, "保有中"
    factor = d["headwind_factor"] if off else 1
    if factor == 0:
        return price, 0, "逆風で新規停止"
    lots = min(
        math.floor(d["position_cap"] * factor / (price * lot)),
        math.floor(d["risk_cap"] * factor / (row.ATR14 * d["stop_atr"] * lot)),
    )
    if lots <= 0:
        return price, 0, "資金・リスク上限で単元未満"
    shares = lot * lots
    if not state:
        return price, shares, "余力照合前の単独上限"
    order = dict(
        code=row.Code,
        limit_price=price,
        shares=shares,
        reserve=price * shares * (1 + cfg["fee_rate"]) + cfg["fee_fixed"],
        margin_eligible=eligible,
    )
    basis = state.get("effective_equity", state["nav"])
    doc = dict(
        d_orders=[order],
        v_orders=[dict(o) for o in v_orders],
        d_capital=basis * cfg["d_weight"] * factor,
        v_capital=v_capital if v_capital is not None else basis * cfg["v_weight"],
        gate=dict(regime_headwind=bool(off)),
    )
    if cfg.get("funding_policy") == "reserve_v_then_cash_first":
        from trading_system.research.plan_e_cash_first.inputs import freeze_funding

        freeze_funding(doc, state, cfg)
        qty = doc["d_orders"][0]["sor_preopen_max_qty"] if doc["d_orders"] else 0
    else:
        if cfg.get("margin") and not eligible:
            return price, 0, "制度信用対象外・未確認"
        qty = sor.preopen_caps(doc, state, cfg)["D", row.Code]
    return price, int(qty), "" if qty else "余力・資金枠を確認"


def quarter(book, signal, target, asof, config_hash):
    path = book / "ledger.sqlite"
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        r = db.execute("SELECT body FROM quarters WHERE day=?", (target,)).fetchone()
    if not r:
        return None
    q = json.loads(r[0])
    stamp = datetime.fromisoformat(q["recorded_at"])
    if stamp.utcoffset() is None:
        return None
    stamp = stamp.astimezone(asof.tzinfo)
    if (
        q["target"] == target
        and q["signal"] == signal
        and stamp.date().isoformat() == signal
        and stamp <= asof
        and q["config_hash"] == config_hash
        and q["v_ready"] is True
    ):
        return q
    return None


def plan_e(project, signal, target, asof, package, frame, master, off):
    journal = import_module("trading_system.research." + package + ".store")
    cfg = sor.order_config(target, journal.config(project))
    book, _ = journal.roots(project)
    state_path = book / "state.json"
    state = (
        read(state_path)
        if state_path.is_file() and state_path.stat().st_mtime <= asof.timestamp()
        else None
    )
    if state and (state["last_mark"] != signal or state["config_hash"] != journal.CONFIG_HASH):
        state = None
    notes = [
        "地合い未確認" if off is None else "逆風" if off else "通常地合い",
        "日証金・規制・権利落ち未照合",
    ]
    if not state:
        notes.append("引け残高待ち・D株数は余力照合前")
    elif state["halt_active"]:
        notes.append("口座の新規停止")
    rebalance = signal[:7] != target[:7] and int(signal[5:7]) in cfg["v"]["months"]
    q = quarter(book, signal, target, asof, journal.CONFIG_HASH) if rebalance else None
    notes.append(("V確定済み" if q else "Vの夜間判定待ち") if rebalance else "V入替なし")
    buys = q["v_orders"] if q else []
    raw = rules._d_raw(frame, cfg).sort_values(
        ["RSI5", "Turnover", "Code"], ascending=[True, False, True]
    )
    rows = []
    for r in raw.itertuples():
        m = master.get(r.Code, {})
        eligible = m.get("Mkt") in ("0111", "0112", "0113") and str(m.get("Mrgn")) in ("1", "2")
        price, qty, note = d_estimate(
            r, cfg, off, state, buys, q["v_capital"] if q else None, eligible
        )
        if rebalance and not q and cfg.get("funding_policy") == "reserve_v_then_cash_first":
            qty, note = None, "V資金確定待ち"
        rows.append(dict(code=r.Code, kind="D", price=price, qty=qty, note=note))
    if buys:
        caps = {}
        if state:
            doc = dict(
                d_orders=[], v_orders=buys, v_capital=q["v_capital"], gate=dict(regime_headwind=off)
            )
            caps = sor.preopen_caps(doc, state, cfg)
        for o in buys:
            qty = caps.get(("V", o["code"]))
            if state and state["halt_active"]:
                qty = 0
            rows.append(
                dict(
                    code=o["code"],
                    kind="V",
                    price=o["limit_price"],
                    qty=qty,
                    note="入替予定・朝再確認",
                )
            )
    return view(
        rows,
        notes,
        complete=not rebalance or bool(q),
        config_hash=journal.CONFIG_HASH,
        close_ready=bool(state),
        regime="unknown" if off is None else ("headwind" if off else "normal"),
    )


def early_financials(engine, source, sessions, signal):
    """The daily summary for the signal date may arrive after the evening preview.
    Use its saved early receipt only. Earlier required dates stay strict.
    """
    import pandas as pd

    from trading_system.research.a0_5_inputs import bulk, market_pages

    refs = []
    first = (date.fromisoformat(signal) - timedelta(days=800)).isoformat()
    hist = bulk(source.history, "/fins/summary", engine.FIN, first, signal, source.cutoff, refs)
    if not hist:
        raise ValueError("financial_history_missing")
    rows, stamps = [], {}
    required = set(sessions[-11:])
    for day in sorted(set(source.receipts) | required):
        if not first <= day <= signal:
            continue
        rec = source.receipts.get(day)
        early, stamp = [], None
        if rec and "financials" in rec["jobs"]:
            early = market_pages(source.root, rec, "financials", "DiscDate", source.cutoff, refs)
            if any(set(engine.FIN) - set(r) for r in early):
                raise ValueError("financial_fields_missing")
            stamp = rec["completed_at"]
        if day == signal and not stamp:
            raise ValueError("early_summary_missing")
        final = plan_f_sources.daily(
            source.project,
            "summary",
            day,
            source.cutoff,
            required=day in required and day != signal,
        )
        data, stamp, ref = engine.choose_financials(day, early, final, stamp)
        if data or ref or day == signal:
            rows.extend(data)
            stamps[day] = stamp
    base = pd.concat(hist, ignore_index=True).drop_duplicates()
    df = pd.concat(
        [base[~base.DiscDate.isin(stamps)], pd.DataFrame(rows, columns=engine.FIN)],
        ignore_index=True,
    )
    if df.duplicated(["Code", "DiscNo"]).any():
        raise ValueError("disclosure_conflict")
    df = df.fillna("")
    for col in engine.FIN[-5:]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return engine.releases(df.sort_values(["DiscDate", "DiscTime", "DiscNo"]), sessions, stamps)


def f_data(engine, source, sessions, signal, bars):
    import pandas as pd

    project, asof = source.project, source.cutoff
    notes = []
    if plan_f_sources.daily(project, "summary", signal, asof, required=False) is None:
        notes.append("速報決算・確報待ち")
        news, active = early_financials(engine, source, sessions, signal)
    else:
        news, active = engine.financials(source, sessions, signal, [], {"summary": []})
    blocked = {}
    for day in sessions[-6:]:
        part = plan_f_sources.daily(project, "margin-alert", day, asof, required=day != signal)
        if part is None:
            notes.append("当日分信用規制未照合")
        else:
            blocked[day] = {r["Code"] for r in part[0] if plan_f_sources.restriction(r)}
    balances, missing = engine.stock_loan(project, sessions, asof, [])
    if missing:
        notes.append("貸株残の不足あり")
    masters = [pd.DataFrame(source.daily(d)["master"]) for d in sessions[-6:]]
    index = (
        source.table("index", sessions[-60], signal)
        .set_index("Date")
        .C.reindex(sessions[-60:])
        .astype(float)
        .to_numpy()
    )
    data = engine.signal_frame(
        source,
        sessions,
        bars[bars.Date.ge(sessions[-26])],
        masters,
        index,
        balances,
        news,
        active,
        blocked,
    )
    return data, notes


def plan_f(project, signal, asof, source, sessions, bars):
    # Only the installed V1 engine is used, in the stand-alone preview process.
    path = project / "data/plan-forward/engines/F-08de43b"
    if not (path / "roadmap_validation/plan_f_inputs.py").is_file():
        return pending("Fの選定用モジュールなし")
    sys.path.insert(0, str(path.resolve()))
    try:
        from roadmap_validation import p3_daily_runner as runner
        from roadmap_validation import plan_f_inputs as engine
        from roadmap_validation.plan_f import CFG, VERSION, seal
    finally:
        sys.path.pop(0)
    if VERSION != plan_f_report.VERSION or not Path(engine.__file__).resolve().is_relative_to(
        path.resolve()
    ):
        return pending("Fの版を確認")
    data, notes = f_data(engine, source, sessions, signal, bars)
    close = plan_f_report.root(project) / "sessions" / signal / "close.json"
    state = None
    if close.is_file():
        rec = read(close)
        digest = rec.pop("digest")
        if (
            seal(rec) != digest
            or rec["state"]["version"] != VERSION
            or rec["state"]["last_mark"] != signal
        ):
            return pending("Fの引け残高を確認")
        if datetime.fromisoformat(rec["recorded_at"]) <= asof:
            state = rec["state"]
    if not state:
        notes.append("引け残高待ち")
    notes.append("朝に順位・1日1銘柄枠を確認")
    rows = []
    for tag, key, score in (
        ("E1", "e1_raw_candidates", "turnover_mult"),
        ("AF", "af_candidates", "bo_vol_mult"),
    ):
        for item in runner._ranked(data[key], score):
            code = item["code"]
            price = round(float(data["day_px"].loc[code, "close"]) * CFG.gap_limit_ratio, 2)
            qty, note = None, ""
            if state:
                candidate = dict(
                    code=code,
                    tag="ME_" + tag,
                    sector=item["sector33"],
                    disclosure_session=None,
                    reaction_alignment=None,
                    skip_reason=None,
                )
                if code in state["positions"]:
                    qty, note = 0, "already_held"
                else:
                    orders = runner._plan(
                        [candidate],
                        state["positions"],
                        data["day_px"],
                        state["nav"],
                        data["me_cap_ratio"],
                        CFG,
                    )
                    qty = orders[0]["shares"] if orders else 0
                    note = candidate["skip_reason"] or ""
            rows.append(dict(code=code, kind=tag, price=price, qty=qty, note=note))
    return view(rows, notes, regime=data["regime_name"], close_ready=bool(state))


def build(project, signal, target, asof):
    """A bad account or F receipt must not hide other screens."""
    source, dates, bars, master = shared._market(project, signal, asof)
    if source.calendar(signal, target) != [signal, target]:
        raise ValueError("session_mismatch")
    names = {m["Code"]: m for m in source.daily(signal)["master"]}
    plans = {}
    try:
        frame = shared._features(bars, dates, master)
    except Exception:
        frame = None
    try:
        off = bool(rules._topix(source, dates, signal)[2])
    except Exception:
        off = None
    for key, package, _, _ in present_specs(project):
        account = "E_v2" if key == "E" else key
        try:
            if frame is None:
                raise ValueError("features_unavailable")
            plans[account] = plan_e(project, signal, target, asof, package, frame, names, off)
        except Exception as exc:
            plans[account] = pending("E選定資料を確認（" + type(exc).__name__ + "）")
    if plan_f_report.present(project):
        try:
            plans["F"] = plan_f(project, signal, asof, source, dates, bars)
        except plan_f_sources.MissingInput:
            plans["F"] = pending("過去の決算・規制原本を確認")
        except Exception as exc:
            plans["F"] = pending("F選定資料を確認（" + type(exc).__name__ + "）")
    return plans, {code: m.get("CoName") or "" for code, m in names.items()}
