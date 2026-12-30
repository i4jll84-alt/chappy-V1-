"""A Start can acknowledge only the RSS stop marker seen by that operator action."""

import os
from hashlib import file_digest
from time import sleep
from uuid import uuid4


def publish_stop(root, *, through=None):
    """Retry brief Windows sharing conflicts; report a persistent failure to the caller."""
    root.mkdir(parents=True, exist_ok=True)
    stop = root / "STOP"
    token = uuid4().hex
    if through is not None:
        token = f"day:{through.isoformat()}:{token}"
    for attempt in range(51):
        try:
            stop.write_text(token, encoding="ascii")
            return
        except PermissionError:
            if attempt == 50:
                raise
            sleep(0.02)


def stop_ticket(path, before_ns=None):
    try:
        with path.open("rb") as stream:
            stamp = os.fstat(stream.fileno()).st_mtime_ns
            if before_ns is not None and stamp >= before_ns:
                return "none"
            digest = file_digest(stream, "sha256").hexdigest()
            if os.fstat(stream.fileno()).st_mtime_ns != stamp:
                return "none"
    except FileNotFoundError:
        return "none"
    # Windows file timestamps have 100 ns resolution, also used by PowerShell.
    return f"{stamp // 100}:{digest}"


def _restore_stop(claim, stop):
    # Publish without replacing a newer STOP. On failure retain the durable claim.
    try:
        if os.name == "nt":
            os.rename(claim, stop)  # Windows refuses to replace an existing destination.
            return
        os.link(claim, stop)
    except FileExistsError:
        pass
    claim.unlink()


def can_start(root, ticket):
    """Called with the collector lock held, before the first daytime read."""
    stop = root / "STOP"
    claim = root / "STOP.resuming"
    if claim.exists():
        _restore_stop(claim, stop)
    if not stop.exists():
        return True
    if not ticket or ticket == "none" or stop_ticket(stop) != ticket:
        return False

    # After the rename all subsequent writers target STOP, never this claim.
    stop.rename(claim)
    if stop_ticket(claim) != ticket:
        _restore_stop(claim, stop)
        return False
    claim.unlink()
    return not stop.exists()


def stop_day(root):
    """Only our strict dated format can expire. Legacy and unreadable stops persist."""
    import re
    from datetime import date

    try:
        marker = root / "STOP"
        if marker.stat().st_size != 47 or (root / "STOP.resuming").exists():
            return None
        match = re.fullmatch(rb"day:(\d{4}-\d{2}-\d{2}):[0-9a-f]{32}", marker.read_bytes())
        return date.fromisoformat(match[1].decode("ascii")) if match else None
    except (OSError, ValueError):
        return None


def expire_session_stops(project, session):
    """Call only after a positive exchange calendar check. Never acknowledge a new stop."""
    from trading_system.brokers.locking import single_writer

    for folder in ("rss-panel", "rss-continuous", "mufg-panel"):
        root = project / "data" / folder
        if not (root / "STOP").is_file():
            continue
        try:
            with single_writer(root):
                ticket = stop_ticket(root / "STOP")
                day = stop_day(root)
                if day and day < session and not (root / "STOP.resuming").exists():
                    can_start(root, ticket)
        except (OSError, ValueError):
            continue
