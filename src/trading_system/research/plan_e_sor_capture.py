"""Collect only market data for the three Plan E SOR paper accounts."""

import argparse
import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime, time, timedelta
from pathlib import Path
from time import sleep

import httpx

from trading_system.brokers.locking import single_writer
from trading_system.kabu_study import store_sample, tables
from trading_system.tk_startup import create_window

from . import plan_e_sor as sor
from .plan_e_v2 import forward
from .plan_e_v2 import store as cash
from .plan_e_v3 import store as credit
from .plan_e_v3_cap980 import store as capped

BASE = "http://127.0.0.1:18080/kabusapi"


def targets(project, day):
    symbols = set()
    ready = True
    journals = [cash, credit, capped]
    if (project / "config/plan-e-cash-first.json").is_file():
        from .plan_e_cash_first import store as cash_first

        journals.append(cash_first)
    for journal in journals:
        book, _ = journal.roots(project)
        if (book / "STOP").exists():
            continue
        symbols.update(forward.watch_codes(project, day, journal=journal))
        ready &= (book / "sessions" / day / "decision.json").is_file()
    if (project / "config/plan-a-r4.json").is_file():
        try:
            from .plan_a_r4.bridge import watch

            combined, _ = watch(project, day, symbols, limit=50)
            return combined, ready
        except Exception:
            pass  # A must not deprive an E position of the shared quote worker.
    return sorted(symbols), ready


def prompt(stop):
    import tkinter as tk
    from tkinter import ttk

    window = create_window(tk, stop)
    if window is None:
        return None
    value = None
    try:
        window.title("プランA・E　ペーパー口座用の板取得")
        ttk.Label(
            window,
            text="kabuステーションにログインし、板取得用に本番APIパスワードを入力してください。",
        ).pack(padx=16, pady=12)
        entry = ttk.Entry(window, show="*")
        entry.pack(fill="x", padx=16)
        entry.focus_force()

        def submit(*_):
            nonlocal value
            value = entry.get()
            window.quit()

        def poll():
            if stop():
                window.quit()
            else:
                window.after(300, poll)

        ttk.Button(window, text="読取専用で接続", command=submit).pack(pady=12)
        window.bind("<Return>", submit)
        window.protocol("WM_DELETE_WINDOW", window.quit)
        window.after(300, poll)
        window.mainloop()
        return value
    finally:
        window.destroy()


