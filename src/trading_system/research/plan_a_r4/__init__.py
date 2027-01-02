"""Isolated cash-only R4_M2 prospective paper account. No broker order interface."""

from .base import KEY, NAME, SPEC, START, now, present, root


def trigger(project, *, clock=now, collect=False):
    """Never let Plan A change the return value of an existing scheduled job."""
    try:
        if (
            not present(project)
            or clock().date().isoformat() < START
            or not (root(project) / "journal.sqlite").is_file()
        ):
            return None
        from .forward import scheduled

        return scheduled(project, clock=clock, collect=collect)
    except Exception as exc:
        return dict(status="error", issue=type(exc).__name__, paper_only=True)


def status(project):
    try:
        from .forward import snapshot

        return snapshot(project)
    except Exception as exc:
        return dict(SPEC, status="needs_review", issue=type(exc).__name__, allow_entries=False)


__all__ = ["KEY", "NAME", "SPEC", "START", "present", "status", "trigger"]
