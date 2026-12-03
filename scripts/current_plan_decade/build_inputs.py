"""Build verified, local price, reference and retrospective JSF inputs for the frozen decade."""

import argparse
import hashlib
import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

import duckdb
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

END = "2026-12-02"
FIRST_OFFICIAL = "2023-10-31"
COLUMNS = [
    "Date",
    "Code",
    "O",
    "H",
    "L",
    "C",
    "Vo",
    "Va",
    "AdjFactor",
    "UL",
    "LL",
    "ExRT",
    "Mkt",
    "ProdCat",
    "S33",
    "CoName",
]


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def checked(path, expected, refs):
    actual = sha(path)
    if actual != expected:
        raise ValueError(f"Source checksum changed: {path}")
    refs[str(path)] = actual


def dump(path, value):
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=1, allow_nan=False), encoding="utf8"
    )


def prices(project, out):
    from trading_system.research.daytrade_universe import dated_inputs

    history = project / "data/jquants/history"
    manifest = history / "quality-20261031.json"
    meta = read(manifest)
    assert not any(meta["checks"].values())
    refs = {str(manifest): sha(manifest)}
    names = {
        "/equities/bars/daily": "bars",
        "/equities/master": "master",
        "/indices/bars/daily/topix": "idx",
        "/markets/calendar": "calendar",
    }
    paths = {s: [] for s in names.values()}
    for row in meta["input_manifest"]:
        path = history / row["parquet_path"]
        if row["endpoint"] in names:
            checked(path, row["parquet_sha256"], refs)
            paths[names[row["endpoint"]]].append(str(path))
    db = duckdb.connect()
    db.execute("SET threads=3")
    db.execute("SET memory_limit='2300MB'")
    db.execute("SET temp_directory=?", [str(out / "spill")])
    for name, files in paths.items():
        db.from_parquet(files).create_view(name)
    cal = [
        r[0]
        for r in db.execute(
            "SELECT Date FROM calendar WHERE HolDiv IN ('1','2') "
            "AND Date BETWEEN '2016-10-03' AND ? AND Date <> '2020-10-01' ORDER BY 1",
            [END],
        ).fetchall()
    ]
    assert cal == sorted(set(cal)) and cal[-1] == END
    nums = COLUMNS[2:11]
    bfields = ",".join("try_cast(b." + k + " as double) as " + k for k in nums)
    db.execute(
        f"""CREATE TEMP TABLE market AS SELECT b.Date,b.Code,{bfields},
            cast(b.ExRT as varchar) as ExRT,
                 m.Mkt,m.ProdCat,m.S33,m.CoName
            FROM bars b JOIN master m USING(Date,Code)
            WHERE right(b.Code,1)='0' AND b.Date <> '2020-10-01' AND b.Date BETWEEN ? AND ?""",
        [cal[0], meta["end"]],
    )
    for day in (d for d in cal if d > meta["end"]):
        bars, master, receipts = dated_inputs(
            project / "data/jquants", [day], datetime.fromisoformat(day + "T23:59:59+09:00")
        )
        for r in receipts:
            refs[str(r.get("manifest") or r["page"])] = r["sha256"]
        frame = pd.DataFrame(
            [
                [
                    day,
                    c,
                    *[v[0].get(k) for k in COLUMNS[2:12]],
                    *[master[c][k] for k in COLUMNS[12:]],
                ]
                for c, v in bars.items()
                if c.endswith("0")
            ],
            columns=COLUMNS,
        )
        db.register("recent", frame)
        db.execute("INSERT INTO market SELECT * FROM recent")
        db.unregister("recent")
    actual = [r[0] for r in db.execute("SELECT DISTINCT Date FROM market ORDER BY 1").fetchall()]
    assert actual == cal, [sorted(set(actual) - set(cal)), sorted(set(cal) - set(actual))]
    assert not db.execute(
        "SELECT 1 FROM market GROUP BY Date,Code HAVING count(*)>1 LIMIT 1"
    ).fetchall()
    db.execute(
        "COPY (SELECT * FROM market ORDER BY Code,Date) "
        "TO ? (FORMAT PARQUET, ROW_GROUP_SIZE 65000)",
        [str(out / "market.parquet")],
    )
    topix = dict(
        db.execute(
            "SELECT Date,cast(C as double) FROM idx WHERE Date <= ? ORDER BY Date", [meta["end"]]
        ).fetchall()
    )
    wanted = {d for d in cal if d > meta["end"]}
    latest = {}
    for folder in sorted((project / "data/jquants/market_financial/topix/normalized").iterdir()):
        if not (folder / "manifest.json").is_file():
            continue
        path = folder / "topix_versions.parquet"
        if not path.is_file():
            continue
        df = pd.read_parquet(
            path, columns=["target_date", "close", "quality_status", "available_at"]
        )
        df["day"] = df.target_date.astype(str)
        df = df[df.day.isin(wanted) & df.quality_status.eq("ok")]
        if df.empty:
            continue
        checked(path, read(folder / "manifest.json")["files"]["topix_versions"]["sha256"], refs)
        for v in df.itertuples():
            key = (str(v.available_at), str(folder))
            if v.day not in latest or key > latest[v.day][0]:
                latest[v.day] = key, float(v.close)
    topix.update({d: v[1] for d, v in latest.items()})
    assert all(d in topix for d in cal), sorted(set(cal) - topix.keys())
    pd.DataFrame({"Date": cal, "Close": [topix[d] for d in cal]}).to_csv(
        out / "topix.csv", index=False
    )
    dump(out / "market-sources.json", refs)
    print("market and TOPIX ready", len(cal), flush=True)


