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
1. Start a payment session (the creator receives a session id and a poll token)
2. Complete payment in browser (the payer needs only the session id)
3. Retrieve payment token without consuming it (requires the poll token)
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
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

# Lifetime of a session from its creation. Matches the longest status
# long-poll. Opening the capture page does not extend it: that request
# carries only the session id, so anyone holding the link could do it.
SESSION_TTL_MINUTES = 5
# How long a session stays after its token was first returned to a poller
# holding the poll token, so a client that polls again still gets it.
TOKEN_RETRIEVAL_GRACE = timedelta(seconds=60)
# Live sessions one client key may hold. At the limit, the client's oldest
# session whose capture page was never opened is evicted to make room.
MAX_SESSIONS_PER_CLIENT = 20
# A session younger than this is never evicted, so a link is not dead
# before its payer has had a chance to open it.
EVICTION_GRACE = timedelta(seconds=60)
# Live sessions overall (backstop).
MAX_LIVE_SESSIONS = 10_000
# Total bytes of captured payment tokens held in memory.
MAX_STORED_TOKEN_BYTES = 16 * 1024 * 1024
# Bytes of captured payment tokens one client key's sessions may hold. The
# capture endpoint stores at most 4 KiB per token (MAX_PAYMENT_PAYLOAD_BYTES,
# checked after re-serialisation), so this covers MAX_SESSIONS_PER_CLIENT
# (20 x 4 KiB = 80 KiB) with room to spare.
MAX_STORED_TOKEN_BYTES_PER_CLIENT = 128 * 1024

_NON_TOKEN_CHARS = re.compile(r"[^A-Za-z0-9_-]")

# Compared against when the session does not exist, so a lookup costs the
# same whether or not the session id is known.
_NO_SESSION_HASH = secrets.token_bytes(32)


class SessionLimitExceeded(Exception):
    """Raised when no new session may be created right now."""

    def __init__(self, retry_after_seconds: int):
        """Store how long the caller should wait before retrying."""
        super().__init__(f"retry after {retry_after_seconds}s")
        self.retry_after_seconds = retry_after_seconds


class ClientSessionLimitExceeded(SessionLimitExceeded):
    """Raised when a client holds MAX_SESSIONS_PER_CLIENT sessions, none evictable."""


class TokenStorageFull(Exception):
    """Raised when storing a token would exceed a token-store byte budget."""


def redact_session_id(session_id: str) -> str:
    """Short, log-safe form of a session id.

    A full session id is enough to read the captured payment token, so logs
    only carry its first characters, restricted to the token alphabet.
    """
    return _NON_TOKEN_CHARS.sub("?", session_id[:8]) + "..."


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _hash_poll_token(poll_token: str) -> bytes:
    return hashlib.sha256(poll_token.encode("utf-8")).digest()


