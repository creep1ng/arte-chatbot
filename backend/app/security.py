"""Endpoint security helpers for authenticated chat sessions."""

import re
from typing import Optional

from fastapi import HTTPException

from backend.app.config import settings
from backend.app.rate_limit import rate_limiter
from backend.app.session import SessionSnapshot, session_manager
from backend.app.state_repository import OwnershipConflictError

SESSION_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]+$")


def check_rate_limit(principal: str) -> None:
    """Apply API rate limiting for a hashed principal."""
    decision = rate_limiter.check(
        principal,
        limit=settings.rate_limit_requests,
        window_seconds=settings.rate_limit_window_seconds,
    )
    if not decision.allowed:
        raise HTTPException(
            status_code=429,
            detail="Rate limit exceeded",
            headers={"Retry-After": str(decision.retry_after_seconds)},
        )


def bind_or_validate_session(session_id: str, principal: str, *, is_new: bool) -> None:
    """Bind new sessions and reject client-provided sessions not issued here."""
    if is_new:
        try:
            session_manager.bind_session(session_id, principal)
        except OwnershipConflictError:
            raise HTTPException(
                status_code=403, detail="Forbidden session_id"
            ) from None
        return

    _require_owner(session_manager.get_session_owner(session_id), principal)


async def open_session(
    session_id: str, principal: str, *, is_new: bool
) -> SessionSnapshot:
    """Authorize a session and return its state from the same reads.

    Args:
        session_id: Session identifier.
        principal: Authenticated principal making the request.
        is_new: Whether the backend has just generated ``session_id``.

    Returns:
        The state stored before the current turn.

    Raises:
        HTTPException: 403 when the session is unknown or belongs to another
            principal.
    """
    if is_new:
        bind_or_validate_session(session_id, principal, is_new=True)
        return SessionSnapshot(owner=principal)

    snapshot = await session_manager.load_snapshot(session_id)
    _require_owner(snapshot.owner, principal)
    return snapshot


def _require_owner(owner: Optional[str], principal: str) -> None:
    """Reject sessions that are unknown or owned by another principal."""
    if owner is None:
        raise HTTPException(status_code=403, detail="Unknown session_id")
    if owner != principal:
        raise HTTPException(status_code=403, detail="Forbidden session_id")


def validate_session_id(session_id: str) -> None:
    """Validate externally supplied session identifiers."""
    if len(
        session_id
    ) > settings.max_session_id_chars or not SESSION_ID_PATTERN.fullmatch(session_id):
        raise HTTPException(status_code=422, detail="Invalid session_id")
