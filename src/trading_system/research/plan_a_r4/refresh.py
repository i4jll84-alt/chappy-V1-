"""Bounded missing-file recovery using existing J-Quants access and JPX public data."""

import hashlib
from datetime import timedelta
from time import monotonic

import httpx

from trading_system.history_download import HistoryClient, validate_rows
from trading_system.settings import api_key
from trading_system.storage.store import atomic_write

from .. import plan_f_sources as files
from .. import shared_c_inputs as public
from ..plan_f_refresh import save_object
from . import sources
from .base import JST, root, save, stopped


class Client(HistoryClient):
    def __init__(self, project):
        secret = api_key()
        if not secret:
            raise ValueError("plan_a_jquants_unavailable")
        self.project = project
        self.deadline = monotonic() + 45
        super().__init__(secret.get_secret_value(), project / "data/jquants/history")
        self.api.timeout = self.files.timeout = 7

    def check_stop(self):
        super().check_stop()
        if monotonic() >= self.deadline or stopped(self.project):
            raise TimeoutError("plan_a_refresh_stopped")


def capture_delistings(project, clock):
    if stopped(project):
        raise ValueError("plan_a_refresh_stopped")
    reply = httpx.get(sources.DELISTING, timeout=10, follow_redirects=False, trust_env=False)
    reply.raise_for_status()
    if str(reply.url) != sources.DELISTING or len(reply.content) > 5_000_000:
        raise ValueError("plan_a_jpx_invalid")
    observed = clock().astimezone(JST)
    raw = reply.content
    sources.parse_delistings(raw)
    path = root(project) / "inputs/delistings" / observed.strftime("%Y%m%d-%H%M%S-%f.json")
    atomic_write(path.with_suffix(".html"), raw)
    save(
        path,
        dict(
            url=sources.DELISTING,
            observed_at=observed.isoformat(),
            available_at=(observed + timedelta(seconds=1)).isoformat(),
            sha256=hashlib.sha256(raw).hexdigest(),
        ),
    )


def collect(project, target, clock, *, factory=Client):
    if stopped(project):
        return dict(state="stopped")
    stamp = clock()
    _, days, _ = sources.sessions(project, target, stamp)
    folder = root(project) / "inputs"
    saved, failed = [], []
    try:
        capture_delistings(project, clock)
        saved.append("delistings")
    except Exception as exc:
        failed.append(["delistings", type(exc).__name__])
    try:
        public._public(project, days[-1], target, clock(), [], set(), [], {})
    except Exception:
        try:
            with httpx.Client(timeout=7, trust_env=False, follow_redirects=False) as client:
                public.capture_public(project, client=client)
            saved.append("jpx")
        except Exception as exc:
            failed.append(["jpx", type(exc).__name__])
    client = None
    try:
        for kind in ("summary", "earnings-date", "margin-alert"):
            pending = []
            for day in days[-5:][::-1]:
                try:
                    if sources.tail_day(project, kind, day, clock(), required=False) is None:
                        pending.append(day)
                except ValueError:
                    failed.append([kind, day, "invalid_receipt"])
            if not pending or stopped(project):
                continue
            try:
                client = client or factory(project)
                raw, _ = client.get("/bulk/list", {"endpoint": files.endpoint(kind)})
                entries, cursor = validate_rows(raw)
                if cursor:
                    raise ValueError("plan_a_bulk_pagination")
            except Exception as exc:
                failed.append([kind, "list", type(exc).__name__])
                continue
            for day in pending:
                try:
                    key = files.names(kind, day)[1]
                    (entry,) = [r for r in entries if r["Key"] == key]
                    save_object(folder, client, kind, day, entry, clock)
                    saved.append([kind, day])
                except Exception as exc:
                    failed.append([kind, day, type(exc).__name__])
    finally:
        if client is not None:
            client.close()
    report = dict(
        state="incomplete" if failed else "checked",
        target=target,
        saved=saved,
        failures=failed,
        started_at=stamp.isoformat(),
        finished_at=clock().isoformat(),
    )
    save(folder / "checks" / stamp.strftime("%Y%m%d-%H%M%S-%f.json"), report)
    save(folder / "last_check.json", report)
    return report