@dataclass
class PaymentSession:
    """Represents a payment session."""

    session_id: str
    client_key: str = ""
    created_at: datetime = field(default_factory=_now)
    expires_at: datetime = field(
        default_factory=lambda: _now() + timedelta(minutes=SESSION_TTL_MINUTES)
    )
    # SHA-256 of the poll token issued with the session; the token itself is
    # never stored. Empty means no poll token matches.
    poll_token_hash: bytes = b""
    # Captured payment as UTF-8 JSON; parsed again only when used.
    payment_token: Optional[bytes] = None
    # Unix second from which the captured payment's signed authorization can
    # no longer be settled (its validBefore, less a safety margin). From then
    # on the session is pending again so the payer can submit a fresh
    # payment. An int: a signed uint256 may be beyond what datetime holds.
    authorization_expires_at: Optional[int] = None
    status: str = "pending"  # pending, completed, expired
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

    def __init__(self, session_timeout_minutes: int = SESSION_TTL_MINUTES):
        """Initialize payment session manager.

        Args:
            session_timeout_minutes: Lifetime of a session from its creation
                (default: SESSION_TTL_MINUTES)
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
        """Remove the expired sessions among ``session_ids``.

        Also releases captured payments whose authorization has lapsed, so
        their bytes do not count against the token budgets.
        """
        expired = []
        for sid in list(session_ids):
            session = self._sessions.get(sid)
            if session is None:
                continue
            # Same order as get_session: a lapse that came first reopens.
            self._reopen_if_authorization_expired(session)
            if session.is_expired():
                expired.append(sid)
        for sid in expired:
            removed = self._remove(sid)
            if removed is not None:
                removed.status = "expired"
        return len(expired)

    def _make_room_for_client(self, client_key: str) -> None:
        """Keep a client below MAX_SESSIONS_PER_CLIENT before it adds one.

        Expired sessions go first, then the client's oldest session whose
        capture page was never opened and that is older than
        EVICTION_GRACE. Opened or completed sessions are never evicted this
        way.

        Raises:
            ClientSessionLimitExceeded: Every session of the client is opened,
                completed or inside its grace period.
        """
        client_ids = self._by_client.get(client_key, set())
        if len(client_ids) < MAX_SESSIONS_PER_CLIENT:
            return
        self._purge_expired(client_ids)
        client_ids = self._by_client.get(client_key, set())
        if len(client_ids) < MAX_SESSIONS_PER_CLIENT:
            return
        sessions = [self._sessions[sid] for sid in client_ids]
        unopened = [s for s in sessions if not s.opened and s.payment_token is None]
        grace_ends = _now() - EVICTION_GRACE
        evictable = [s for s in unopened if s.created_at <= grace_ends]
        if not evictable:
            # A slot frees when a session expires or, if still unopened,
            # leaves its grace period.
            soonest = min(
                [s.expires_at for s in sessions]
                + [s.created_at + EVICTION_GRACE for s in unopened]
            )
            raise ClientSessionLimitExceeded(_seconds_until(soonest))
        oldest = min(evictable, key=lambda s: s.created_at)
        self._remove(oldest.session_id)
        oldest.status = "expired"
        logger.info(
            "Evicted unopened payment session at per-client limit: {}",
            redact_session_id(oldest.session_id),
        )

    def create_session(self, client_key: str = "") -> tuple[PaymentSession, str]:
        """Create a new payment session.

        Args:
            client_key: Identifies the requesting client (its address, or
                its /64 for IPv6) for the per-client limit.

        Returns:
            The new session and its poll token. Only a hash of the poll token
            is kept, so this is the only time it is available.

        Raises:
            ClientSessionLimitExceeded: The client holds too many sessions
                and none of them can be evicted.
            SessionLimitExceeded: MAX_LIVE_SESSIONS sessions are live.
        """
        self._make_room_for_client(client_key)

        if len(self._sessions) >= MAX_LIVE_SESSIONS:
            self._purge_expired(self._sessions)
            if len(self._sessions) >= MAX_LIVE_SESSIONS:
                soonest = min(s.expires_at for s in self._sessions.values())
                raise SessionLimitExceeded(_seconds_until(soonest))

        session_id = secrets.token_urlsafe(32)
        poll_token = secrets.token_urlsafe(32)
        created = _now()
        session = PaymentSession(
            session_id=session_id,
            client_key=client_key,
            created_at=created,
            expires_at=created + self._session_timeout,
            poll_token_hash=_hash_poll_token(poll_token),
        )
        self._sessions[session_id] = session
        self._by_client.setdefault(client_key, set()).add(session_id)

        logger.info("Created payment session: {}", redact_session_id(session_id))
        return session, poll_token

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

        # Before the expiry check: if the authorization lapsed before the
        # session's (retrieval-shortened) deadline, the session reopened at
        # that moment, whenever a lookup notices it.
        self._reopen_if_authorization_expired(session)

        if session.is_expired():
            # Mark as expired and remove
            session.status = "expired"
            self._remove(session_id)
            logger.info("Session expired: {}", redact_session_id(session_id))
            return None

        return session

    def _reopen_if_authorization_expired(self, session: PaymentSession) -> None:
        """Drop a captured payment whose authorization can no longer settle.

        The payer signs an authorization valid for the requirement's
        max_timeout_seconds, which can be shorter than the session. Once it
        lapses the stored token is useless, so the session goes back to
        pending: pollers stop receiving it and the payer can pay again on
        the same link.
        """
        lapses_at = session.authorization_expires_at
        if session.payment_token is None or lapses_at is None:
            return
        if _now().timestamp() < lapses_at:
            return
        if lapses_at > session.expires_at.timestamp():
            # The session's own deadline came first: it ends, not reopens.
            return
        self._stored_bytes -= len(session.payment_token)
        session.payment_token = None
        session.authorization_expires_at = None
        session.status = "pending"
        if session.token_retrieved_at is not None:
            # Retrieval shortened the session to a short grace period; give
            # the fresh payment the session's original lifetime back.
            session.token_retrieved_at = None
            session.expires_at = max(
                session.expires_at, session.created_at + self._session_timeout
            )
        logger.info(
            "Captured payment authorization expired; session reopened: {}",
            redact_session_id(session.session_id),
        )

    def get_session_for_poller(
        self, session_id: str, poll_token: str
    ) -> Optional[PaymentSession]:
        """Get a session only if ``poll_token`` is the one issued with it.

        Returns None both for an unknown session and for a missing or wrong
        poll token, after the same work, so callers cannot tell them apart.
        """
        session = self.get_session(session_id)
        expected = session.poll_token_hash if session else _NO_SESSION_HASH
        matches = hmac.compare_digest(_hash_poll_token(poll_token), expected)
        return session if matches else None

    def mark_opened(self, session_id: str) -> None:
        """Record that the capture page was opened.

        An opened session is no longer evicted to make room for the same
        client's new sessions. Its lifetime is unchanged.
        """
        session = self.get_session(session_id)
        if session is not None:
            session.opened = True

    def mark_token_retrieved(self, session_id: str) -> None:
        """Release a session shortly after its token was first handed out.

        Only call this after authenticating the poller with the poll token.
        """
        session = self.get_session(session_id)
        if session is None or session.token_retrieved_at is not None:
            return
        if session.payment_token is None:
            # The lookup just reopened it (authorization lapsed): nothing
            # usable was handed out, so keep the original deadline.
            return
        now = _now()
        session.token_retrieved_at = now
        session.expires_at = now + TOKEN_RETRIEVAL_GRACE

    def _token_fits(self, session: PaymentSession, payment_token: bytes) -> bool:
        """Return whether storing ``payment_token`` on ``session`` fits the budgets."""
        previous = len(session.payment_token or b"")
        if self._stored_bytes - previous + len(payment_token) > MAX_STORED_TOKEN_BYTES:
            return False
        client_bytes = sum(
            len(self._sessions[sid].payment_token or b"")
            for sid in self._by_client.get(session.client_key, ())
        )
        return (
            client_bytes - previous + len(payment_token)
            <= MAX_STORED_TOKEN_BYTES_PER_CLIENT
        )

    def complete_session(
        self,
        session_id: str,
        payment_token: bytes,
        authorization_expires_at: Optional[int] = None,
    ) -> bool:
        """Mark session as completed with a captured payment.

        Args:
            session_id: Session ID
            payment_token: The captured payment payload as UTF-8 JSON
            authorization_expires_at: Unix second from which the payment's
                authorization can no longer settle; the session reopens
                then. None keeps the payment for the session's whole
                lifetime.

        Returns:
            True if session was completed successfully, False otherwise

        Raises:
            TokenStorageFull: Storing the token would exceed
                MAX_STORED_TOKEN_BYTES or MAX_STORED_TOKEN_BYTES_PER_CLIENT,
                even after expired sessions are released.
        """
        session = self.get_session(session_id)

        if session is None:
            logger.warning(
                "Cannot complete session: not found or expired: {}",
                redact_session_id(session_id),
            )
            return False

        if not self._token_fits(session, payment_token):
            # Expired sessions keep their bytes until the cleanup task runs;
            # release them before refusing.
            self._purge_expired(self._sessions)
            if session_id not in self._sessions:
                return False
            if not self._token_fits(session, payment_token):
                raise TokenStorageFull()

        previous = len(session.payment_token or b"")
        self._stored_bytes += len(payment_token) - previous
        session.payment_token = payment_token
        session.authorization_expires_at = authorization_expires_at
        session.status = "completed"

        logger.info("Payment session completed: {}", redact_session_id(session_id))
        return True

    async def wait_for_completion(
        self, session_id: str, timeout_seconds: int = 300
    ) -> Optional[PaymentSession]:
        """Wait for session to complete (polling).

        Args:
            session_id: Session ID
            timeout_seconds: Maximum time to wait in seconds (default: 300)

        Returns:
            PaymentSession once completed, None on timeout or if it is gone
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
