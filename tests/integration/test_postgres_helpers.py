"""did_schema_storage cleans up after a failed connect or a failed drop.

Runs without a database: connect() and close() are replaced by fakes.
"""

from __future__ import annotations

import pytest

from bindu.server.storage.postgres_storage import PostgresStorage
from tests.integration.postgres_helpers import did_schema_storage


class _Engine:
    def __init__(self, fail_drop: bool):
        self.fail_drop = fail_drop
        self.statements: list[str] = []

    def begin(self):
        engine = self

        class _Conn:
            async def execute(self, stmt):
                engine.statements.append(str(stmt))
                if engine.fail_drop:
                    raise RuntimeError("drop failed")

        class _Begin:
            async def __aenter__(self):
                return _Conn()

            async def __aexit__(self, *exc):
                return False

        return _Begin()


@pytest.fixture
def fake_lifecycle(monkeypatch):
    state: dict = {"closed": 0, "engine": None}

    def install(*, fail_connect: bool, fail_drop: bool):
        engine = _Engine(fail_drop)
        state["engine"] = engine

        async def connect(self):
            # Like a real connect that created the schema, then failed.
            self._engine = engine
            if fail_connect:
                raise ConnectionError("connect failed after schema creation")

        async def close(self):
            state["closed"] += 1
            self._engine = None

        monkeypatch.setattr(PostgresStorage, "connect", connect)
        monkeypatch.setattr(PostgresStorage, "close", close)
        return state

    return install


@pytest.mark.asyncio
async def test_failed_connect_still_drops_schema_and_closes(fake_lifecycle):
    state = fake_lifecycle(fail_connect=True, fail_drop=False)

    with pytest.raises(ConnectionError):
        async with did_schema_storage("postgresql://u@localhost/x", "t"):
            pytest.fail("body must not run when connect fails")

    (drop,) = state["engine"].statements
    assert drop.startswith("DROP SCHEMA IF EXISTS")
    assert state["closed"] == 1


@pytest.mark.asyncio
async def test_failed_drop_still_closes(fake_lifecycle):
    state = fake_lifecycle(fail_connect=False, fail_drop=True)

    with pytest.raises(RuntimeError, match="drop failed"):
        async with did_schema_storage("postgresql://u@localhost/x", "t") as storage:
            assert storage.schema_name

    assert state["closed"] == 1
