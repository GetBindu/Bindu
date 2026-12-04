"""PostgreSQL storage implementation using SQLAlchemy with imperative mapping.

This implementation provides a persistent storage backend suitable for:
- Production deployments
- Multi-pod/distributed systems
- Long-term data retention
- Enterprise environments

Hybrid Agent Pattern Support:
- Stores tasks with flexible state transitions (working → input-required → completed)
- Maintains conversation context across multiple tasks
- Supports incremental message history updates
- Enables task refinements through context-based task lookup
- Survives pod restarts and redeployments

Features:
- SQLAlchemy imperative mapping with protocol TypedDicts
- No duplicate ORM models - uses protocol types directly
- Connection pooling for performance
- Automatic retry logic for transient failures
- JSONB for efficient storage of A2A protocol objects
- Transaction support for data consistency
- Indexed queries for fast lookups
"""

from __future__ import annotations as _annotations

from collections.abc import Collection
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, select, update, cast
from sqlalchemy.dialects.postgresql import insert, JSON
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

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

from .base import OwnershipError, Storage
from .helpers import (
    mask_database_url,
    normalize_message_uuids,
    normalize_uuid,
    sanitize_identifier,
    serialize_for_jsonb,
    validate_uuid_type,
)
from .helpers.db_operations import get_current_utc_timestamp, prepare_jsonb_value
from .helpers.normalization import check_reference_count, limit_reference_task_ids
from .schema import (
    contexts_table,
    task_feedback_table,
    tasks_table,
    webhook_configs_table,
)

logger = get_logger("bindu.server.storage.postgres_storage")

# Constants
ENGINE_NOT_INITIALIZED_ERROR = (
    "PostgreSQL engine not initialized. Call connect() first."
)
TERMINAL_STATE_ERROR_TEMPLATE = (
    "Cannot continue task {task_id}: Task is in terminal state '{state}' and is immutable. "
    "Create a new task with referenceTaskIds to continue the conversation."
)


