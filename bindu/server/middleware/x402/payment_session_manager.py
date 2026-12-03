# |---------------------------------------------------------|
# |                                                         |
# |                 Give Feedback / Get Help                |
# | https://github.com/getbindu/Bindu/issues/new/choose    |
# |                                                         |
# |---------------------------------------------------------|
#
#  Thank you users! We ❤️ you! - 🌻

"""Payment Session Manager for x402 payment flow.

Manages payment sessions where users can:
1. Start a payment session
2. Complete payment in browser
3. Retrieve payment token without consuming it
"""

from __future__ import annotations

import asyncio
import math
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

from x402 import PaymentPayload

from bindu.utils.logging import get_logger

logger = get_logger("bindu.server.middleware.x402.payment_session")

# Session creation is unauthenticated, so every resource it can hold is
# bounded: sessions per client, sessions overall, and stored token bytes.

# Full lifetime of a session once its capture page has been opened.
SESSION_TTL = timedelta(minutes=15)
# Lifetime of a session whose capture page was never opened. Matches the
# longest status long-poll, so a creator waiting on it is not cut short.
UNOPENED_SESSION_TTL = timedelta(minutes=5)
# How long a session stays after its token was first returned by the status
# API, so a client that polls again still gets it.
TOKEN_RETRIEVAL_GRACE = timedelta(seconds=60)
# Live sessions one client address may hold.
MAX_SESSIONS_PER_CLIENT = 20
# Live sessions overall (backstop).
MAX_LIVE_SESSIONS = 10_000
# Total bytes of captured payment tokens held in memory.
MAX_STORED_TOKEN_BYTES = 16 * 1024 * 1024

_NON_TOKEN_CHARS = re.compile(r"[^A-Za-z0-9_-]")


class SessionLimitExceeded(Exception):
    """Raised when no new session may be created right now."""

    def __init__(self, retry_after_seconds: int):
        """Store how long the caller should wait before retrying."""
        super().__init__(f"retry after {retry_after_seconds}s")
        self.retry_after_seconds = retry_after_seconds


class ClientSessionLimitExceeded(SessionLimitExceeded):
    """Raised when one client already holds MAX_SESSIONS_PER_CLIENT sessions."""


class TokenStorageFull(Exception):
    """Raised when storing a token would exceed MAX_STORED_TOKEN_BYTES."""


def redact_session_id(session_id: str) -> str:
    """Short, log-safe form of a session id.

    A full session id is enough to read the captured payment token, so logs
    only carry its first characters, restricted to the token alphabet.
    """
    return _NON_TOKEN_CHARS.sub("?", session_id[:8]) + "..."


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class PaymentSession:
    """Represents a payment session."""

    session_id: str
    client_key: str = ""
    created_at: datetime = field(default_factory=_now)
    expires_at: datetime = field(default_factory=lambda: _now() + SESSION_TTL)
    # Captured payment as a JSON string; parsed again only when used.
    payment_token: Optional[str] = None
    status: str = "pending"  # pending, completed, expired, failed
    error: Optional[str] = None
    opened: bool = False
    token_retrieved_at: Optional[datetime] = None

    @property
    def payment_payload(self) -> Optional[PaymentPayload]:
        """Captured payment, parsed from the stored token."""
        if self.payment_token is None:
            return None
        return PaymentPayload.model_validate_json(self.payment_token)

    def is_expired(self) -> bool:
        """Check if session has expired."""
        return _now() > self.expires_at

    def is_completed(self) -> bool:
        """Check if payment is completed."""
        return self.status == "completed" and self.payment_token is not None


def _seconds_until(moment: datetime) -> int:
    return max(1, math.ceil((moment - _now()).total_seconds()))


