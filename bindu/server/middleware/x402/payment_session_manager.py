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
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional
from dataclasses import dataclass, field

from x402 import PaymentPayload

from bindu.utils.logging import get_logger

logger = get_logger("bindu.server.middleware.x402.payment_session")

# Upper bound on live sessions held in memory. Session creation is
# unauthenticated, so this keeps memory bounded.
MAX_LIVE_SESSIONS = 10_000

_NON_TOKEN_CHARS = re.compile(r"[^A-Za-z0-9_-]")


class SessionLimitExceeded(Exception):
    """Raised when MAX_LIVE_SESSIONS sessions are already live."""


def redact_session_id(session_id: str) -> str:
    """Short, log-safe form of a session id.

    A full session id is enough to read the captured payment token, so logs
    only carry its first characters, restricted to the token alphabet.
    """
    return _NON_TOKEN_CHARS.sub("?", session_id[:8]) + "..."


@dataclass
class PaymentSession:
    """Represents a payment session."""

    session_id: str
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    expires_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc) + timedelta(minutes=15)
    )
    payment_payload: Optional[PaymentPayload] = None
    status: str = "pending"  # pending, completed, expired, failed
    error: Optional[str] = None

    def is_expired(self) -> bool:
        """Check if session has expired."""
        return datetime.now(timezone.utc) > self.expires_at

    def is_completed(self) -> bool:
        """Check if payment is completed."""
        return self.status == "completed" and self.payment_payload is not None


class PaymentSessionManager:
    """Manages payment sessions for x402 payment flow."""

    def __init__(self, session_timeout_minutes: int = 15):
        """Initialize payment session manager.

        Args:
            session_timeout_minutes: Session timeout in minutes (default: 15)
        """
        self._sessions: dict[str, PaymentSession] = {}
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
                expired_sessions = [
                    session_id
                    for session_id, session in self._sessions.items()
                    if session.is_expired()
                ]

                for session_id in expired_sessions:
                    session = self._sessions.pop(session_id, None)
                    if session:
                        logger.info(
                            "Cleaned up expired session: {}",
                            redact_session_id(session_id),
                        )

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Error in cleanup task: {}: {}", type(e).__name__, e)

    def _purge_expired(self) -> None:
        """Drop expired sessions immediately."""
        for session_id in [
            sid for sid, session in self._sessions.items() if session.is_expired()
        ]:
            self._sessions.pop(session_id, None)

    def create_session(self) -> PaymentSession:
        """Create a new payment session.

        Returns:
            PaymentSession: New payment session

        Raises:
            SessionLimitExceeded: If MAX_LIVE_SESSIONS sessions are live.
        """
        if len(self._sessions) >= MAX_LIVE_SESSIONS:
            self._purge_expired()
            if len(self._sessions) >= MAX_LIVE_SESSIONS:
                raise SessionLimitExceeded()

        session_id = secrets.token_urlsafe(32)
        session = PaymentSession(session_id=session_id)
        self._sessions[session_id] = session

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
            self._sessions.pop(session_id, None)
            logger.info("Session expired: {}", redact_session_id(session_id))
            return None

        return session

    def complete_session(
        self, session_id: str, payment_payload: PaymentPayload
    ) -> bool:
        """Mark session as completed with payment payload.

        Args:
            session_id: Session ID
            payment_payload: Payment payload from x402

        Returns:
            True if session was completed successfully, False otherwise
        """
        session = self.get_session(session_id)

        if session is None:
            logger.warning(
                "Cannot complete session: not found or expired: {}",
                redact_session_id(session_id),
            )
            return False

        session.payment_payload = payment_payload
        session.status = "completed"
        # A session that failed earlier and then succeeded is no longer in error.
        session.error = None

        logger.info("Payment session completed: {}", redact_session_id(session_id))
        return True

    def fail_session(self, session_id: str, error: str) -> bool:
        """Mark session as failed.

        Args:
            session_id: Session ID
            error: Error message

        Returns:
            True if session was marked as failed, False if not found
        """
        session = self.get_session(session_id)

        if session is None:
            logger.warning(
                "Cannot fail session: not found or expired: {}",
                redact_session_id(session_id),
            )
            return False

        session.status = "failed"
        session.error = error

        logger.warning(
            "Payment session failed: {} - {}", redact_session_id(session_id), error
        )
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
        session = self._sessions.pop(session_id, None)
        if session:
            logger.info("Deleted payment session: {}", redact_session_id(session_id))
            return True
        return False
