"""Thread-safe agent registry for gRPC-registered remote agents.

Tracks agents that have registered via the BinduService.RegisterAgent RPC.
Each entry maps an agent_id to its gRPC callback address, manifest, and
lifecycle timestamps.

Thread safety is required because the gRPC server uses a ThreadPoolExecutor
for handling concurrent RegisterAgent/Heartbeat/UnregisterAgent calls.
"""

from __future__ import annotations

import threading
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, NoReturn

from bindu.utils.logging import get_logger

if TYPE_CHECKING:
    from bindu.common.models import AgentManifest

logger = get_logger("bindu.grpc.registry")

#: An entry counts as live while its last heartbeat is younger than this.
#: SDKs heartbeat every 30s, so 90s tolerates two missed beats. A stale entry
#: (SDK stopped without unregistering) no longer blocks its name or id.
LIVE_HEARTBEAT_WINDOW = timedelta(seconds=90)


#: Longest repr of a caller-supplied value written to a log line.
MAX_LOGGED_VALUE_LENGTH = 120


def safe_repr(value: object, limit: int = MAX_LOGGED_VALUE_LENGTH) -> str:
    """Render a caller-supplied value for a log line.

    ``repr`` escapes line breaks and control characters, so a value cannot
    start a fake log line; long values are cut to ``limit`` characters.
    """
    text = repr(value)
    return text if len(text) <= limit else text[:limit] + "..."


class LogThrottle:
    """Write at most one warning per key per interval; count the rest.

    A caller can trigger refusals in a loop; without this, every refused
    call writes its own log line. Keys are coarse (a status code, an RPC
    method), so the table stays small.
    """

    def __init__(self, log: Any, interval: float = 10.0) -> None:
        """Throttle warnings written to ``log``, one per key per ``interval``."""
        self._log = log
        self._interval = interval
        self._lock = threading.Lock()
        self._windows: dict[str, list[float]] = {}

    def warning(self, key: str, message: str) -> None:
        """Log ``message`` unless ``key`` was logged within the interval."""
        now = time.monotonic()
        with self._lock:
            window = self._windows.get(key)
            if window is not None and now - window[0] < self._interval:
                window[1] += 1
                return
            suppressed = int(window[1]) if window is not None else 0
            self._windows[key] = [now, 0]
        if suppressed:
            message += (
                f" (+{suppressed} more like this in the last {self._interval:g}s)"
            )
        self._log.warning(message)

    def reset(self) -> None:
        """Forget all windows (for tests)."""
        with self._lock:
            self._windows.clear()


#: Collision refusals can be triggered in a loop: one line per 10 s.
_THROTTLED = LogThrottle(logger)


#: How long the core remembers that a callback was replaced, so a replaced
#: process gets "replaced" (and stops) instead of "unknown agent" (and
#: registers again) even after its replacement has unregistered.
REPLACED_MEMORY = timedelta(minutes=10)
MAX_REPLACED_ENTRIES = 1024


class RegistrationConflictError(Exception):
    """A live agent with a different author already holds this name or id."""


def name_key(name: str) -> str:
    """Normalise an agent name the way a case-insensitive filesystem would.

    macOS (APFS) and Windows treat ``Agent`` and ``agent`` (and NFC vs NFD
    forms) as the same directory, so two names that differ only that way
    share one key folder. Comparing on this key catches that.
    """
    return unicodedata.normalize("NFC", name).casefold()


