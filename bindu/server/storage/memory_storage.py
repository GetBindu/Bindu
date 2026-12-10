"""In-memory storage implementation for A2A protocol task and context management.

This implementation provides a simple, non-persistent storage backend suitable for:
- Development and testing
- Prototyping agents
- Single-session applications

Hybrid Agent Pattern Support:
- Stores tasks with flexible state transitions (working → input-required → completed)
- Maintains conversation context across multiple tasks
- Supports incremental message history updates
- Enables task refinements through context-based task lookup

Note: All data is lost when the application stops. Use persistent storage for production.
"""

from __future__ import annotations as _annotations

import copy
from datetime import datetime, timezone
from collections.abc import Collection
from typing import Any
from uuid import UUID

from bindu.common.protocol.types import (
    Artifact,
    Message,
    PushNotificationConfig,
    Task,
    TaskState,
    TaskStatus,
)
from bindu.settings import app_settings
from bindu.utils.logging import get_logger
from bindu.utils.retry import retry_storage_operation

from .base import OwnershipError, Storage
from .helpers.normalization import check_reference_count, limit_reference_task_ids
from .helpers.validation import validate_uuid_type

logger = get_logger("bindu.server.storage.memory_storage")

# Constants
DEFAULT_STORAGE_RETRY_ATTEMPTS = 3
DEFAULT_STORAGE_MIN_WAIT = 0.1
DEFAULT_STORAGE_MAX_WAIT = 1.0

# Leaf types that are immutable and can be shared across copies without risk.
_IMMUTABLE_LEAF_TYPES = frozenset({str, int, float, bool, type(None), UUID, datetime})


def _fast_deepcopy(value: Any) -> Any:
    """Deep-copy JSON-shaped task data faster than ``copy.deepcopy``.

    Task/Message/Artifact payloads are dicts, lists, and immutable scalars
    (str/int/float/bool/None) plus UUID/datetime. Immutable leaves are returned
    as-is; only containers are recursed. Any unexpected type falls back to
    ``copy.deepcopy`` so the isolation guarantee is never weakened — this is
    purely a faster path for the common shape, not a behavioral change.
    """
    t = type(value)
    if t is dict:
        return {k: _fast_deepcopy(v) for k, v in value.items()}
    if t is list:
        return [_fast_deepcopy(v) for v in value]
    if t in _IMMUTABLE_LEAF_TYPES:
        return value
    return copy.deepcopy(value)