def collect(project, day, db, password, *, client, clock, stop, pause=sleep):
    tables(db)
    sor.schema(db)
    count = 0
    token = None
    refresh = {}
    while not stop():
        now = clock()
        symbols, ready = targets(project, day)
        if not symbols and ready:
            return "no_paper_orders_or_holdings", count
        if not symbols or time(11, 30, 1) <= now.time() < time(12, 20):
            pause(3)
            continue
        if len(symbols) > 50:
            return "registration_capacity_exceeded", count
        if token is None:
            reply = client.post(BASE + "/token", json={"APIPassword": password})
            if reply.status_code != 200:
                return f"token_http_{reply.status_code}", count
            result = reply.json()
            token = result.get("Token") if result.get("ResultCode") == 0 else None
            if (
                not isinstance(token, str)
                or not token
                or not token.isascii()
                or not token.isprintable()
            ):
                return "invalid_token", count
        for code in symbols:
            now = clock()
            if stop():
                return "capture_ended", count
            headers = {"X-API-KEY": token}
            if code not in refresh or now >= refresh[code]:
                meta = {}
                raw_refs = {}
                for name, arg in (
                    ("primaryexchange", code),
                    ("symbol", code + "@1"),
                    ("regulations", code + "@1"),
                ):
                    if stop():
                        return "capture_ended", count
                    try:
                        reply = client.get(f"{BASE}/{name}/{arg}", headers=headers)
                    except httpx.TransportError:
                        meta[name] = {"read_failed": True}
                        pause(1)
                        continue
                    if reply.status_code in (401, 403):
                        return f"read_http_{reply.status_code}", count
                    if password.encode() in reply.content or token.encode() in reply.content:
                        return "sensitive_response_rejected", count
                    received = clock().isoformat()
                    digest = hashlib.sha256(reply.content).hexdigest()
                    with db:
                        db.execute(
                            "INSERT INTO sor_responses VALUES(?,?,?,?,?,?)",
                            (code, name, received, reply.status_code, digest, reply.content),
                        )
                    raw_refs[name] = dict(received_at=received, sha256=digest)
                    try:
                        meta[name] = (
                            reply.json()
                            if reply.status_code == 200
                            else {"http_status": reply.status_code}
                        )
                    except ValueError:
                        meta[name] = {"invalid_json": True}
                    pause(0.2 if reply.status_code != 429 else 2)
                known = clock()
                with db:
                    db.execute(
                        "INSERT INTO sor_checks VALUES(?,?,?)",
                        (
                            code,
                            known.isoformat(),
                            json.dumps(dict(meta, raw_refs=raw_refs), ensure_ascii=False),
                        ),
                    )
                valid = all(
                    isinstance(result, dict) and result.get("Symbol") == code
                    for result in meta.values()
                )
                refresh[code] = known + timedelta(minutes=10 if valid else 1)
            started = clock()
            if stop():
                return "capture_ended", count
            try:
                reply = client.get(f"{BASE}/board/{code}@1", headers=headers)
            except httpx.TransportError:
                pause(1)
                continue
            known = clock()
            if reply.status_code in (401, 403):
                return f"read_http_{reply.status_code}", count
            raw = reply.content if reply.status_code == 200 else None
            if raw and (password.encode() in raw or token.encode() in raw):
                return "sensitive_response_rejected", count
            store_sample(
                db,
                dict(
                    code=code,
                    operation="board",
                    http_status=reply.status_code,
                    read_started_at=started.isoformat(),
                    read_completed_at=known.isoformat(),
                    outcome="ok" if raw else "error",
                    reason=None,
                ),
                raw,
            )
            count += int(raw is not None)
            pause(2 if reply.status_code == 429 else 0.25)
    return "capture_ended", count


def run(project):
    def clock():
        return datetime.now(forward.JST)

    now = clock()
    day = now.date().isoformat()
    if not sor.active(day) or not time(8, 30) <= now.time() < time(15, 32):
        return
    root = project / sor.FOLDER
    # This is the lock also held by the legacy E kabuStation collector.
    with single_writer(project / "data/plan-forward/accounts/E/mufg"):
        stops = [
            root / "STOP",
            project / "data/plan-forward/STOP",
            project / "data/swing-forward/STOP",
            project / "data/plan-forward/accounts/E/mufg/STOP",
        ]

        def stop():
            observed = clock()
            if (
                time(8, 15) <= observed.time() < time(9)
                and (project / "config/plan-a-r4.json").is_file()
            ):
                try:
                    from .plan_a_r4.base import remember_stop

                    remember_stop(project, day, observed)
                except (OSError, ValueError):
                    pass
            return any(p.exists() for p in stops) or observed >= forward.stamp(day, 15, 32)

        root.mkdir(parents=True, exist_ok=True)
        count = 0
        try:
            if stop() or day not in forward.calendar(project, day, now):
                return
            symbols, ready = targets(project, day)
            if not symbols and ready:
                status = "no_paper_orders_or_holdings"
            else:
                password = prompt(stop)
                if not password:
                    status = "credential_not_entered"
                elif (
                    not password.isascii() or not password.isalnum() or not 6 <= len(password) <= 16
                ):
                    status = "invalid_password_format"
                else:
                    with (
                        httpx.Client(timeout=3, trust_env=False, follow_redirects=False) as client,
                        closing(sqlite3.connect(root / "research.sqlite")) as db,
                    ):
                        status, count = collect(
                            project, day, db, password, client=client, clock=clock, stop=stop
                        )
        except (httpx.HTTPError, ValueError, TypeError, OSError, sqlite3.Error) as exc:
            status, count = "capture_failed_" + type(exc).__name__, None
        forward.dump(
            root / "status.json",
            dict(
                status=status,
                samples=count,
                date=day,
                checked_at=clock().isoformat(),
                paper_only=True,
            ),
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=Path(__file__).resolve().parents[3])
    args = parser.parse_args()
    run(args.project.resolve())


if __name__ == "__main__":
    main()
