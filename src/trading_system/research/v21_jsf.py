"""Bind the two JSF balances used in the morning decision to dated local receipts."""

import hashlib
import io
import json
from datetime import datetime

import numpy as np
import pandas as pd

CREDIT_FIELDS = ["jsf_loan", "jsf_stock", "jsf_net_balance", "jsf_restricted"]
BALANCE_FIELDS = ["融資残高（株）", "貸株残高（株）", "差引残高（株）"]


def read_archive_day(root, day, cutoff):
    folder = root / day
    meta = json.loads((folder / "manifest.json").read_bytes())
    received = datetime.fromisoformat(meta["available_at"])
    if received.utcoffset() is None or meta["date"] != day or received > cutoff:
        raise ValueError(f"申込日または受領期限不一致 {day}")
    content = {}
    for name in ("all.csv", "7203.csv", "form.html"):
        body = (folder / name).read_bytes()
        if hashlib.sha256(body).hexdigest() != meta["hashes"][name]:
            raise ValueError(f"日証金ファイルのハッシュ不一致 {day} {name}")
        if name.endswith(".csv"):
            content[name] = pd.read_csv(
                io.BytesIO(body), dtype=str, encoding="cp932", keep_default_na=False
            )
    all_rows = content["all.csv"]
    detail = content["7203.csv"]
    market = all_rows.loc[(all_rows["市場区分"] == "東証") & (all_rows["銘柄コード"] == "7203")]
    ref = detail.loc[
        (detail["申込日"] == day.replace("-", ""))
        & (detail["市場区分"] == "東証")
        & (detail["銘柄コード"] == "7203")
    ]
    if (
        len(ref) != 1
        or len(market) != 1
        or any(
            not market.iloc[0][k].strip() or market.iloc[0][k] != ref.iloc[0][k]
            for k in BALANCE_FIELDS
        )
    ):
        raise ValueError(f"全銘柄ファイルと日付入り照合明細が不一致 {day}")
    return all_rows.assign(申込日=day)


def joined_frame(runner, raw, day, history):
    frame, status = runner._parse_single_jsf_df(raw, day)
    if status != "OK" or frame.code5.duplicated().any():
        raise ValueError(f"invalid_jsf_rows:{day}")
    eligible = history.loc[
        (history.date == day) & np.isfinite(history.close) & history.close.gt(0), "code5"
    ]
    valid = frame.code5.isin(eligible) & np.isfinite(frame.jsf_net_balance)
    count = int(frame.loc[valid, "code5"].nunique())
    return frame, count


def morning_credit(runner, history, sessions, today):
    history = history.drop(columns=CREDIT_FIELDS, errors="ignore")
    data = []
    evidence = runner.jsf_evidence
    try:
        if list(sessions[-2:]) != runner.jsf_days:
            raise ValueError("jsf_price_session_mismatch")
        for day in runner.jsf_days:
            if day not in runner.jsf_inputs:
                raise ValueError(f"no_timely_jsf_receipt:{day}")
            source, path = runner.jsf_inputs[day]
            if day in runner.late_close_days:
                raise ValueError(f"closing_prices_received_after_cutoff:{day}")
            raw = read_archive_day(path.parent.parent, day, runner.jsf_asof)
            if hashlib.sha256(path.read_bytes()).hexdigest() != source["sha256"]:
                raise ValueError(f"jsf_manifest_changed:{day}")
            frame, count = joined_frame(runner, raw, day, history)
            evidence["joined_counts"][day] = count
            if count < runner.cfg.min_valid_jsf_symbols:
                raise ValueError(f"insufficient_jsf_join:{day}:{count}")
            data.append(frame.assign(date=day))
        result = history.merge(
            pd.concat(data), on=["date", "code5"], how="left", validate="one_to_one"
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        evidence["reason"] = str(exc)
        return history.assign(
            jsf_loan=np.nan, jsf_stock=np.nan, jsf_net_balance=np.nan, jsf_restricted=True
        ), "READ_ERROR"
    evidence["verified"] = True
    return result, "OK"
