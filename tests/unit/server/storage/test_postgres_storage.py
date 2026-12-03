"""PostgresStorage connect() and submit_task() without a database.

A scripted fake session stands in for SQLAlchemy: each ``execute`` call
records the statement and returns the next canned result. Tests assert on
which statements ran (no write after a refusal) and on the compiled SQL of
the ones that matter. Real-database coverage of the same paths lives in
``tests/integration/test_task_ownership.py``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql.dml import Insert, Update

from bindu.server.storage.base import (
    MAX_REFERENCE_TASK_IDS,
    OwnershipError,
    ReferenceLimitError,
)
from bindu.server.storage.postgres_storage import PostgresStorage
from bindu.settings import app_settings
from bindu.utils.schema_manager import sanitize_did_for_schema


class _Result:
    def __init__(self, rows: list[Any]):
        self._rows = rows

    def first(self):
        return self._rows[0] if self._rows else None

    def scalar(self):
        return self._rows[0] if self._rows else None

    def __iter__(self):
        return iter(self._rows)


class _Begin:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    def __init__(self, results: list[list[Any]]):
        self._results = list(results)
        self.statements: list[Any] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def begin(self):
        return _Begin()

    async def execute(self, stmt):
        self.statements.append(stmt)
        assert self._results, f"unexpected extra statement: {stmt}"
        return _Result(self._results.pop(0))

    @property
    def writes(self) -> list[Any]:
        return [s for s in self.statements if isinstance(s, (Insert, Update))]


def _storage(results: list[list[Any]]) -> tuple[PostgresStorage, _Session]:
    storage = PostgresStorage(database_url="postgresql://u@localhost/unused")
    session = _Session(results)
    setattr(storage, "_engine", object())
    setattr(storage, "_session_factory", lambda: session)
    return storage, session


def _row(task_id, context_id, owner, state="input-required"):
    return SimpleNamespace(
        id=task_id,
        context_id=context_id,
        owner_did=owner,
        kind="task",
        state=state,
        state_timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
        history=[],
        artifacts=[],
        metadata={},
    )


def _message(task_id, context_id, refs=None):
    msg: dict[str, Any] = {
        "message_id": uuid4(),
        "task_id": task_id,
        "context_id": context_id,
        "kind": "message",
        "role": "user",
        "parts": [{"kind": "text", "text": "hi"}],
    }
    if refs is not None:
        msg["reference_task_ids"] = refs
    return msg


def _params(stmt) -> dict[str, Any]:
    return stmt.compile(dialect=postgresql.dialect()).params


class TestConnectSearchPath:
    """The DID schema is set as a connection startup parameter."""

    @pytest.mark.asyncio
    async def test_did_schema_passed_as_server_setting(self):
        did = "did:bindu:alice:agent-1"
        storage = PostgresStorage(database_url="postgresql://u@localhost/x", did=did)
        engine = object()

        with (
            patch(
                "bindu.server.storage.postgres_storage.create_async_engine",
                return_value=engine,
            ) as create,
            patch(
                "bindu.utils.schema_manager.initialize_did_schema",
                new=AsyncMock(),
            ) as init_schema,
        ):
            await storage.connect()

        schema = sanitize_did_for_schema(did)
        assert storage.schema_name == schema
        assert create.call_args.kwargs["connect_args"] == {
            "server_settings": {"search_path": f'"{schema}"'}
        }
        init_schema.assert_awaited_once_with(engine, schema, create_tables=True)

    @pytest.mark.asyncio
    async def test_no_did_leaves_search_path_default(self):
        storage = PostgresStorage(database_url="postgresql://u@localhost/x")
        conn = SimpleNamespace(execute=AsyncMock())

        class _Engine:
            def begin(self):
                class _Cm:
                    async def __aenter__(self):
                        return conn

                    async def __aexit__(self, *exc):
                        return False

                return _Cm()

        with patch(
            "bindu.server.storage.postgres_storage.create_async_engine",
            return_value=_Engine(),
        ) as create:
            await storage.connect()

        assert create.call_args.kwargs["connect_args"] == {}
        conn.execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_unsafe_schema_name_refused(self):
        storage = PostgresStorage(database_url="postgresql://u@localhost/x")
        storage.schema_name = 'x"; DROP SCHEMA public; --'

        with (
            patch(
                "bindu.server.storage.postgres_storage.create_async_engine"
            ) as create,
            pytest.raises(ConnectionError),
        ):
            await storage.connect()

        create.assert_not_called()


class TestSubmitTaskContinuation:
    """Continuing an existing task requires the same owner and context."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "owner,caller,same_ctx",
        [
            ("did:a", "did:b", True),
            (None, "did:a", True),
            ("did:a", None, True),
            ("did:a", "did:a", False),
        ],
    )
    @pytest.mark.parametrize("state", ["input-required", "completed"])
    async def test_refused_without_any_write(self, owner, caller, same_ctx, state):
        ctx, tid = uuid4(), uuid4()
        stored_ctx = ctx if same_ctx else uuid4()
        storage, session = _storage([[_row(tid, stored_ctx, owner, state)]])

        with pytest.raises(OwnershipError) as exc:
            await storage.submit_task(ctx, _message(tid, ctx), caller_did=caller)

        assert str(tid) not in str(exc.value)
        assert session.writes == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("owner", ["did:a", None])
    async def test_same_owner_continues_with_state_guard(self, owner):
        ctx, tid = uuid4(), uuid4()
        updated = _row(tid, ctx, owner, state="submitted")
        storage, session = _storage([[_row(tid, ctx, owner)], [updated]])

        task = await storage.submit_task(ctx, _message(tid, ctx), caller_did=owner)

        assert task["id"] == tid
        assert task["status"]["state"] == "submitted"
        read = str(session.statements[0].compile(dialect=postgresql.dialect()))
        assert read.rstrip().endswith("FOR UPDATE")
        (stmt,) = session.writes
        assert isinstance(stmt, Update)
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        assert "tasks.state NOT IN" in sql
        terminal = [v for v in _params(stmt).values() if isinstance(v, list)]
        assert list(app_settings.agent.terminal_states) in terminal

    @pytest.mark.asyncio
    async def test_terminal_task_refused_before_update(self):
        ctx, tid = uuid4(), uuid4()
        storage, session = _storage([[_row(tid, ctx, "did:a", "completed")]])

        with pytest.raises(ValueError, match="terminal state 'completed'"):
            await storage.submit_task(ctx, _message(tid, ctx), caller_did="did:a")

        assert session.writes == []

    @pytest.mark.asyncio
    async def test_task_finished_meanwhile_raises_terminal_error(self):
        """The row read says input-required, but the guarded UPDATE matches
        nothing because the task became terminal in between: re-read the
        state and refuse with the terminal-state error."""
        ctx, tid = uuid4(), uuid4()
        storage, session = _storage([[_row(tid, ctx, "did:a")], [], ["completed"]])

        with pytest.raises(ValueError, match="terminal state 'completed'"):
            await storage.submit_task(ctx, _message(tid, ctx), caller_did="did:a")

        assert len(session.statements) == 3
        assert isinstance(session.statements[1], Update)
        assert not isinstance(session.statements[2], (Insert, Update))


