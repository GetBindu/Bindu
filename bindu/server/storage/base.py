"""Base storage interface for task and context management."""

from __future__ import annotations as _annotations

from abc import ABC, abstractmethod
from collections.abc import Collection
from typing import Any, Generic
from uuid import UUID

from typing_extensions import TypeVar

from bindu.common.protocol.types import (
    Artifact,
    Message,
    PushNotificationConfig,
    Task,
    TaskState,
)

ContextT = TypeVar("ContextT", default=dict[str, Any])


class OwnershipError(Exception):
    """Raised when a caller attempts to use a resource owned by someone else.

    Storage raises this to refuse a write (``submit_task`` against an existing
    context with a different owner). Handlers catch it and convert to a
    ``ContextNotFoundError`` / ``TaskNotFoundError`` JSON-RPC response so the
    error does not leak the existence of the resource to the caller.
    """


# Upper bound on ``reference_task_ids`` per message. Clients reference the
# task they are following up on (the gateway sends one id), so 64 leaves
# ample headroom while bounding the history the worker assembles and the
# size of the ownership lookup.
MAX_REFERENCE_TASK_IDS = 64


class ReferenceLimitError(ValueError):
    """Raised when a message lists more ``reference_task_ids`` than allowed.

    The message is safe to return to clients: it states the limit and
    nothing else. Handlers should map it to an invalid-params error.
    """