def balances(project, out):
    from trading_system.research.irbank_compare import FIELDS, aggregate

    archive = project / "data/irbank_jsf"
    refs, conflicts = {}, Counter()
    schema = pa.schema(
        [("Date", pa.string()), ("Code", pa.string()), ("loan", pa.int64()), ("stock", pa.int64())]
    )
    f = out / "credit.parquet"
    with pq.ParquetWriter(f, schema, compression="zstd") as writer:
        buffer = []

        def flush():
            if buffer:
                writer.write_table(pa.Table.from_pylist(buffer, schema=schema))
                buffer.clear()

        for i, folder in enumerate(sorted((archive / "raw").iterdir())):
            if not folder.is_dir():
                continue
            code = folder.name
            byday = {}
            for path in sorted(folder.glob("*/receipt.json")):
                m = read(path)
                if m["http_status"] == 404:
                    continue
                assert (
                    m["http_status"] == 200
                    and m["code"] == code
                    and m["to"] == path.parent.name
                    and m["exchange"] == "XTKS"
                    and m["period"] == "1y"
                ), path
                raw = path.with_name("response.json")
                checked(raw, m["sha256"], refs)
                doc = read(raw)
                assert (
                    str(doc["security_code"]) == code
                    and doc["period"] == "1y"
                    and doc["exchange"] == "XTKS"
                )
                for r in doc["days"]:
                    day = r["date"]
                    if not "2016-11-25" <= day < FIRST_OFFICIAL:
                        continue
                    a, b = r["loan_balance"], r["stock_loan_balance"]
                    if None in (a, b):
                        continue
                    assert a >= 0 and b >= 0 and a - b == r["net_balance"] and day <= m["to"]
                    val = (m["retrieved_at"], a, b)
                    if day in byday and byday[day][1:] != val[1:]:
                        conflicts["overlapping_different"] += 1
                    if day not in byday or val[0] > byday[day][0]:
                        byday[day] = val
            buffer.extend(
                {"Date": d, "Code": code + "0", "loan": v[1], "stock": v[2]}
                for d, v in byday.items()
            )
            if len(buffer) > 80000:
                flush()
            if i and i % 500 == 0:
                print("IRBANK codes", i, flush=True)
        flush()
        sources = {}

        def add(day, path, stamp, expected):
            if FIRST_OFFICIAL <= day <= END:
                key = (stamp, str(path))
                if day not in sources or key > sources[day][0]:
                    sources[day] = (key, path, expected)

        hist = project / "data/free-market/jsf-history"
        for path in (hist / "days").glob("*.json"):
            m = read(path)
            if m.get("state") == "checked":
                assert path.stem == m["date"]
                add(m["date"], hist / m["csv"]["path"], m["available_at"], m["csv"]["sha256"])
        for root in (
            project / "data/swing-forward/credit",
            project
            / "data/offline-verification/swing-decade-capitals-20261118"
            / "free-jsf/data/swing-forward/credit",
            project / "data/free-market/jsf-postclose",
        ):
            for path in root.rglob("manifest.json"):
                m = read(path)
                if "all.csv" in m.get("hashes", {}):
                    add(
                        m["date"],
                        path.parent / "all.csv",
                        m.get("available_at") or m["observed_at"],
                        m["hashes"]["all.csv"],
                    )
        for path in (archive / "diagnostics").glob("jsf-*/receipt.json"):
            m = read(path)
            add(
                m["date"],
                path.parent / "all.csv",
                m.get("retrieved_at") or m.get("available_at") or "9999",
                m["sha256"],
            )
        for day, (_, path, h) in sorted(sources.items()):
            checked(path, h, refs)
            rows, stats = aggregate(path.read_bytes())
            buffer.extend(
                {"Date": day, "Code": c, "loan": int(r[FIELDS[0]]), "stock": int(r[FIELDS[1]])}
                for c, r in rows.items()
            )
            conflicts["official_codes_unobserved"] += len(stats["unobserved_codes"])
            if len(buffer) > 80000:
                flush()
        flush()
    dump(
        out / "credit-sources.json",
        {"files": refs, "issues": conflicts, "official_dates": sorted(sources)},
    )
    print("credit ready", len(refs), len(sources), flush=True)


if __name__ == "__main__":
    arg = argparse.ArgumentParser()
    arg.add_argument("phase", choices=("prices", "balances"))
    arg.add_argument("project", type=Path)
    arg.add_argument("output", type=Path)
    args = arg.parse_args()
    sys.path.insert(0, str(args.project / "src"))
    (prices if args.phase == "prices" else balances)(args.project, args.output)
