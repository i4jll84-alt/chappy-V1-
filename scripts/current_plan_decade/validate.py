"""Check the published daily ledgers and compare price features against frozen controls."""

import argparse
import json
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
from build_inputs import dump, sha


def validate(out, lab, final, other_ab, other_c):
    accounts = ("A", "A20", "B", "B10", "C")
    evidence = {"ledger_checks": {}, "input_sha256": {}, "sources": {}, "reference_candidates": {}}
    for k in [
        "market.parquet",
        "credit.parquet",
        "signals.parquet",
        "bars.parquet",
        "topix.csv",
        "credit-sources.json",
        "market-sources.json",
    ]:
        evidence["input_sha256"][k] = sha(out / k)
    for name in accounts:
        comparison = other_c if name == "C" else other_ab
        for suffix in ("daily.csv", "trades.csv", "summary.json"):
            path = final / f"{name}-{suffix}"
            if sha(path) != sha(comparison / path.name):
                raise ValueError(f"Independent replay differs: {path}")
            evidence["ledger_checks"][path.name] = sha(path)
        e = pd.read_csv(final / f"{name}-daily.csv")
        t = pd.read_csv(final / f"{name}-trades.csv")
        x = json.loads((final / f"{name}-summary.json").read_bytes())["windows"]
        assert (
            len(x) == 8 and e.date.is_unique and e.date.is_monotonic_increasing and len(e) == 2440
        )
        assert np.isclose(e.nav.iloc[-1], x[0]["final"]) and len(t) == x[0]["trades"]
        assert x[1]["sessions"] + x[2]["sessions"] == sum(w["sessions"] for w in x[3:]) == 2439
        assert (e.fees.diff().dropna() >= -1e-7).all() and (e.interest.diff().dropna() >= 0).all()
        assert np.isclose((e.nav / e.nav.cummax() - 1).min() * 100, x[0]["dd_pct"])
        assert abs((e.nav.iloc[-1] / e.nav.iloc[0] - 1) * 100 - x[0]["return_pct"]) < 1e-8
    reg = duckdb.connect()
    reg.read_parquet(str(out / "signals.parquet")).create_view("p")
    for name, file, where, flag, param, key, rank in [
        (
            "AB",
            "plan-b-v22-alloc-20261129-verified-inputs/pool.parquet",
            "r.close<=4000",
            "AB",
            "r.atr14-p.ATR14",
            "r.code5=p.Code and r.date=p.Date",
            "r.ret_20d-p.RetAB",
        ),
        (
            "CD",
            "boost-and-b-mdd-20261202/inputs/d_signals.parquet",
            "true",
            "D",
            "r.ATR14-p.ATR14",
            "r.Code=p.Code and r.Date=p.Date",
            "r.RSI5-p.RSI5",
        ),
        (
            "CB",
            "plan-b-improvement-20261202/inputs/adjusted_ranks.parquet",
            "r.rsi",
            "CB",
            "r.ATR14-p.ATR14",
            "r.Code=p.Code and r.Date=p.Date",
            "r.RSI5-p.RSI5",
        ),
    ]:
        path = lab / "runs" / file
        reg.read_parquet(str(path)).create_view("r", replace=True)
        query = (
            f"select count(*),count(*) filter(where p.Code is null or not p.{flag}),"
            f"max(abs({param})),max(abs({rank})) from r left join p on {key} where {where}"
        )
        n, lost, atr_diff, indicator_diff = reg.sql(query).fetchone()
        assert n > 0 and lost == 0 and max(atr_diff, indicator_diff) < 1e-8, (
            name,
            n,
            lost,
            atr_diff,
            indicator_diff,
        )
        evidence["reference_candidates"][name] = dict(
            n=n,
            lost=lost,
            atr_max_error=atr_diff,
            indicator_max_error=indicator_diff,
            sha256=sha(path),
        )
    for folder in ("abc-stop-limits-20261201", "final-shared-interest-20261202"):
        module = lab / "runs/git-worktrees" / folder / "strategy_lab"
        evidence["sources"][folder] = {path.name: sha(path) for path in sorted(module.glob("*.py"))}
    pd.concat(
        [
            pd.DataFrame(json.loads((final / f"{name}-summary.json").read_bytes())["windows"])
            for name in accounts
        ]
    ).to_csv(final / "all-periods.csv", index=False, encoding="utf-8-sig")
    dump(final / "validation.json", evidence)
    print(
        "Validated independent runs for all five books and eight periods; reference candidates",
        evidence["reference_candidates"],
        flush=True,
    )


if __name__ == "__main__":
    arg = argparse.ArgumentParser()
    for k in ("input", "lab", "final", "other_ab", "other_c"):
        arg.add_argument(k, type=Path)
    a = arg.parse_args()
    validate(a.input, a.lab, a.final, a.other_ab, a.other_c)