class Storage(ABC, Generic[ContextT]):
    """Abstract storage interface for A2A protocol task and context management.

    Responsibilities:
    - Task Lifecycle: Store, retrieve, and update tasks following A2A protocol
    - Context Management: Maintain conversation context across multiple tasks
    - History Tracking: Preserve message history and task artifacts

    Hybrid Agent Pattern Support:
    - Messages during execution: update_task(state="input-required", new_messages=[...])
    - Artifacts at completion: update_task(state="completed", new_artifacts=[...], new_messages=[...])
    - Context continuity: append_to_contexts() for incremental message history
    - Task refinements: list_tasks_by_context() to build conversation from related tasks

    Type Parameters:
        ContextT: Custom context type for agent-specific implementations
    """

    # -------------------------------------------------------------------------
    # Task Operations
    # -------------------------------------------------------------------------

    @abstractmethod
    async def load_task(
        self, task_id: UUID, history_length: int | None = None
    ) -> Task | None:
        """Load a task from storage.

        Args:
            task_id: Unique identifier of the task
            history_length: Optional limit on message history length

        Returns:
            Task object if found, None otherwise
        """

    @abstractmethod
    async def submit_task(
        self,
        context_id: UUID,
        message: Message,
        caller_did: str | None = None,
    ) -> Task:
        """Create a new task, or continue an existing non-terminal one.

        When ``message["task_id"]`` names an existing task, the message is
        appended to its history and the task is reset to 'submitted'. That
        continuation requires the caller to own the task (stored
        ``owner_did == caller_did``) and ``context_id`` to equal the task's
        stored context; otherwise ``OwnershipError`` is raised before any
        write and before the terminal-state check. With auth disabled every
        owner is ``None``, so ``None == None`` and dev-mode continuation is
        allowed; a ``None``-owned task continued by an authenticated caller
        is refused, consistent with ``get_task``.

        ``message["reference_task_ids"]`` may list at most
        ``MAX_REFERENCE_TASK_IDS`` ids (``ReferenceLimitError`` otherwise) and
        is de-duplicated in order. Every id that names an existing task must
        also be owned by ``caller_did`` (same ``None == None`` rule), or
        ``OwnershipError`` is raised before any write. An id that names no
        task is accepted, as before: there is nothing to read, and the worker
        re-checks ownership when it loads referenced history.

        Args:
            context_id: Context to associate the task with
            message: Initial message containing task request
            caller_did: Identity of the authenticated caller, recorded as the
                task's owner (and, if this call also creates the context, the
                context's owner). ``None`` is allowed for deployments with auth
                disabled.

        Returns:
            The new or continued task in 'submitted' state

        Raises:
            OwnershipError: If ``context_id`` refers to an existing context
                whose ``owner_did`` does not match ``caller_did``; if the task
                exists and its ``owner_did`` or ``context_id`` does not match;
                or if a referenced task exists with a different owner.
                Callers translate this to a not-found JSON-RPC response, so
                the refusal carries none of the resource's data or state. It
                does not hide existence: an id that is already taken is
                refused, while an unused id creates a new task. The "before
                any write" guarantee covers storage only; work a caller does
                before calling ``submit_task`` (for example validating a push
                config, which may resolve the webhook host) still happens.
            ReferenceLimitError: If ``reference_task_ids`` is over the limit
                (raised before any storage access).
            ValueError: If the existing task is in a terminal state (immutable).
        """

    @abstractmethod
    async def update_task(
        self,
        task_id: UUID,
        state: TaskState | None = None,
        new_artifacts: list[Artifact] | None = None,
        new_messages: list[Message] | None = None,
        metadata: dict[str, Any] | None = None,
        expected_states: Collection[str] | None = None,
    ) -> Task | None:
        """Update task state and append new content.

        Args:
            task_id: Task to update
            state: New task state (working, completed, failed, etc.), or
                ``None`` to leave the current state untouched — used for
                metadata-only writes such as persisting a payment receipt.
            new_artifacts: Optional artifacts to append
            new_messages: Optional messages to append to history
            metadata: Optional metadata to update/merge with task metadata
            expected_states: Optional precondition. When given, the update
                applies only while the task's current state is one of these.
                Implementations MUST evaluate the precondition and the write
                atomically with respect to other writers — a single
                conditional ``UPDATE`` for SQL backends, no ``await`` between
                check and mutation in-memory — so a worker finishing a run
                can never overwrite a concurrent terminal transition such as
                an API cancel (same contract as ``update_task_state_if``).

        Returns:
            Updated task object, or ``None`` when ``expected_states`` was
            given and the task's current state was not among them (nothing
            was changed).

        Raises:
            KeyError: If task not found.
        """

    @abstractmethod
    async def update_task_state_if(
        self,
        task_id: UUID,
        from_state: TaskState,
        to_state: TaskState,
    ) -> bool:
        """Atomically transition a task from ``from_state`` to ``to_state``.

        Compare-and-swap primitive used by handlers that must avoid TOCTOU
        races between reading task state and acting on it (e.g. cancel).

        Implementations MUST guarantee that the read of the current state
        and the write of the new state happen indivisibly with respect to
        any other writer — for SQL backends, this means a single
        ``UPDATE ... WHERE state = :from`` statement; for in-memory, it
        means no ``await`` between the comparison and the assignment.

        Args:
            task_id: Task to transition.
            from_state: State the task must currently be in for the swap
                to land.
            to_state: State to write if the precondition holds.

        Returns:
            ``True`` iff *this* call performed the transition. ``False``
            when the task does not exist or its current state is not
            ``from_state`` (someone else got there first). The caller is
            expected to re-load the task to inspect the actual state.
        """

    @abstractmethod
    async def list_tasks(
        self,
        length: int | None = None,
        offset: int = 0,
        owner_did: str | None = None,
    ) -> list[Task]:
        """List tasks in storage, optionally filtered by owner.

        Args:
            length: Optional limit on number of tasks to return (most recent)
            offset: Optional offset for pagination
            owner_did: When provided, only tasks with exactly this ``owner_did``
                are returned (WHERE owner_did = :owner_did). When ``None`` (the
                default), no owner filter is applied — rows are returned
                regardless of ownership. Public handlers must pass the
                authenticated caller's DID; internal callers (workers, metrics)
                leave this unset to retain today's unfiltered behavior. Note
                that ``owner_did=None`` does NOT mean "filter to NULL-owner
                rows"; it means "no filter at all," matching the convention
                used by :meth:`count_tasks`.

        Returns:
            List of tasks
        """

    @abstractmethod
    async def count_tasks(self, status: TaskState | None = None) -> int:
        """Count number of tasks, optionally filtered by status.

        Args:
            status: Optional strict TaskState to filter by (e.g. 'submitted', 'working')

        Returns:
            Count of matching tasks

        Note:
            Must be implemented by subclasses to ensure efficient DB-level counting
            (e.g., SELECT COUNT(*)) rather than loading all records into Python memory.
        """

    @abstractmethod
    async def list_tasks_by_context(
        self,
        context_id: UUID,
        length: int | None = None,
        offset: int = 0,
        owner_did: str | None = None,
    ) -> list[Task]:
        """List tasks belonging to a specific context.

        Args:
            context_id: Context to filter tasks by
            length: Optional limit on number of tasks to return (most recent)
            offset: Optional offset for pagination
            owner_did: When provided, additionally filter to tasks owned by
                this DID. ``None`` means no owner filter. See
                :meth:`list_tasks` for the full semantics.

        Returns:
            List of tasks in the context
        """

    # -------------------------------------------------------------------------
    # Context Operations
    # -------------------------------------------------------------------------

    @abstractmethod
    async def load_context(self, context_id: UUID) -> ContextT | None:
        """Load context from storage.

        Args:
            context_id: Unique identifier of the context

        Returns:
            Context object if found, None otherwise
        """

    @abstractmethod
    async def append_to_contexts(
        self, context_id: UUID, messages: list[Message]
    ) -> None:
        """Append messages to context history.

        Efficient operation that updates context without full rebuild.

        Args:
            context_id: Context to update
            messages: Messages to append to history
        """

    @abstractmethod
    async def update_context(self, context_id: UUID, context: ContextT) -> None:
        """Store or update context.

        Args:
            context_id: Context identifier
            context: Context data (format determined by agent implementation)
        """

    @abstractmethod
    async def list_contexts(
        self,
        length: int | None = None,
        offset: int = 0,
        owner_did: str | None = None,
    ) -> list[ContextT]:
        """List contexts in storage, optionally filtered by owner.

        Args:
            length: Optional limit on number of contexts to return (most recent)
            offset: Optional offset for pagination
            owner_did: When provided, only contexts with exactly this
                ``owner_did`` are returned. ``None`` means no owner filter.
                See :meth:`list_tasks` for the full semantics.

        Returns:
            List of strictly typed ContextT objects
        """

    # -------------------------------------------------------------------------
    # Utility & Lifecycle Operations
    # -------------------------------------------------------------------------

    @abstractmethod
    async def clear_context(self, context_id: UUID) -> list[UUID]:
        """Clear all tasks associated with a specific context.

        Args:
            context_id: The context ID to clear

        Returns:
            The IDs of the tasks this call deleted. Callers clean up per-task
            state (such as webhooks) from this list, not from a listing taken
            earlier, so a task submitted in between isn't missed.

        Warning: This is a destructive operation.
        """

    @abstractmethod
    async def clear_all(self) -> None:
        """Clear all tasks and contexts from storage.

        Warning: This is a destructive operation.
        """

    @abstractmethod
    async def close(self) -> None:
        """Safely close database connection pools and cleanup resources.

        Ensures graceful shutdown for persistent storage engines.
        """

    # -------------------------------------------------------------------------
    # Feedback Operations (Optional)
    # -------------------------------------------------------------------------

    async def store_task_feedback(
        self, task_id: UUID, feedback_data: dict[str, Any]
    ) -> None:
        """Store user feedback for a task.

        Optional operation - implementations may choose to store feedback
        as task metadata or in dedicated storage.

        Args:
            task_id: Task to associate feedback with
            feedback_data: Feedback content (rating, comments, etc.)
        """
        pass

    async def get_task_feedback(self, task_id: UUID) -> list[dict[str, Any]] | None:
        """Retrieve feedback for a task.

        Args:
            task_id: Task to get feedback for

        Returns:
            List of feedback entries or None if no feedback exists
        """
        return None

    # -------------------------------------------------------------------------
    # Webhook Persistence Operations (for long-running tasks)
    # -------------------------------------------------------------------------

    @abstractmethod
    async def save_webhook_config(
        self, task_id: UUID, config: PushNotificationConfig
    ) -> None:
        """Save a webhook configuration for a task.

        Used to persist webhook configurations for long-running tasks
        that may outlive server restarts.

        Args:
            task_id: Task to associate the webhook config with
            config: Push notification configuration to persist
        """

    @abstractmethod
    async def load_webhook_config(self, task_id: UUID) -> PushNotificationConfig | None:
        """Load a webhook configuration for a task.

        Args:
            task_id: Task to load the webhook config for

        Returns:
            The webhook configuration if found, None otherwise
        """

    @abstractmethod
    async def delete_webhook_config(self, task_id: UUID) -> None:
        """Delete a webhook configuration for a task.

        Args:
            task_id: Task to delete the webhook config for

        Note: Should not raise if the config doesn't exist.
        """

    @abstractmethod
    async def load_all_webhook_configs(self) -> dict[UUID, PushNotificationConfig]:
        """Load all stored webhook configurations.

        Used during initialization to restore webhook state after restart.

        Returns:
            Dictionary mapping task IDs to their webhook configurations
        """

    # -------------------------------------------------------------------------
    # Ownership Lookup (for access-control enforcement)
    # -------------------------------------------------------------------------

    @abstractmethod
    async def get_task_owner(self, task_id: UUID) -> str | None:
        """Return the ``owner_did`` for a task.

        Phase 2 handlers call this to compare the caller's identity against the
        task owner before returning or mutating the row. Returns ``None`` when
        the task does not exist OR when the task pre-dates ownership tracking
        (rows written before the ``owner_did`` column existed). Callers MUST
        treat "task exists but owner is None" as equivalent to "unowned" and
        decide policy at the handler layer — do not infer existence from this
        call.

        Args:
            task_id: Unique identifier of the task

        Returns:
            Owner DID string if recorded, None otherwise
        """

    @abstractmethod
    async def load_task_with_owner(
        self, task_id: UUID
    ) -> tuple[Task, str | None] | None:
        """Load a task and its ``owner_did`` in one read.

        Use this when the owner decides whether the task's content may be
        used: separate ``load_task`` and ``get_task_owner`` calls can see
        different rows if the task is deleted and its id reused in between.

        Args:
            task_id: Unique identifier of the task

        Returns:
            ``(task, owner_did)`` if the task exists, None otherwise
        """

    @abstractmethod
    async def get_context_owner(self, context_id: UUID) -> str | None:
        """Return the ``owner_did`` for a context.

        Semantics mirror :meth:`get_task_owner`. A context's owner is fixed on
        first write (``submit_task`` that creates the context) and never
        changes.

        Args:
            context_id: Unique identifier of the context

        Returns:
            Owner DID string if recorded, None otherwise
        """