class TestSubmitTaskReferences:
    """Existing referenced tasks must belong to the caller."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "ref_owner,caller",
        [("did:a", "did:b"), (None, "did:a"), ("did:a", None)],
    )
    async def test_other_owner_refused_without_any_write(self, ref_owner, caller):
        ctx, tid, ref = uuid4(), uuid4(), uuid4()
        storage, session = _storage([[], [SimpleNamespace(owner_did=ref_owner)]])

        with pytest.raises(OwnershipError) as exc:
            await storage.submit_task(
                ctx, _message(tid, ctx, [str(ref)]), caller_did=caller
            )

        assert str(ref) not in str(exc.value)
        assert session.writes == []

    @pytest.mark.asyncio
    async def test_reference_refused_on_continuation_too(self):
        ctx, tid, ref = uuid4(), uuid4(), uuid4()
        storage, session = _storage(
            [[_row(tid, ctx, "did:b")], [SimpleNamespace(owner_did="did:a")]]
        )

        with pytest.raises(OwnershipError):
            await storage.submit_task(
                ctx, _message(tid, ctx, [ref]), caller_did="did:b"
            )

        assert session.writes == []

    @pytest.mark.asyncio
    async def test_same_owner_or_unknown_ids_accepted_and_deduplicated(self):
        ctx, tid, ref, unknown = uuid4(), uuid4(), uuid4(), uuid4()
        created = _row(tid, ctx, "did:a", state="submitted")
        storage, session = _storage(
            [
                [],  # no existing task
                [SimpleNamespace(owner_did="did:a")],  # only `ref` exists
                [],  # context insert
                ["did:a"],  # context owner
                [created],  # task insert
            ]
        )

        task = await storage.submit_task(
            ctx,
            _message(tid, ctx, [str(ref), unknown, ref]),
            caller_did="did:a",
        )

        assert task["id"] == tid
        ref_query = session.statements[1]
        id_lists = [v for v in _params(ref_query).values() if isinstance(v, list)]
        assert id_lists == [[ref, unknown]]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad", ["not-a-uuid", 12345])
    async def test_over_limit_counted_before_entries_are_parsed(self, bad):
        ctx, tid = uuid4(), uuid4()
        storage, session = _storage([])
        refs: list[Any] = [str(uuid4()) for _ in range(MAX_REFERENCE_TASK_IDS)]
        message = _message(tid, ctx, refs + [bad])

        with pytest.raises(ReferenceLimitError):
            await storage.submit_task(ctx, message)

        assert session.statements == []
        # Entries were not converted to UUIDs before the refusal.
        assert all(isinstance(r, str) for r in message["reference_task_ids"][:-1])

    @pytest.mark.asyncio
    async def test_over_limit_refused_before_any_query(self):
        ctx, tid = uuid4(), uuid4()
        storage, session = _storage([])

        with pytest.raises(ReferenceLimitError):
            await storage.submit_task(
                ctx,
                _message(
                    tid, ctx, [uuid4() for _ in range(MAX_REFERENCE_TASK_IDS + 1)]
                ),
            )

        assert session.statements == []