class InMemoryStorage(Storage[dict[str, Any]]):
    """In-memory storage implementation for tasks and contexts.

    Storage Structure:
    - tasks: Dict[UUID, Task] - All tasks indexed by task_id
    - contexts: Dict[UUID, list[UUID]] - Task IDs grouped by context_id
    - task_feedback: Dict[UUID, List[dict]] - Optional feedback storage
    """

    def __init__(self):
        """Initialize in-memory storage.

        Note: This is an __init__ method.
        """
        self.tasks: dict[UUID, Task] = {}
        self.contexts: dict[UUID, list[UUID]] = {}
        self.task_feedback: dict[UUID, list[dict[str, Any]]] = {}
        self._webhook_configs: dict[UUID, PushNotificationConfig] = {}
        # Owner tracking kept out of the Task/Context TypedDicts so the A2A
        # protocol shape on the wire stays unchanged. Phase 2 enforcement
        # reads these via get_task_owner / get_context_owner.
        self._task_owners: dict[UUID, str | None] = {}
        self._context_owners: dict[UUID, str | None] = {}

    @retry_storage_operation(
        max_attempts=DEFAULT_STORAGE_RETRY_ATTEMPTS,
        min_wait=DEFAULT_STORAGE_MIN_WAIT,
        max_wait=DEFAULT_STORAGE_MAX_WAIT,
    )
    async def load_task(
        self, task_id: UUID, history_length: int | None = None
    ) -> Task | None:
        """Load a task from memory.

        Args:
            task_id: Unique identifier of the task
            history_length: Optional limit on message history length

        Returns:
            Task object if found, None otherwise
        """
        task_id = validate_uuid_type(task_id, "task_id")

        task = self.tasks.get(task_id)
        if task is None:
            return None

        # Truncate history BEFORE copying so we only copy what we return.
        # Slicing after the copy (the previous behavior) both wasted work
        # copying the full history and silently leaked shared message
        # references — the returned slice pointed at the stored dicts.
        if history_length is not None and history_length > 0 and "history" in task:
            return _fast_deepcopy(
                {**task, "history": task["history"][-history_length:]}
            )

        # Return a deep copy to prevent mutations affecting the stored task.
        return _fast_deepcopy(task)

    @retry_storage_operation(
        max_attempts=DEFAULT_STORAGE_RETRY_ATTEMPTS,
        min_wait=DEFAULT_STORAGE_MIN_WAIT,
        max_wait=DEFAULT_STORAGE_MAX_WAIT,
    )
    async def submit_task(
        self,
        context_id: UUID,
        message: Message,
        caller_did: str | None = None,
    ) -> Task:
        """Create a new task or continue an existing non-terminal task.

        Task-First Pattern (Bindu):
        - If task exists and is in non-terminal state: Append message and reset to 'submitted'
        - If task exists and is in terminal state: Raise error (immutable)
        - If task doesn't exist: Create new task

        Args:
            context_id: Context to associate the task with
            message: Initial message containing task request
            caller_did: Authenticated caller identity. Recorded as the task
                owner on creation. If this call also creates the context, the
                context's owner is recorded as well (write-once semantics —
                subsequent tasks on the same context do not overwrite it).

        Returns:
            Task in 'submitted' state (new or continued)

        Raises:
            TypeError: If IDs are invalid types
            ValueError: If attempting to continue a terminal task
            OwnershipError: If the context belongs to another caller, or the
                task exists and belongs to another caller or another context
        """
        context_id = validate_uuid_type(context_id, "context_id")

        # Parse task ID from message (handle both snake_case and camelCase)
        task_id_raw = message.get("task_id")
        task_id: UUID

        if isinstance(task_id_raw, str):
            task_id = UUID(task_id_raw)
        elif isinstance(task_id_raw, UUID):
            task_id = task_id_raw
        else:
            raise TypeError(
                f"task_id must be UUID or str, got {type(task_id_raw).__name__}"
            )

        # Ensure all UUID fields are proper UUID objects (normalize to snake_case)
        message["task_id"] = task_id
        message["context_id"] = context_id

        message_id_raw = message.get("message_id")
        if isinstance(message_id_raw, str):
            message["message_id"] = UUID(message_id_raw)
        elif message_id_raw is not None and not isinstance(message_id_raw, UUID):
            raise TypeError(
                f"message_id must be UUID or str, got {type(message_id_raw).__name__}"
            )

        # Validate and normalize reference_task_ids if present (handle both formats)
        ref_ids_key = "reference_task_ids"
        if ref_ids_key in message:
            ref_ids = message[ref_ids_key]
            # Refuse before parsing an arbitrarily long list.
            check_reference_count(message)
            if ref_ids is not None:
                normalized_refs = []
                for ref_id in ref_ids:
                    if isinstance(ref_id, str):
                        normalized_refs.append(UUID(ref_id))
                    elif isinstance(ref_id, UUID):
                        normalized_refs.append(ref_id)
                    else:
                        raise TypeError(
                            f"reference_task_id must be UUID or str, got {type(ref_id).__name__}"
                        )
                message["reference_task_ids"] = normalized_refs
                limit_reference_task_ids(message)

        # Refuse if the context already exists and is owned by someone else.
        # Checked before the task existence branch because a reused task_id on
        # an existing context must still respect that context's owner.
        if context_id in self._context_owners:
            existing_owner = self._context_owners[context_id]
            if existing_owner != caller_did:
                raise OwnershipError(
                    f"Context {context_id} is owned by a different caller."
                )

        # Referenced tasks feed their history to the agent, so each one that
        # exists must belong to the caller (None == None in dev mode). An id
        # that names no task is accepted; the worker re-checks on load.
        for ref_id in message.get("reference_task_ids") or []:
            if ref_id in self.tasks and self._task_owners.get(ref_id) != caller_did:
                raise OwnershipError("Referenced task is not available to this caller.")

        # Check if task already exists
        existing_task = self.tasks.get(task_id)

        if existing_task:
            # Continuing a task requires owning it, and the supplied context
            # must be the task's own. Checked before the terminal-state check
            # so a foreign task_id gets the same OwnershipError whatever its
            # state, and nothing about it (history, state) reaches the caller.
            # Dev mode (auth off) stores and passes owner None everywhere, so
            # None == None and continuation stays allowed there; a None-owned
            # task continued by an authenticated caller is refused, matching
            # get_task.
            if (
                self._task_owners.get(task_id) != caller_did
                or existing_task["context_id"] != context_id
            ):
                raise OwnershipError("Task is not available to this caller.")

            # Task exists - check if it's mutable
            current_state = existing_task["status"]["state"]

            # Check if task is in terminal state (immutable)
            if current_state in app_settings.agent.terminal_states:
                raise ValueError(
                    f"Cannot continue task {task_id}: Task is in terminal state '{current_state}' and is immutable. "
                    f"Create a new task with referenceTaskIds to continue the conversation."
                )

            # Non-terminal states (mutable) - append message and continue
            logger.info(
                f"Continuing existing task {task_id} from state '{current_state}'"
            )

            if "history" not in existing_task:
                existing_task["history"] = []
            existing_task["history"].append(message)

            # Reset to submitted state for re-execution
            existing_task["status"] = TaskStatus(
                state="submitted", timestamp=datetime.now(timezone.utc).isoformat()
            )

            # Hand back a copy, as load_task does, so the caller cannot
            # mutate stored state through the returned object.
            return _fast_deepcopy(existing_task)

        # Task doesn't exist - create new task
        task_status = TaskStatus(
            state="submitted", timestamp=datetime.now(timezone.utc).isoformat()
        )
        task = Task(
            id=task_id,
            context_id=context_id,
            kind="task",
            status=task_status,
            history=[message],
        )
        self.tasks[task_id] = task
        self._task_owners[task_id] = caller_did

        # Add task to context; record owner on first context creation only.
        if context_id not in self.contexts:
            self.contexts[context_id] = []
            self._context_owners[context_id] = caller_did
        self.contexts[context_id].append(task_id)

        return task

    @retry_storage_operation(
        max_attempts=DEFAULT_STORAGE_RETRY_ATTEMPTS,
        min_wait=DEFAULT_STORAGE_MIN_WAIT,
        max_wait=DEFAULT_STORAGE_MAX_WAIT,
    )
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

        Hybrid Pattern Support:
        - Message only: update_task(task_id, "input-required", new_messages=[...], metadata={...})
        - Completion: update_task(task_id, "completed", new_artifacts=[...], new_messages=[...])

        Args:
            task_id: Task to update
            state: New task state, or None to leave the state untouched
                (metadata-only write)
            new_artifacts: Optional artifacts to append (for completion)
            new_messages: Optional messages to append to history
            metadata: Optional metadata to update/merge with task metadata
            expected_states: Optional precondition — apply the update only
                while the current state is one of these

        Returns:
            Updated task object, or None when expected_states was given and
            the current state was not among them (nothing changed)

        Raises:
            TypeError: If task_id is not UUID
            KeyError: If task not found
        """
        task_id = validate_uuid_type(task_id, "task_id")

        if task_id not in self.tasks:
            raise KeyError(f"Task {task_id} not found")

        task = self.tasks[task_id]

        # Precondition check and mutation have no ``await`` between them, so
        # the guarded update is atomic under cooperative scheduling — the
        # same contract update_task_state_if relies on.
        if (
            expected_states is not None
            and task["status"]["state"] not in expected_states
        ):
            return None

        if state is not None:
            task["status"] = TaskStatus(
                state=state, timestamp=datetime.now(timezone.utc).isoformat()
            )

        if metadata:
            if "metadata" not in task:
                task["metadata"] = {}
            task["metadata"].update(metadata)

        if new_artifacts:
            if "artifacts" not in task:
                task["artifacts"] = []
            task["artifacts"].extend(new_artifacts)

        if new_messages:
            if "history" not in task:
                task["history"] = []
            # Add IDs to messages for consistency
            for message in new_messages:
                if not isinstance(message, dict):
                    raise TypeError(
                        f"Message must be dict, got {type(message).__name__}"
                    )
                message["task_id"] = task_id
                message["context_id"] = task["context_id"]
                task["history"].append(message)

        return task

    async def update_task_state_if(
        self,
        task_id: UUID,
        from_state: TaskState,
        to_state: TaskState,
    ) -> bool:
        """In-memory CAS: atomic because asyncio yields only at ``await``.

        This method contains no ``await`` between the state read and the
        state write, so the operation is indivisible under cooperative
        scheduling. Adding an ``await`` here would re-introduce the race
        this method exists to prevent.
        """
        task_id = validate_uuid_type(task_id, "task_id")
        task = self.tasks.get(task_id)
        if task is None:
            return False
        if task["status"]["state"] != from_state:
            return False
        task["status"] = TaskStatus(
            state=to_state, timestamp=datetime.now(timezone.utc).isoformat()
        )
        return True

    async def update_context(self, context_id: UUID, context: dict[str, Any]) -> None:
        """Store or update context metadata.

        Note: This stores additional context metadata. Task associations are
        managed automatically via submit_task().

        Args:
            context_id: Context identifier
            context: Context data (format determined by agent implementation)

        Raises:
            TypeError: If context_id is not UUID
        """
        context_id = validate_uuid_type(context_id, "context_id")

        # Note: This method is kept for backward compatibility but contexts
        # are now primarily managed as task lists

    async def load_context(self, context_id: UUID) -> dict[str, Any] | None:
        """Load context task list from storage.

        Args:
            context_id: Unique identifier of the context

        Returns:
            List of task UUIDs if context exists, None otherwise

        Raises:
            TypeError: If context_id is not UUID
        """
        context_id = validate_uuid_type(context_id, "context_id")

        task_list = self.contexts.get(context_id)
        if task_list is None:
            return None
        # Wrap task list in dict to match expected return type
        return {"task_ids": task_list}

    async def append_to_contexts(
        self, context_id: UUID, messages: list[Message]
    ) -> None:
        """Append messages to context history.

        Note: This method is deprecated as contexts now store task lists.
        Messages are stored in task history instead.

        Args:
            context_id: Context to update
            messages: Messages to append to history

        Raises:
            TypeError: If context_id is not UUID or messages is not a list
        """
        context_id = validate_uuid_type(context_id, "context_id")

        if not isinstance(messages, list):
            raise TypeError(f"messages must be list, got {type(messages).__name__}")

        # FIX: Replaced destructive data wipe (self.contexts[context_id] = []) with pass
        # to ensure context-task mapping associations are safely preserved.
        pass

    async def list_tasks(
        self,
        length: int | None = None,
        offset: int = 0,
        owner_did: str | None = None,
    ) -> list[Task]:
        """List tasks in storage, optionally filtered by owner."""
        if owner_did is None:
            all_tasks = list(self.tasks.values())
        else:
            all_tasks = [
                task
                for task_id, task in self.tasks.items()
                if self._task_owners.get(task_id) == owner_did
            ]

        if offset > 0:
            all_tasks = all_tasks[offset:]

        if length is not None and length > 0:
            all_tasks = all_tasks[:length]

        return all_tasks

    async def count_tasks(self, status: TaskState | None = None) -> int:
        """Count number of tasks, optionally filtered by status.

        Args:
            status: Optional strict TaskState to filter by

        Returns:
            Count of matching tasks
        """
        if status is None:
            return len(self.tasks)

        return sum(1 for t in self.tasks.values() if t["status"]["state"] == status)

    async def list_tasks_by_context(
        self,
        context_id: UUID,
        length: int | None = None,
        offset: int = 0,
        owner_did: str | None = None,
    ) -> list[Task]:
        """List tasks belonging to a specific context.

        Used for building conversation history and supporting task refinements.

        Raises:
            TypeError: If context_id is not UUID
        """
        context_id = validate_uuid_type(context_id, "context_id")

        # Get task IDs from context
        task_ids = self.contexts.get(context_id, [])
        if owner_did is None:
            tasks: list[Task] = [
                self.tasks[task_id] for task_id in task_ids if task_id in self.tasks
            ]
        else:
            tasks = [
                self.tasks[task_id]
                for task_id in task_ids
                if task_id in self.tasks and self._task_owners.get(task_id) == owner_did
            ]

        if offset > 0:
            tasks = tasks[offset:]

        if length is not None and length > 0:
            tasks = tasks[:length]

        return tasks

    async def list_contexts(
        self,
        length: int | None = None,
        offset: int = 0,
        owner_did: str | None = None,
    ) -> list[dict[str, Any]]:
        """List contexts in storage, optionally filtered by owner."""
        if owner_did is None:
            items = self.contexts.items()
        else:
            items = [
                (ctx_id, task_ids)
                for ctx_id, task_ids in self.contexts.items()
                if self._context_owners.get(ctx_id) == owner_did
            ]

        contexts = [
            {
                "context_id": ctx_id,
                "task_count": len(task_ids),
                "task_ids": task_ids,
            }
            for ctx_id, task_ids in items
        ]

        if offset > 0:
            contexts = contexts[offset:]

        if length is not None and length > 0:
            contexts = contexts[:length]

        return contexts

    async def clear_context(self, context_id: UUID) -> list[UUID]:
        """Clear all tasks associated with a specific context.

        Args:
            context_id: The context ID to clear

        Returns:
            The IDs of the tasks removed.

        Raises:
            TypeError: If context_id is not UUID
            ValueError: If context does not exist

        Warning: This is a destructive operation.
        """
        context_id = validate_uuid_type(context_id, "context_id")

        # Check if context exists
        if context_id not in self.contexts:
            raise ValueError(f"Context {context_id} not found")

        # Get task IDs from the context (a copy: the list is deleted below)
        task_ids = list(self.contexts.get(context_id, []))

        # Remove all tasks associated with this context
        for task_id in task_ids:
            if task_id in self.tasks:
                del self.tasks[task_id]
            # Also clear feedback for these tasks
            if task_id in self.task_feedback:
                del self.task_feedback[task_id]
            self._task_owners.pop(task_id, None)

        # Remove the context itself
        del self.contexts[context_id]
        self._context_owners.pop(context_id, None)

        logger.info(f"Cleared context {context_id}: removed {len(task_ids)} tasks")
        return task_ids

    async def clear_all(self) -> None:
        """Clear all tasks and contexts from storage.

        Warning: This is a destructive operation.
        """
        self.tasks.clear()
        self.contexts.clear()
        self.task_feedback.clear()
        self._webhook_configs.clear()
        self._task_owners.clear()
        self._context_owners.clear()

    async def get_task_owner(self, task_id: UUID) -> str | None:
        """Return the owner DID for a task, or None if unknown or unowned."""
        task_id = validate_uuid_type(task_id, "task_id")
        return self._task_owners.get(task_id)

    async def load_task_with_owner(
        self, task_id: UUID
    ) -> tuple[Task, str | None] | None:
        """Return a copy of the task and its owner DID, read together."""
        task_id = validate_uuid_type(task_id, "task_id")
        task = self.tasks.get(task_id)
        if task is None:
            return None
        return _fast_deepcopy(task), self._task_owners.get(task_id)

    async def get_context_owner(self, context_id: UUID) -> str | None:
        """Return the owner DID for a context, or None if unknown or unowned."""
        context_id = validate_uuid_type(context_id, "context_id")
        return self._context_owners.get(context_id)

    async def close(self) -> None:
        """Safely close and cleanup resources."""
        await self.clear_all()

    async def store_task_feedback(
        self, task_id: UUID, feedback_data: dict[str, Any]
    ) -> None:
        """Store user feedback for a task.

        Args:
            task_id: Task to associate feedback with
            feedback_data: Feedback content (rating, comments, etc.)

        Raises:
            TypeError: If task_id is not UUID or feedback_data is not dict
        """
        task_id = validate_uuid_type(task_id, "task_id")

        if not isinstance(feedback_data, dict):
            raise TypeError(
                f"feedback_data must be dict, got {type(feedback_data).__name__}"
            )

        if task_id not in self.task_feedback:
            self.task_feedback[task_id] = []
        self.task_feedback[task_id].append(feedback_data)

    async def get_task_feedback(self, task_id: UUID) -> list[dict[str, Any]] | None:
        """Retrieve feedback for a task.

        Args:
            task_id: Task to get feedback for

        Returns:
            List of feedback entries or None if no feedback exists

        Raises:
            TypeError: If task_id is not UUID
        """
        task_id = validate_uuid_type(task_id, "task_id")

        return self.task_feedback.get(task_id)

    # -------------------------------------------------------------------------
    # Webhook Persistence Operations (for long-running tasks)
    # -------------------------------------------------------------------------

    async def save_webhook_config(
        self, task_id: UUID, config: PushNotificationConfig
    ) -> None:
        """Save a webhook configuration for a task.

        Args:
            task_id: Task to associate the webhook config with
            config: Push notification configuration to persist

        Raises:
            TypeError: If task_id is not UUID
        """
        task_id = validate_uuid_type(task_id, "task_id")

        self._webhook_configs[task_id] = config
        logger.debug(f"Saved webhook config for task {task_id}")

    async def load_webhook_config(self, task_id: UUID) -> PushNotificationConfig | None:
        """Load a webhook configuration for a task.

        Args:
            task_id: Task to load the webhook config for

        Returns:
            The webhook configuration if found, None otherwise

        Raises:
            TypeError: If task_id is not UUID
        """
        task_id = validate_uuid_type(task_id, "task_id")

        return self._webhook_configs.get(task_id)

    async def delete_webhook_config(self, task_id: UUID) -> None:
        """Delete a webhook configuration for a task.

        Args:
            task_id: Task to delete the webhook config for

        Raises:
            TypeError: If task_id is not UUID

        Note: Does not raise if the config doesn't exist.
        """
        task_id = validate_uuid_type(task_id, "task_id")

        if task_id in self._webhook_configs:
            del self._webhook_configs[task_id]
            logger.debug(f"Deleted webhook config for task {task_id}")

    async def load_all_webhook_configs(self) -> dict[UUID, PushNotificationConfig]:
        """Load all stored webhook configurations.

        Returns:
            Dictionary mapping task IDs to their webhook configurations
        """
        return dict(self._webhook_configs)