@dataclass
class RegisteredAgent:
    """A remote agent registered via gRPC.

    Attributes:
        agent_id: UUID string of the registered agent.
        grpc_callback_address: The SDK's AgentHandler gRPC address
            (e.g., "localhost:50052"). Core calls HandleMessages here.
        manifest: The AgentManifest created during registration.
        name: Agent name (also its key folder under ``.bindu/agents``).
        author: Agent author from the registration config.
        server: Handle of the agent's HTTP server (BackgroundServer), when
            the core started one; stopped on unregister or replacement.
        registered_at: UTC timestamp when the agent was registered.
        last_heartbeat: UTC timestamp of the last heartbeat received.
    """

    agent_id: str
    grpc_callback_address: str
    manifest: AgentManifest
    name: str | None = None
    author: str | None = None
    server: Any = None
    registered_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    last_heartbeat: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class AgentRegistry:
    """Thread-safe in-memory registry for gRPC-registered agents.

    Provides register/unregister/lookup operations protected by a
    threading.Lock, since the gRPC server's ThreadPoolExecutor may
    call these concurrently.
    """

    def __init__(self) -> None:  # noqa: D107
        self._agents: dict[str, RegisteredAgent] = {}
        self._lock = threading.Lock()
        # (agent_id, callback) -> when a newer registration replaced it.
        self._replaced: dict[tuple[str, str], datetime] = {}

    def _is_live(self, entry: RegisteredAgent, now: datetime) -> bool:
        return now - entry.last_heartbeat < LIVE_HEARTBEAT_WINDOW

    def _find_conflict_locked(
        self,
        agent_id: str,
        name: str | None,
        author: str | None,
    ) -> RegisteredAgent | None:
        """Return a live entry with another author that shares the id or name.

        This is a collision guard, not an ownership check. Author, name and
        agent_id are all chosen by the caller, so anyone who can call the
        port can copy them; whoever can call the port administers this core.
        What the guard prevents is two different agents that happen to pick
        the same name (and so the same DID key folder) running at once.

        The same author may re-register a live name or id, from the same or
        a new callback address (for example, after a restart). Caller must
        hold the lock.
        """
        now = datetime.now(timezone.utc)
        wanted_name = name_key(name) if name is not None else None
        for entry in self._agents.values():
            if not self._is_live(entry, now):
                continue
            same_id = entry.agent_id == agent_id
            same_name = (
                wanted_name is not None
                and entry.name is not None
                and name_key(entry.name) == wanted_name
            )
            if (same_id or same_name) and entry.author != author:
                return entry
        return None

    def check_available(
        self,
        agent_id: str,
        grpc_callback_address: str,
        name: str | None = None,
        author: str | None = None,
    ) -> None:
        """Raise if a live agent with a different author holds this id or name.

        Raises:
            RegistrationConflictError: The id or name is taken.
        """
        with self._lock:
            conflict = self._find_conflict_locked(agent_id, name, author)
        if conflict is not None:
            self._refuse(agent_id, grpc_callback_address, name, conflict)

    def was_replaced(self, agent_id: str, grpc_callback_address: str) -> bool:
        """Return True if a newer registration replaced this callback recently.

        "Recently" means within REPLACED_MEMORY.
        """
        now = datetime.now(timezone.utc)
        with self._lock:
            when = self._replaced.get((agent_id, grpc_callback_address))
            if when is None:
                return False
            if now - when > REPLACED_MEMORY:
                self._replaced.pop((agent_id, grpc_callback_address), None)
                return False
            return True

    def _remember_replaced_locked(self, agent_id: str, callback: str) -> None:
        now = datetime.now(timezone.utc)
        for key, when in list(self._replaced.items()):
            if now - when > REPLACED_MEMORY:
                self._replaced.pop(key, None)
        while len(self._replaced) >= MAX_REPLACED_ENTRIES:
            oldest = min(self._replaced, key=self._replaced.__getitem__)
            self._replaced.pop(oldest, None)
        self._replaced[(agent_id, callback)] = now

    @staticmethod
    def _refuse(
        agent_id: str,
        grpc_callback_address: str,
        name: str | None,
        conflict: RegisteredAgent,
    ) -> NoReturn:
        _THROTTLED.warning(
            "conflict",
            f"Refused registration of agent {safe_repr(name)} (id={safe_repr(agent_id)}, "
            f"callback={safe_repr(grpc_callback_address)}): agent "
            f"{safe_repr(conflict.name)} (id={safe_repr(conflict.agent_id)}, "
            f"callback={safe_repr(conflict.grpc_callback_address)}) "
            "is live with a different author",
        )
        raise RegistrationConflictError(
            f"Agent name or id is already registered by a live agent "
            f"(id={conflict.agent_id})"
        )

    def register(
        self,
        agent_id: str,
        grpc_callback_address: str,
        manifest: AgentManifest,
        name: str | None = None,
        author: str | None = None,
        server: Any = None,
    ) -> RegisteredAgent:
        """Register a remote agent, replacing earlier entries for it.

        Re-registering with the same author replaces the old entry, even from
        a new callback address (a restarted SDK). Entries that share the name
        or id are dropped, so only one entry per key folder remains.

        Args:
            agent_id: UUID string of the agent.
            grpc_callback_address: SDK's AgentHandler gRPC address.
            manifest: AgentManifest created during registration.
            name: Agent name; checked for collisions with live agents.
            author: Agent author; must match a live entry it replaces.
            server: Handle of the agent's HTTP server, if any.

        Returns:
            The RegisteredAgent entry.

        Raises:
            RegistrationConflictError: A live agent with a different author
                already holds this agent_id or name.
        """
        entry = RegisteredAgent(
            agent_id=agent_id,
            grpc_callback_address=grpc_callback_address,
            manifest=manifest,
            name=name,
            author=author,
            server=server,
        )
        replaced: list[RegisteredAgent] = []
        with self._lock:
            conflict = self._find_conflict_locked(agent_id, name, author)
            if conflict is None:
                wanted = name_key(name) if name is not None else None
                for old in list(self._agents.values()):
                    same_name = (
                        wanted is not None
                        and old.name is not None
                        and name_key(old.name) == wanted
                    )
                    if old.agent_id == agent_id or same_name:
                        replaced.append(self._agents.pop(old.agent_id))
                        if old.grpc_callback_address != grpc_callback_address:
                            self._remember_replaced_locked(
                                old.agent_id, old.grpc_callback_address
                            )
                # Registering from a callback clears an old "replaced" mark.
                self._replaced.pop((agent_id, grpc_callback_address), None)
                self._agents[agent_id] = entry
        if conflict is not None:
            self._refuse(agent_id, grpc_callback_address, name, conflict)
        for old in replaced:
            if old.author != author:
                logger.info(
                    f"Agent {safe_repr(agent_id)} replaced stale entry "
                    f"{safe_repr(old.agent_id)} "
                    f"(no heartbeat within {LIVE_HEARTBEAT_WINDOW.seconds}s)"
                )
            elif old.grpc_callback_address != grpc_callback_address:
                logger.info(
                    f"Agent {safe_repr(agent_id)} re-registered: callback moved from "
                    f"{safe_repr(old.grpc_callback_address)} to "
                    f"{safe_repr(grpc_callback_address)}"
                )
        logger.info(
            f"Registered agent {safe_repr(agent_id)} with callback at "
            f"{safe_repr(grpc_callback_address)}"
        )
        return entry

    def matching(self, agent_id: str, name: str | None) -> list[RegisteredAgent]:
        """Return entries that share this agent_id or (case-folded) name."""
        wanted = name_key(name) if name is not None else None
        with self._lock:
            return [
                e
                for e in self._agents.values()
                if e.agent_id == agent_id
                or (
                    wanted is not None
                    and e.name is not None
                    and name_key(e.name) == wanted
                )
            ]

    def get(self, agent_id: str) -> RegisteredAgent | None:
        """Look up a registered agent by ID.

        Args:
            agent_id: UUID string of the agent.

        Returns:
            RegisteredAgent if found, None otherwise.
        """
        with self._lock:
            return self._agents.get(agent_id)

    def unregister(self, agent_id: str) -> bool:
        """Remove an agent from the registry.

        Args:
            agent_id: UUID string of the agent to remove.

        Returns:
            True if the agent was found and removed, False otherwise.
        """
        with self._lock:
            removed = self._agents.pop(agent_id, None)
        if removed:
            logger.info(f"Unregistered agent {safe_repr(agent_id)}")
            return True
        logger.warning(f"Attempted to unregister unknown agent {safe_repr(agent_id)}")
        return False

    def update_heartbeat(self, agent_id: str) -> bool:
        """Update the last heartbeat timestamp for an agent.

        Args:
            agent_id: UUID string of the agent.

        Returns:
            True if the agent was found and updated, False otherwise.
        """
        with self._lock:
            entry = self._agents.get(agent_id)
            if entry:
                entry.last_heartbeat = datetime.now(timezone.utc)
                return True
        return False

    def list_agents(self) -> list[RegisteredAgent]:
        """Return a snapshot of all registered agents.

        Returns:
            List of RegisteredAgent entries (copy, safe to iterate).
        """
        with self._lock:
            return list(self._agents.values())

    def __len__(self) -> int:  # noqa: D105
        with self._lock:
            return len(self._agents)