class PaymentSessionManager:
    """Manages payment sessions for x402 payment flow."""

    def __init__(self, session_timeout_minutes: int = 15):
        """Initialize payment session manager.

        Args:
            session_timeout_minutes: Lifetime of an opened session (default: 15)
        """
        self._sessions: dict[str, PaymentSession] = {}
        self._by_client: dict[str, set[str]] = {}
        self._stored_bytes = 0
        self._session_timeout = timedelta(minutes=session_timeout_minutes)
        self._cleanup_task: Optional[asyncio.Task] = None

    async def start_cleanup_task(self) -> None:
        """Start background task to cleanup expired sessions."""
        if self._cleanup_task is None or self._cleanup_task.done():
            self._cleanup_task = asyncio.create_task(self._cleanup_expired_sessions())
            logger.info("Payment session cleanup task started")

    async def stop_cleanup_task(self) -> None:
        """Stop background cleanup task."""
        if self._cleanup_task and not self._cleanup_task.done():
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass
            logger.info("Payment session cleanup task stopped")

    async def _cleanup_expired_sessions(self) -> None:
        """Background task to cleanup expired sessions every minute."""
        while True:
            try:
                await asyncio.sleep(60)  # Run every minute
                removed = self._purge_expired(self._sessions)
                if removed:
                    logger.info("Cleaned up {} expired payment sessions", removed)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Error in cleanup task: {}: {}", type(e).__name__, e)

    def _remove(self, session_id: str) -> Optional[PaymentSession]:
        """Remove a session and release everything it holds."""
        session = self._sessions.pop(session_id, None)
        if session is None:
            return None
        ids = self._by_client.get(session.client_key)
        if ids is not None:
            ids.discard(session_id)
            if not ids:
                self._by_client.pop(session.client_key, None)
        if session.payment_token is not None:
            self._stored_bytes -= len(session.payment_token)
        return session

    def _purge_expired(self, session_ids) -> int:
        """Remove the expired sessions among ``session_ids``."""
        expired = [
            sid
            for sid in list(session_ids)
            if (s := self._sessions.get(sid)) is not None and s.is_expired()
        ]
        for sid in expired:
            removed = self._remove(sid)
            if removed is not None:
                removed.status = "expired"
        return len(expired)

    def create_session(self, client_key: str = "") -> PaymentSession:
        """Create a new payment session.

        Args:
            client_key: Identifies the requesting client (its address) for
                the per-client limit.

        Returns:
            PaymentSession: New payment session

        Raises:
            ClientSessionLimitExceeded: The client holds too many sessions.
            SessionLimitExceeded: MAX_LIVE_SESSIONS sessions are live.
        """
        client_ids = self._by_client.get(client_key, set())
        if len(client_ids) >= MAX_SESSIONS_PER_CLIENT:
            self._purge_expired(client_ids)
            client_ids = self._by_client.get(client_key, set())
            if len(client_ids) >= MAX_SESSIONS_PER_CLIENT:
                soonest = min(self._sessions[sid].expires_at for sid in client_ids)
                raise ClientSessionLimitExceeded(_seconds_until(soonest))

        if len(self._sessions) >= MAX_LIVE_SESSIONS:
            self._purge_expired(self._sessions)
            if len(self._sessions) >= MAX_LIVE_SESSIONS:
                soonest = min(s.expires_at for s in self._sessions.values())
                raise SessionLimitExceeded(_seconds_until(soonest))

        session_id = secrets.token_urlsafe(32)
        created = _now()
        session = PaymentSession(
            session_id=session_id,
            client_key=client_key,
            created_at=created,
            expires_at=created + min(UNOPENED_SESSION_TTL, self._session_timeout),
        )
        self._sessions[session_id] = session
        self._by_client.setdefault(client_key, set()).add(session_id)

        logger.info("Created payment session: {}", redact_session_id(session_id))
        return session

    def get_session(self, session_id: str) -> Optional[PaymentSession]:
        """Get payment session by ID.

        Args:
            session_id: Session ID

        Returns:
            PaymentSession if found and not expired, None otherwise
        """
        session = self._sessions.get(session_id)

        if session is None:
            return None

        if session.is_expired():
            # Mark as expired and remove
            session.status = "expired"
            self._remove(session_id)
            logger.info("Session expired: {}", redact_session_id(session_id))
            return None

        return session

    def mark_opened(self, session_id: str) -> None:
        """Give a session its full lifetime once its capture page is opened."""
        session = self.get_session(session_id)
        if session is None or session.opened or session.token_retrieved_at:
            return
        session.opened = True
        session.expires_at = max(
            session.expires_at, session.created_at + self._session_timeout
        )

    def mark_token_retrieved(self, session_id: str) -> None:
        """Shorten a session's life once its token has been handed out."""
        session = self.get_session(session_id)
        if session is None or session.token_retrieved_at is not None:
            return
        now = _now()
        session.token_retrieved_at = now
        session.expires_at = min(session.expires_at, now + TOKEN_RETRIEVAL_GRACE)

    def complete_session(self, session_id: str, payment_token: str) -> bool:
        """Mark session as completed with a captured payment.

        Args:
            session_id: Session ID
            payment_token: The captured payment payload as a JSON string

        Returns:
            True if session was completed successfully, False otherwise

        Raises:
            TokenStorageFull: Storing the token would exceed
                MAX_STORED_TOKEN_BYTES.
        """
        session = self.get_session(session_id)

        if session is None:
            logger.warning(
                "Cannot complete session: not found or expired: {}",
                redact_session_id(session_id),
            )
            return False

        previous = len(session.payment_token or "")
        if self._stored_bytes - previous + len(payment_token) > MAX_STORED_TOKEN_BYTES:
            raise TokenStorageFull()

        self._stored_bytes += len(payment_token) - previous
        session.payment_token = payment_token
        session.status = "completed"
        # A session that failed earlier and then succeeded is no longer in error.
        session.error = None

        logger.info("Payment session completed: {}", redact_session_id(session_id))
        return True

    def fail_session(self, session_id: str, error: str) -> bool:
        """Mark session as failed.

        The caller logs the reason; this records it on the session only.

        Args:
            session_id: Session ID
            error: Error message

        Returns:
            True if session was marked as failed, False if not found
        """
        session = self.get_session(session_id)

        if session is None:
            return False

        session.status = "failed"
        session.error = error
        return True

    async def wait_for_completion(
        self, session_id: str, timeout_seconds: int = 300
    ) -> Optional[PaymentSession]:
        """Wait for session to complete (polling).

        Args:
            session_id: Session ID
            timeout_seconds: Maximum time to wait in seconds (default: 300)

        Returns:
            PaymentSession if completed, None if timeout or error
        """
        start_time = datetime.now(timezone.utc)
        timeout = timedelta(seconds=timeout_seconds)

        while datetime.now(timezone.utc) - start_time < timeout:
            session = self.get_session(session_id)

            if session is None:
                logger.warning(
                    "Session not found or expired during wait: {}",
                    redact_session_id(session_id),
                )
                return None

            if session.is_completed():
                logger.info(
                    "Session completed during wait: {}", redact_session_id(session_id)
                )
                return session

            if session.status == "failed":
                logger.warning(
                    "Session failed during wait: {}", redact_session_id(session_id)
                )
                return session

            # Poll every second
            await asyncio.sleep(1)

        logger.warning("Timeout waiting for session: {}", redact_session_id(session_id))
        return None

    def delete_session(self, session_id: str) -> bool:
        """Delete a session.

        Args:
            session_id: Session ID

        Returns:
            True if session was deleted, False if not found
        """
        session = self._remove(session_id)
        if session:
            logger.info("Deleted payment session: {}", redact_session_id(session_id))
            return True
        return False
