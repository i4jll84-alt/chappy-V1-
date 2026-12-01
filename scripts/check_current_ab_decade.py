"""Inspect the frozen A/B decade's local evidence without fetching or changing any account."""

import argparse
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

START = "2016-11-30"
END = "2026-11-30"
JST = timezone(timedelta(hours=9))


def read(path):
    return json.loads(path.read_bytes())


def inspect(project, lab):
    archive = project / "data/irbank_jsf"
    universe = read(archive / "universe.json")
    codes = set(universe["codes"]) | set(universe["boundary_only_codes"])
    completed = set()
    for state_path in (archive / "state/history").glob("*.json"):
        state = read(state_path)
        if (
            state.get("state") == "complete"
            and state.get("start") == universe["history_start"]
            and state.get("end") == universe["history_end"]
            and state.get("code") == state_path.stem
            and state.get("pages")
        ):
            completed.add(state_path.stem)
    input_path = lab / "runs/plan-b-v22-alloc-20261129-verified-inputs/inputs.json"
    calendar = read(input_path)["calendar"]
    if calendar != sorted(set(calendar)):
        raise ValueError("invalid trading calendar")
    left, right = calendar.index(START), calendar.index(END)
    receipts = {}
    history = project / "data/free-market/jsf-history"
    for day in calendar[left - 1 : right]:
        versions = []
        csv_manifest = history / "days" / (day + ".json")
        if csv_manifest.is_file():
            entry = read(csv_manifest)
            if entry["date"] == day and entry.get("state") == "checked":
                csv = entry["csv"]
                if (history / csv["path"]).is_file():
                    versions.append((csv["sha256"], entry["available_at"]))
        folder = project / "data/swing-forward/credit" / day
        credit = folder / "manifest.json"
        if credit.is_file():
            entry = read(credit)
            if entry.get("date") == day and (folder / "all.csv").is_file():
                versions.append((entry["hashes"]["all.csv"], entry["available_at"]))
        for _, stamp in versions:
            if datetime.fromisoformat(stamp).utcoffset() is None:
                raise ValueError("input availability lacks a time zone")
        receipts[day] = sorted(set(versions))
    with_sources = timely = 0
    for i in range(left + 1, right + 1):
        cutoff = datetime.fromisoformat(calendar[i] + "T08:15:00").replace(tzinfo=JST)
        pair = [receipts[d] for d in calendar[i - 2 : i]]
        with_sources += all(pair)
        timely += all(any(datetime.fromisoformat(t) <= cutoff for _, t in group) for group in pair)
    return {
        "start_close": START,
        "end_close": END,
        "expected_sessions": right - left,
        "irbank_archive_codes": len(codes),
        "irbank_codes_with_terminal_pagination": len(codes & completed),
        "sessions_with_both_official_csv_files": with_sources,
        "sessions_with_both_local_receipts_by_0815": timely,
        "official_receipt_metadata_sha256": hashlib.sha256(
            json.dumps(receipts, sort_keys=True).encode()
        ).hexdigest(),
        "scope": (
            "Inventory of two standard archives only. Verify raw balances, restrictions and "
            "inputs before replay. Equivalent audited sources can also satisfy a requirement."
        ),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--lab", type=Path)
    args = parser.parse_args()
    project_path = args.project.resolve()
    lab_path = args.lab or project_path.with_name(
        project_path.name + "トレード手法検討バックテスト用"
    )
    print(json.dumps(inspect(project_path, lab_path), ensure_ascii=False, indent=2))