class PostgresStorage(Storage[dict[str, Any]]):
    """PostgreSQL storage implementation using SQLAlchemy imperative mapping.

    Storage Structure:
    - tasks_table: All tasks with JSONB history and artifacts
    - contexts_table: Context metadata and message history
    - task_feedback_table: Optional feedback storage

    Uses protocol TypedDicts directly - no ORM model classes needed.

    Connection Management:
    - Uses SQLAlchemy async engine with connection pool
    - Automatic reconnection on connection loss
    - Configurable pool size and timeouts
    """

    def __init__(
        self,
        database_url: str | None = None,
        pool_min: int | None = None,
        pool_max: int | None = None,
        timeout: int | None = None,
        command_timeout: int | None = None,
        did: str | None = None,
    ):
        """Initialize PostgreSQL storage with SQLAlchemy.

        Args:
            database_url: PostgreSQL connection URL (defaults to settings)
            pool_min: Minimum pool size (defaults to settings)
            pool_max: Maximum pool size (defaults to settings)
            timeout: Connection timeout in seconds (defaults to settings)
            command_timeout: Command timeout in seconds (defaults to settings)
            did: Decentralized Identifier for schema-based multi-tenancy isolation.
                If provided, all operations will be scoped to this DID's schema.
                If None, uses the 'public' schema (legacy behavior).
        """
        # Use database URL from settings or parameter
        db_url = database_url or app_settings.storage.postgres_url

        # Ensure asyncpg driver is specified
        if db_url is not None:
            if db_url.startswith("postgresql://"):
                db_url = db_url.replace("postgresql://", "postgresql+asyncpg://", 1)
            elif not db_url.startswith("postgresql+asyncpg://"):
                db_url = f"postgresql+asyncpg://{db_url}"

        self.database_url: str | None = db_url
        self.pool_min = pool_min or app_settings.storage.postgres_pool_min
        self.pool_max = pool_max or app_settings.storage.postgres_pool_max
        self.timeout = timeout or app_settings.storage.postgres_timeout
        self.command_timeout = (
            command_timeout or app_settings.storage.postgres_command_timeout
        )

        self._engine = None
        self._session_factory = None
        self.did = did
        self.schema_name: str | None = None

        # If DID is provided, compute the schema name
        if did:
            from bindu.utils.schema_manager import sanitize_did_for_schema

            self.schema_name = sanitize_did_for_schema(did)
            logger.info(
                f"PostgresStorage configured for DID '{did}' using schema '{self.schema_name}'"
            )

    async def connect(self) -> None:
        """Initialize SQLAlchemy engine and session factory.

        Raises:
            ConnectionError: If unable to connect to database
        """
        try:
            # Type narrowing: database_url should be set
            assert self.database_url is not None, "Database URL must be configured"

            masked_url = mask_database_url(self.database_url)
            logger.info("Connecting to PostgreSQL database with SQLAlchemy...")

            # Scope every pooled connection to the DID schema by passing
            # search_path as a connection startup parameter. Unlike a SET run
            # from a connect hook, a startup parameter is the session default:
            # transaction rollbacks (including the pool's reset-on-return)
            # cannot undo it.
            connect_args: dict[str, Any] = {}
            if self.schema_name:
                sanitized_schema = sanitize_identifier(self.schema_name)
                connect_args["server_settings"] = {
                    "search_path": f'"{sanitized_schema}"'
                }

            # Create async engine
            self._engine = create_async_engine(
                self.database_url,
                pool_size=self.pool_max,
                max_overflow=0,
                pool_timeout=self.timeout,
                pool_pre_ping=True,  # Verify connections before using
                echo=False,  # Set to True for SQL query logging
                connect_args=connect_args,
            )

            # Create session factory
            self._session_factory = async_sessionmaker(
                self._engine,
                class_=AsyncSession,
                expire_on_commit=False,
            )

            # If DID is provided, initialize the schema (this also tests the connection)
            if self.did and self.schema_name:
                from bindu.utils.schema_manager import initialize_did_schema

                logger.info(
                    f"Initializing schema '{self.schema_name}' for DID '{self.did}'..."
                )
                await initialize_did_schema(
                    self._engine, self.schema_name, create_tables=True
                )
                logger.info(f"Schema '{self.schema_name}' initialized successfully")
            else:
                # Test connection if no DID schema initialization
                async with self._engine.begin() as conn:
                    await conn.execute(select(1))

            logger.info(
                f"PostgreSQL storage connected to {masked_url} (pool_size={self.pool_max})"
                + (f" using schema '{self.schema_name}'" if self.schema_name else "")
            )

        except (SQLAlchemyError, OSError, ConnectionError, Exception) as e:
            logger.error(f"Failed to connect to PostgreSQL: {e}")
            raise ConnectionError(f"Failed to connect to PostgreSQL: {e}") from e

    async def close(self) -> None:
        """Close SQLAlchemy engine and connection pool."""
        if self._engine:
            await self._engine.dispose()
            logger.info("PostgreSQL connection pool closed")
            self._engine = None
            self._session_factory = None

    def _ensure_connected(self) -> None:
        """Ensure engine is initialized.

        Raises:
            RuntimeError: If engine is not initialized
        """
        if self._engine is None or self._session_factory is None:
            raise RuntimeError(ENGINE_NOT_INITIALIZED_ERROR)

    def _get_session_with_schema(self):
        """Create a session factory that will set search_path on connection.

        This ensures all queries within the session use the DID's schema
        without needing to qualify table names.

        Returns:
            AsyncSession context manager
        """
        # Return the session factory directly - search_path will be set
        # at the connection level via event listeners or within transactions
        assert self._session_factory is not None, "Session factory not initialized"
        return self._session_factory()

    async def _retry_on_connection_error(self, func, *args, **kwargs):
        """Retry function on connection errors using Tenacity.

        Args:
            func: Async function to retry
            *args: Positional arguments for func
            **kwargs: Keyword arguments for func

        Returns:
            Result of func

        Raises:
            Exception: If all retries fail
        """
        # Use Tenacity-based retry with storage configuration
        from bindu.utils.retry import execute_with_retry

        max_retries = app_settings.storage.postgres_max_retries
        retry_delay = app_settings.storage.postgres_retry_delay

        return await execute_with_retry(
            func,
            *args,
            max_attempts=max_retries,
            min_wait=retry_delay,
            max_wait=retry_delay * max_retries,
            **kwargs,
        )

    def _row_to_task(self, row) -> Task:
        """Convert database row to Task protocol type.

        Args:
            row: SQLAlchemy Row object

        Returns:
            Task TypedDict from protocol
        """
        return Task(
            id=row.id,
            context_id=row.context_id,
            kind=row.kind,
            status=TaskStatus(
                state=row.state, timestamp=row.state_timestamp.isoformat()
            ),
            history=row.history or [],
            artifacts=row.artifacts or [],
            metadata=row.metadata or {},
        )

    # -------------------------------------------------------------------------
    # Task Operations
    # -------------------------------------------------------------------------

    async def load_task(
        self, task_id: UUID, history_length: int | None = None
    ) -> Task | None:
        """Load a task from PostgreSQL using SQLAlchemy.

        Args:
            task_id: Unique identifier of the task
            history_length: Optional limit on message history length

        Returns:
            Task object if found, None otherwise

        Raises:
            TypeError: If task_id is not UUID
        """
        task_id = validate_uuid_type(task_id, "task_id")

        self._ensure_connected()

        async def _load():
            async with self._get_session_with_schema() as session:
                stmt = select(tasks_table).where(tasks_table.c.id == task_id)
                result = await session.execute(stmt)
                row = result.first()

                if row is None:
                    return None

                task = self._row_to_task(row)

                # Limit history if requested
                if history_length is not None and history_length > 0:
                    task["history"] = task["history"][-history_length:]

                return task

        return await self._retry_on_connection_error(_load)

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
                owner on creation. When this call also creates the context,
                the context's owner is recorded too. Context ownership is
                write-once by virtue of the ``on_conflict_do_nothing`` insert
                on ``contexts``; subsequent tasks on an existing context do
                not overwrite its owner.

        Returns:
            Task in 'submitted' state (new or continued)

        Raises:
            TypeError: If IDs are invalid types
            ValueError: If attempting to continue a terminal task
            OwnershipError: If the context belongs to another caller, or the
                task exists and belongs to another caller or another context
        """
        context_id = validate_uuid_type(context_id, "context_id")
        task_id = normalize_uuid(message.get("task_id"), "task_id")
        # Refuse before parsing an arbitrarily long list.
        check_reference_count(message)
        message = normalize_message_uuids(
            message, task_id=task_id, context_id=context_id
        )
        message = limit_reference_task_ids(message)

        self._ensure_connected()

        async def _submit():
            async with self._get_session_with_schema() as session:
                async with session.begin():
                    # Check if task exists. FOR UPDATE: once the ownership
                    # check below passes, the row cannot be deleted, replaced
                    # or finished by another transaction until this append
                    # commits.
                    stmt = (
                        select(tasks_table)
                        .where(tasks_table.c.id == task_id)
                        .with_for_update()
                    )
                    result = await session.execute(stmt)
                    existing = result.first()

                    # Referenced tasks feed their history to the agent, so
                    # each one that exists must belong to the caller (None ==
                    # None in dev mode). An id that names no task is accepted;
                    # the worker re-checks on load.
                    ref_ids = message.get("reference_task_ids") or []
                    if ref_ids:
                        ref_rows = await session.execute(
                            select(tasks_table.c.owner_did).where(
                                tasks_table.c.id.in_(ref_ids)
                            )
                        )
                        if any(row.owner_did != caller_did for row in ref_rows):
                            raise OwnershipError(
                                "Referenced task is not available to this caller."
                            )

                    if existing:
                        # Continuing a task requires owning it, and the
                        # supplied context must be the task's own. Checked
                        # before the terminal-state check so a foreign task_id
                        # gets the same OwnershipError whatever its state.
                        # Dev mode (auth off) stores owner NULL and passes
                        # caller None, so None == None and continuation stays
                        # allowed; a NULL-owned task continued by an
                        # authenticated caller is refused, matching get_task.
                        if (
                            existing.owner_did != caller_did
                            or existing.context_id != context_id
                        ):
                            raise OwnershipError(
                                "Task is not available to this caller."
                            )

                        # Task exists - check if mutable
                        current_state = existing.state

                        if current_state in app_settings.agent.terminal_states:
                            raise ValueError(
                                TERMINAL_STATE_ERROR_TEMPLATE.format(
                                    task_id=task_id, state=current_state
                                )
                            )

                        logger.info(
                            f"Continuing existing task {task_id} from state '{current_state}'"
                        )

                        # Guard on state as well. The row lock above already
                        # prevents a concurrent change, so zero rows here
                        # means the task is terminal; refuse it in this same
                        # transaction.
                        terminal_states = app_settings.agent.terminal_states
                        stmt = (
                            update(tasks_table)
                            .where(tasks_table.c.id == task_id)
                            .where(tasks_table.c.state.notin_(terminal_states))
                            .values(
                                history=func.jsonb_concat(
                                    tasks_table.c.history,
                                    prepare_jsonb_value([message]),
                                ),
                                state="submitted",
                                state_timestamp=get_current_utc_timestamp(),
                                updated_at=get_current_utc_timestamp(),
                            )
                            .returning(tasks_table)
                        )
                        result = await session.execute(stmt)
                        updated_row = result.first()

                        if updated_row is None:
                            state_now = (
                                await session.execute(
                                    select(tasks_table.c.state).where(
                                        tasks_table.c.id == task_id
                                    )
                                )
                            ).scalar()
                            raise ValueError(
                                TERMINAL_STATE_ERROR_TEMPLATE.format(
                                    task_id=task_id, state=state_now
                                )
                            )

                        return self._row_to_task(updated_row)

                    # Ensure context exists BEFORE creating task (foreign key constraint).
                    # owner_did set on insert; on_conflict_do_nothing preserves existing
                    # context owner (write-once semantics).
                    stmt = insert(contexts_table).values(
                        id=context_id,
                        owner_did=caller_did,
                        context_data={},
                        message_history=[],
                    )
                    stmt = stmt.on_conflict_do_nothing(index_elements=["id"])
                    await session.execute(stmt)

                    # Confirm context ownership matches caller. With
                    # on_conflict_do_nothing, an existing context's owner is
                    # preserved; here we refuse the write if that owner is
                    # somebody else. Query is cheap (PK lookup on contexts.id).
                    owner_row = await session.execute(
                        select(contexts_table.c.owner_did).where(
                            contexts_table.c.id == context_id
                        )
                    )
                    existing_owner = owner_row.scalar()
                    if existing_owner != caller_did:
                        raise OwnershipError(
                            f"Context {context_id} is owned by a different caller."
                        )

                    now = get_current_utc_timestamp()
                    stmt = (
                        insert(tasks_table)
                        .values(
                            id=task_id,
                            context_id=context_id,
                            owner_did=caller_did,
                            kind="task",
                            state="submitted",
                            state_timestamp=now,
                            history=prepare_jsonb_value([message]),
                            artifacts=[],
                            metadata={},
                        )
                        .returning(tasks_table)
                    )
                    result = await session.execute(stmt)
                    new_row = result.first()

                    return self._row_to_task(new_row)

        return await self._retry_on_connection_error(_submit)

    async def update_task(
        self,
        task_id: UUID,
        state: TaskState | None = None,
        new_artifacts: list[Artifact] | None = None,
        new_messages: list[Message] | None = None,
        metadata: dict[str, Any] | None = None,
        expected_states: Collection[str] | None = None,
    ) -> Task | None:
        """Update task state and append new content using SQLAlchemy.

        Args:
            task_id: Task to update
            state: New task state, or None to leave the state untouched
                (metadata-only write)
            new_artifacts: Optional artifacts to append
            new_messages: Optional messages to append to history
            metadata: Optional metadata to update/merge
            expected_states: Optional precondition — the guarded write is a
                single conditional UPDATE (``WHERE state IN (...)``), so the
                state check, the state write, and the content append commit
                atomically under the row lock, like update_task_state_if

        Returns:
            Updated task object, or None when expected_states was given and
            the current state was not among them (nothing changed)

        Raises:
            TypeError: If task_id is not UUID
            KeyError: If task not found
        """
        task_id = validate_uuid_type(task_id, "task_id")

        self._ensure_connected()

        async def _update():
            async with self._get_session_with_schema() as session:
                async with session.begin():
                    # Check if task exists
                    stmt = select(tasks_table).where(tasks_table.c.id == task_id)
                    result = await session.execute(stmt)
                    task_row = result.first()

                    if task_row is None:
                        raise KeyError(f"Task {task_id} not found")

                    now = get_current_utc_timestamp()
                    update_values: dict[str, Any] = {
                        "updated_at": now,
                    }

                    if state is not None:
                        update_values["state"] = state
                        update_values["state_timestamp"] = now

                    if metadata:
                        update_values["metadata"] = func.jsonb_concat(
                            tasks_table.c.metadata, prepare_jsonb_value(metadata)
                        )

                    if new_artifacts:
                        update_values["artifacts"] = func.jsonb_concat(
                            tasks_table.c.artifacts, prepare_jsonb_value(new_artifacts)
                        )

                    if new_messages:
                        for message in new_messages:
                            if not isinstance(message, dict):
                                raise TypeError(
                                    f"Message must be dict, got {type(message).__name__}"
                                )
                            normalize_message_uuids(
                                message, task_id=task_id, context_id=task_row.context_id
                            )

                        update_values["history"] = func.jsonb_concat(
                            tasks_table.c.history, prepare_jsonb_value(new_messages)
                        )

                    # Execute update. With expected_states this is a single
                    # conditional UPDATE: Postgres takes the row lock, so the
                    # precondition and every value above commit atomically.
                    stmt = update(tasks_table).where(tasks_table.c.id == task_id)
                    if expected_states is not None:
                        stmt = stmt.where(tasks_table.c.state.in_(expected_states))
                    stmt = stmt.values(**update_values).returning(tasks_table)
                    result = await session.execute(stmt)
                    updated_row = result.first()

                    if updated_row is None:
                        # The row exists (checked above) but its state moved
                        # outside expected_states concurrently — precondition
                        # failed, nothing written.
                        return None

                    return self._row_to_task(updated_row)

        return await self._retry_on_connection_error(_update)

    async def update_task_state_if(
        self,
        task_id: UUID,
        from_state: TaskState,
        to_state: TaskState,
    ) -> bool:
        """Postgres CAS via a single conditional ``UPDATE`` with ``RETURNING``.

        Atomicity comes from the per-row lock Postgres takes when an
        ``UPDATE`` matches a row. If the ``state = :from_state`` predicate
        does not match (task missing or state already moved), zero rows
        are returned and the swap is reported as failed.
        """
        task_id = validate_uuid_type(task_id, "task_id")
        self._ensure_connected()

        async def _cas() -> bool:
            async with self._get_session_with_schema() as session:
                async with session.begin():
                    now = get_current_utc_timestamp()
                    stmt = (
                        update(tasks_table)
                        .where(tasks_table.c.id == task_id)
                        .where(tasks_table.c.state == from_state)
                        .values(
                            state=to_state,
                            state_timestamp=now,
                            updated_at=now,
                        )
                        .returning(tasks_table.c.id)
                    )
                    result = await session.execute(stmt)
                    return result.first() is not None

        return await self._retry_on_connection_error(_cas)

    async def list_tasks(
        self,
        length: int | None = None,
        offset: int = 0,
        owner_did: str | None = None,
    ) -> list[Task]:
        """List tasks using SQLAlchemy, optionally filtered by owner."""
        self._ensure_connected()

        async def _list():
            async with self._get_session_with_schema() as session:
                stmt = select(tasks_table).order_by(tasks_table.c.created_at.desc())

                if owner_did is not None:
                    stmt = stmt.where(tasks_table.c.owner_did == owner_did)

                if length is not None:
                    stmt = stmt.limit(length)
                if offset > 0:
                    stmt = stmt.offset(offset)

                result = await session.execute(stmt)
                rows = result.fetchall()

                return [self._row_to_task(row) for row in rows]

        return await self._retry_on_connection_error(_list)

    async def count_tasks(self, status: TaskState | None = None) -> int:
        """Count number of tasks, optionally filtered by status.

        Args:
            status: Optional strict TaskState to filter by

        Returns:
            Count of matching tasks
        """
        self._ensure_connected()

        async def _count():
            async with self._get_session_with_schema() as session:
                stmt = select(func.count()).select_from(tasks_table)

                if status is not None:
                    stmt = stmt.where(tasks_table.c.state == status)

                result = await session.execute(stmt)
                return result.scalar() or 0

        return await self._retry_on_connection_error(_count)

    async def list_tasks_by_context(
        self,
        context_id: UUID,
        length: int | None = None,
        offset: int = 0,
        owner_did: str | None = None,
    ) -> list[Task]:
        """List tasks belonging to a specific context.

        Raises:
            TypeError: If context_id is not UUID
        """
        context_id = validate_uuid_type(context_id, "context_id")

        self._ensure_connected()

        async def _list():
            async with self._get_session_with_schema() as session:
                stmt = (
                    select(tasks_table)
                    .where(tasks_table.c.context_id == context_id)
                    .order_by(tasks_table.c.created_at.asc())
                )

                if owner_did is not None:
                    stmt = stmt.where(tasks_table.c.owner_did == owner_did)

                if length is not None:
                    stmt = stmt.limit(length)
                if offset > 0:
                    stmt = stmt.offset(offset)

                result = await session.execute(stmt)
                rows = result.fetchall()

                return [self._row_to_task(row) for row in rows]

        return await self._retry_on_connection_error(_list)

    # -------------------------------------------------------------------------
    # Context Operations
    # -------------------------------------------------------------------------

    async def load_context(self, context_id: UUID) -> dict[str, Any] | None:
        """Load context from storage using SQLAlchemy.

        Args:
            context_id: Unique identifier of the context

        Returns:
            Context data if found, None otherwise

        Raises:
            TypeError: If context_id is not UUID
        """
        context_id = validate_uuid_type(context_id, "context_id")

        self._ensure_connected()

        async def _load():
            async with self._get_session_with_schema() as session:
                stmt = select(contexts_table).where(contexts_table.c.id == context_id)
                result = await session.execute(stmt)
                row = result.first()

                return row.context_data if row else None

        return await self._retry_on_connection_error(_load)

    async def update_context(self, context_id: UUID, context: dict[str, Any]) -> None:
        """Store or update context using SQLAlchemy.

        Args:
            context_id: Context identifier
            context: Context data

        Raises:
            TypeError: If context_id is not UUID
        """
        context_id = validate_uuid_type(context_id, "context_id")

        self._ensure_connected()

        async def _update():
            async with self._get_session_with_schema() as session:
                async with session.begin():
                    context_data = context if isinstance(context, dict) else {}
                    stmt = insert(contexts_table).values(
                        id=context_id,
                        context_data=serialize_for_jsonb(context_data),
                        message_history=[],
                    )
                    stmt = stmt.on_conflict_do_update(
                        index_elements=["id"],
                        set_={
                            "context_data": serialize_for_jsonb(context_data),
                            "updated_at": get_current_utc_timestamp(),
                        },
                    )
                    await session.execute(stmt)

        await self._retry_on_connection_error(_update)

    async def append_to_contexts(
        self, context_id: UUID, messages: list[Message]
    ) -> None:
        """Append messages to context history using SQLAlchemy.

        Args:
            context_id: Context to update
            messages: Messages to append to history

        Raises:
            TypeError: If context_id is not UUID or messages is not a list
        """
        context_id = validate_uuid_type(context_id, "context_id")

        if not isinstance(messages, list):
            raise TypeError(f"messages must be list, got {type(messages).__name__}")

        self._ensure_connected()

        async def _append():
            async with self._get_session_with_schema() as session:
                async with session.begin():
                    # Ensure context exists
                    stmt = insert(contexts_table).values(
                        id=context_id,
                        context_data={},
                        message_history=[],
                    )
                    stmt = stmt.on_conflict_do_nothing(index_elements=["id"])
                    await session.execute(stmt)

                    stmt = (
                        update(contexts_table)
                        .where(contexts_table.c.id == context_id)
                        .values(
                            message_history=func.jsonb_concat(
                                contexts_table.c.message_history,
                                prepare_jsonb_value(messages),
                            ),
                            updated_at=get_current_utc_timestamp(),
                        )
                    )
                    await session.execute(stmt)

        await self._retry_on_connection_error(_append)

    async def list_contexts(
        self,
        length: int | None = None,
        offset: int = 0,
        owner_did: str | None = None,
    ) -> list[dict[str, Any]]:
        """List contexts using SQLAlchemy, optionally filtered by owner."""
        self._ensure_connected()

        async def _list():
            async with self._get_session_with_schema() as session:
                # Query contexts with task counts
                stmt = (
                    select(
                        contexts_table.c.id.label("context_id"),
                        func.count(tasks_table.c.id).label("task_count"),
                        func.coalesce(
                            func.json_agg(tasks_table.c.id).filter(
                                tasks_table.c.id.isnot(None)
                            ),
                            cast("[]", JSON),
                        ).label("task_ids"),
                    )
                    .outerjoin(
                        tasks_table, contexts_table.c.id == tasks_table.c.context_id
                    )
                    .group_by(contexts_table.c.id)
                    .order_by(contexts_table.c.created_at.desc())
                )

                if owner_did is not None:
                    stmt = stmt.where(contexts_table.c.owner_did == owner_did)

                if length is not None:
                    stmt = stmt.limit(length)
                if offset > 0:
                    stmt = stmt.offset(offset)

                result = await session.execute(stmt)
                rows = result.fetchall()

                return [
                    {
                        "context_id": row.context_id,
                        "task_count": row.task_count,
                        "task_ids": row.task_ids,
                    }
                    for row in rows
                ]

        return await self._retry_on_connection_error(_list)

    # -------------------------------------------------------------------------
    # Utility Operations
    # -------------------------------------------------------------------------

    async def clear_context(self, context_id: UUID) -> list[UUID]:
        """Clear all tasks associated with a specific context.

        Args:
            context_id: The context ID to clear

        Returns:
            The IDs of the tasks deleted, read from the DELETE itself.

        Raises:
            TypeError: If context_id is not UUID
            ValueError: If context does not exist

        Warning: This is a destructive operation.
        """
        context_id = validate_uuid_type(context_id, "context_id")

        self._ensure_connected()

        async def _clear():
            async with self._get_session_with_schema() as session:
                async with session.begin():
                    # Check if context exists. The row lock makes a task
                    # being added to this context wait for the clear, so it
                    # can't be cascade-deleted without appearing in the IDs
                    # returned below.
                    stmt = (
                        select(contexts_table)
                        .where(contexts_table.c.id == context_id)
                        .with_for_update()
                    )
                    result = await session.execute(stmt)
                    context = result.first()

                    if context is None:
                        raise ValueError(f"Context {context_id} not found")

                    # Delete tasks (cascade will delete feedback)
                    stmt = (
                        delete(tasks_table)
                        .where(tasks_table.c.context_id == context_id)
                        .returning(tasks_table.c.id)
                    )
                    result = await session.execute(stmt)
                    deleted_ids = [row[0] for row in result.all()]
                    deleted_count = len(deleted_ids)

                    # Delete context
                    stmt = delete(contexts_table).where(
                        contexts_table.c.id == context_id
                    )
                    await session.execute(stmt)

                    logger.info(
                        f"Cleared context {context_id}: removed {deleted_count} tasks"
                    )
                    return deleted_ids

        return await self._retry_on_connection_error(_clear)

    async def clear_all(self) -> None:
        """Clear all tasks and contexts from storage.

        Warning: This is a destructive operation.
        """
        self._ensure_connected()

        async def _clear():
            async with self._get_session_with_schema() as session:
                async with session.begin():
                    await session.execute(delete(webhook_configs_table))
                    await session.execute(delete(task_feedback_table))
                    await session.execute(delete(tasks_table))
                    await session.execute(delete(contexts_table))
                    logger.info(
                        "Cleared all tasks, contexts, feedback, and webhook configs"
                    )

        await self._retry_on_connection_error(_clear)

    # -------------------------------------------------------------------------
    # Feedback Operations
    # -------------------------------------------------------------------------

    async def store_task_feedback(
        self, task_id: UUID, feedback_data: dict[str, Any]
    ) -> None:
        """Store user feedback for a task using SQLAlchemy.

        Args:
            task_id: Task to associate feedback with
            feedback_data: Feedback content

        Raises:
            TypeError: If task_id is not UUID or feedback_data is not dict
        """
        task_id = validate_uuid_type(task_id, "task_id")

        if not isinstance(feedback_data, dict):
            raise TypeError(
                f"feedback_data must be dict, got {type(feedback_data).__name__}"
            )

        self._ensure_connected()

        async def _store():
            async with self._get_session_with_schema() as session:
                async with session.begin():
                    stmt = insert(task_feedback_table).values(
                        task_id=task_id,
                        feedback_data=serialize_for_jsonb(feedback_data),
                    )
                    await session.execute(stmt)

        await self._retry_on_connection_error(_store)

    async def get_task_feedback(self, task_id: UUID) -> list[dict[str, Any]] | None:
        """Retrieve feedback for a task using SQLAlchemy.

        Args:
            task_id: Task to get feedback for

        Returns:
            List of feedback entries or None if no feedback exists

        Raises:
            TypeError: If task_id is not UUID
        """
        task_id = validate_uuid_type(task_id, "task_id")

        self._ensure_connected()

        async def _get():
            async with self._get_session_with_schema() as session:
                stmt = (
                    select(task_feedback_table)
                    .where(task_feedback_table.c.task_id == task_id)
                    .order_by(task_feedback_table.c.created_at.asc())
                )
                result = await session.execute(stmt)
                rows = result.fetchall()

                if not rows:
                    return None

                return [row.feedback_data for row in rows]

        return await self._retry_on_connection_error(_get)

    # -------------------------------------------------------------------------
    # Webhook Persistence Operations (for long-running tasks)
    # -------------------------------------------------------------------------

    async def save_webhook_config(
        self, task_id: UUID, config: PushNotificationConfig
    ) -> None:
        """Save a webhook configuration for a task using SQLAlchemy.

        Uses upsert to handle both insert and update scenarios.

        Args:
            task_id: Task to associate the webhook config with
            config: Push notification configuration to persist

        Raises:
            TypeError: If task_id is not UUID
        """
        task_id = validate_uuid_type(task_id, "task_id")

        self._ensure_connected()

        async def _save():
            async with self._get_session_with_schema() as session:
                async with session.begin():
                    config_data = serialize_for_jsonb(config)
                    stmt = insert(webhook_configs_table).values(
                        task_id=task_id,
                        config=config_data,
                    )
                    stmt = stmt.on_conflict_do_update(
                        index_elements=["task_id"],
                        set_={
                            "config": config_data,
                            "updated_at": get_current_utc_timestamp(),
                        },
                    )
                    await session.execute(stmt)
                    logger.debug(f"Saved webhook config for task {task_id}")

        await self._retry_on_connection_error(_save)

    async def load_webhook_config(self, task_id: UUID) -> PushNotificationConfig | None:
        """Load a webhook configuration for a task using SQLAlchemy.

        Args:
            task_id: Task to load the webhook config for

        Returns:
            The webhook configuration if found, None otherwise

        Raises:
            TypeError: If task_id is not UUID
        """
        task_id = validate_uuid_type(task_id, "task_id")

        self._ensure_connected()

        async def _load():
            async with self._get_session_with_schema() as session:
                stmt = select(webhook_configs_table).where(
                    webhook_configs_table.c.task_id == task_id
                )
                result = await session.execute(stmt)
                row = result.first()

                if row is None:
                    return None

                return row.config

        return await self._retry_on_connection_error(_load)

    async def delete_webhook_config(self, task_id: UUID) -> None:
        """Delete a webhook configuration for a task using SQLAlchemy.

        Args:
            task_id: Task to delete the webhook config for

        Raises:
            TypeError: If task_id is not UUID

        Note: Does not raise if the config doesn't exist.
        """
        task_id = validate_uuid_type(task_id, "task_id")

        self._ensure_connected()

        async def _delete():
            async with self._get_session_with_schema() as session:
                async with session.begin():
                    stmt = delete(webhook_configs_table).where(
                        webhook_configs_table.c.task_id == task_id
                    )
                    result = await session.execute(stmt)
                    if result.rowcount > 0:
                        logger.debug(f"Deleted webhook config for task {task_id}")

        await self._retry_on_connection_error(_delete)

    async def load_all_webhook_configs(self) -> dict[UUID, PushNotificationConfig]:
        """Load all stored webhook configurations using SQLAlchemy.

        Used during initialization to restore webhook state after restart.

        Returns:
            Dictionary mapping task IDs to their webhook configurations
        """
        self._ensure_connected()

        async def _load_all():
            async with self._get_session_with_schema() as session:
                stmt = select(webhook_configs_table)
                result = await session.execute(stmt)
                rows = result.fetchall()

                return {row.task_id: row.config for row in rows}

        return await self._retry_on_connection_error(_load_all)

    # -------------------------------------------------------------------------
    # Ownership Lookup
    # -------------------------------------------------------------------------

    async def get_task_owner(self, task_id: UUID) -> str | None:
        """Return the owner DID for a task, or None if unknown or unowned."""
        task_id = validate_uuid_type(task_id, "task_id")
        self._ensure_connected()

        async def _lookup():
            async with self._get_session_with_schema() as session:
                stmt = select(tasks_table.c.owner_did).where(
                    tasks_table.c.id == task_id
                )
                result = await session.execute(stmt)
                row = result.first()
                if row is None:
                    return None
                return row.owner_did

        return await self._retry_on_connection_error(_lookup)

    async def load_task_with_owner(
        self, task_id: UUID
    ) -> tuple[Task, str | None] | None:
        """Return the task and its owner DID from the same row."""
        task_id = validate_uuid_type(task_id, "task_id")
        self._ensure_connected()

        async def _load():
            async with self._get_session_with_schema() as session:
                stmt = select(tasks_table).where(tasks_table.c.id == task_id)
                result = await session.execute(stmt)
                row = result.first()
                if row is None:
                    return None
                return self._row_to_task(row), row.owner_did

        return await self._retry_on_connection_error(_load)

    async def get_context_owner(self, context_id: UUID) -> str | None:
        """Return the owner DID for a context, or None if unknown or unowned."""
        context_id = validate_uuid_type(context_id, "context_id")
        self._ensure_connected()

        async def _lookup():
            async with self._get_session_with_schema() as session:
                stmt = select(contexts_table.c.owner_did).where(
                    contexts_table.c.id == context_id
                )
                result = await session.execute(stmt)
                row = result.first()
                if row is None:
                    return None
                return row.owner_did

        return await self._retry_on_connection_error(_lookup)
