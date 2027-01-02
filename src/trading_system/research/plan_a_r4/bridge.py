"""Small read-only projections for the V1 desktop and the shared quote collector."""

from datetime import datetime
from functools import lru_cache

from .base import KEY, START, VERSION, present, read, root, seal, stamp, stopped


@lru_cache(maxsize=8)
def _read(path, modified, size):
    return read(path)


def cached(path):
    stat = path.stat()
    return _read(path, stat.st_mtime_ns, stat.st_size)


def watch(project, day, existing, *, used=(), limit=50):
    """Preserve every E reservation. Extra A holdings precede A buy candidates."""
    if day < START or not present(project) or not (root(project) / "journal.sqlite").is_file():
        return sorted(existing), True
    book = root(project)
    path = book / "sessions" / day / "decision.json"
    signed = path.is_file()
    names = []
    if signed:
        doc = cached(path)
        if doc["target"] != day or doc["version"] != VERSION or doc["paper_only"] is not True:
            raise ValueError("plan_a_watch_identity")
        names = [r["code"] for r in doc["exits"]]
        if not stopped(project) and not (book / "HALT.json").exists():
            names.extend(r["code"] for r in doc["orders"])
    elif (book / "state.json").is_file():
        state = cached(book / "state.json")
        if state["version"] != VERSION:
            raise ValueError("plan_a_state_identity")
        names = list(state["positions"])
    result = sorted(existing)
    reserved = set(existing) | set(used)
    for code in names:
        if len(code) != 5 or not code.endswith("0") or not code.isalnum():
            raise ValueError("plan_a_watch_code")
        ticker = code[:4]
        if ticker not in result and (ticker in reserved or len(reserved) < limit):
            reserved.add(ticker)
            result.append(ticker)
    # An unfinished A selection must never keep the E collector waiting.
    return result, True


def rows(doc):
    return [
        dict(
            kind="増配品質",
            code=r["code"],
            price=r["close"],
            qty=r["order_qty"],
            note="前営業日終値・寄付前の予定上限",
        )
        for r in doc.get("orders", [])
    ]


def preview(project, stage, signal, target, at):
    path = root(project) / "previews" / target / (stage + ".json")
    if not path.is_file():
        return {}
    doc = cached(path)
    if (
        doc["target"] != target
        or doc["version"] != VERSION
        or doc.get("signal", signal) != signal
        or datetime.fromisoformat(doc["checked_at"]) > at
        or doc["prospective"] is not False
    ):
        return {}
    return dict(
        complete=doc["complete"],
        rows=rows(doc),
        checked_at=doc["checked_at"],
        notes=[
            "暫定開示・朝に再計算"
            if doc.get("early_summary")
            else "終値参考・朝に再計算"
            if doc["complete"]
            else "原本確認待ち"
        ],
    )


def match(project, signal, target, at):
    if stopped(project):
        return "停止中", [], {}
    if at.date().isoformat() < target:
        return "翌朝待ち", [], {}
    path = root(project) / "sessions" / target / "decision.json"
    if not path.is_file():
        return ("判定待ち" if at < stamp(target, 8, 45) else "寄付前記録なし"), [], {}
    doc = cached(path)
    if (
        doc["target"] != target
        or doc["version"] != VERSION
        or doc["signal"] != signal
        or not doc["prospective"]
        or not stamp(target, 8, 15) <= datetime.fromisoformat(doc["recorded_at"]) < stamp(target, 9)
        or datetime.fromisoformat(doc["recorded_at"]) > at
    ):
        return "寄付前記録を確認", [], {}
    if doc["status"] != "ready":
        return "新規見送り", [], {}
    return "判定済", rows(doc), {("増配品質", r["code"]): r["reason"] for r in doc["rejected"]}


def morning(project, day, at, signal, board_count):
    path = root(project) / "sessions" / day
    if stopped(project) or (root(project) / "HALT.json").exists():
        return False, "新規停止中"
    if not (path / "decision.json").is_file():
        return False, "判定待ち"
    doc = cached(path / "decision.json")
    recorded = datetime.fromisoformat(doc["recorded_at"])
    if (
        doc["version"] != VERSION
        or doc["target"] != day
        or doc["signal"] != signal
        or not stamp(day, 8, 15) <= recorded < stamp(day, 9)
        or recorded > at
        or not doc["prospective"]
        or doc["status"] != "ready"
    ):
        return False, "新規見送り・入力を確認"
    count = len(doc["orders"])
    codes = {x[:4] for x in doc["watch_codes"]}
    if codes and at >= stamp(day, 8, 45):
        got = board_count(project / "data/plan-forward/mufg-sor/research.sqlite", codes, at)
        if got != len(codes):
            return False, f"板確認 {got}/{len(codes)}"
    if count and at >= stamp(day, 8, 55):
        if not (path / "gate.json").is_file():
            return False, "寄付前の板確認待ち"
        permit = cached(path / "gate.json")
        if permit["decision"] != seal(doc) or permit["denied"]:
            return False, "寄付前に除外あり"
    return True, f"判定済・買い候補 {count}件"


def summary(project, signal, target, at, names, compare, count):
    if not present(project) or target < START:
        return None
    first = preview(project, "early", signal, target, at)
    night = preview(project, "night", signal, target, at)
    decision = match(project, signal, target, at)
    status, orders, _ = decision
    notes = list((night or first).get("notes", []))
    if (night or first).get("checked_at"):
        observed = datetime.fromisoformat((night or first)["checked_at"])
        notes.insert(0, observed.strftime("%m/%d %H:%M") + " 試算")
    if status == "判定済":
        status = f"判定済 {len(orders)}件"
        notes = ["銘柄選定済み・約定は別途照合"]
    return (
        dict(early=count(first), night=count(night), formal=status, notes=" ／ ".join(notes)),
        compare(KEY, first, night, decision, names),
    )
