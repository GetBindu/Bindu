"""DID-scoped PostgresStorage keeps its schema on every pooled connection.

Opt-in: set BINDU_TEST_POSTGRES_URL to a throwaway database. Each test uses
its own DID schema and drops it on teardown.
"""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text

from bindu.server.storage.postgres_storage import PostgresStorage

POSTGRES_TEST_URL = os.environ.get("BINDU_TEST_POSTGRES_URL")

pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL, reason="BINDU_TEST_POSTGRES_URL not set"
)


@pytest_asyncio.fixture
async def storage():
    store = PostgresStorage(
        database_url=POSTGRES_TEST_URL, did=f"did:bindu:pool-{uuid4().hex}"
    )
    await store.connect()
    try:
        yield store
    finally:
        assert store._engine is not None
        async with store._engine.begin() as conn:
            await conn.execute(
                text(f'DROP SCHEMA IF EXISTS "{store.schema_name}" CASCADE')
            )
        await store.close()


def _message(context_id, task_id):
    return {
        "message_id": uuid4(),
        "context_id": context_id,
        "task_id": task_id,
        "kind": "message",
        "role": "user",
        "parts": [{"kind": "text", "text": "hi"}],
    }


@pytest.mark.asyncio
async def test_concurrent_reads_across_pool_keep_schema(storage):
    """Read-only sessions end in a rollback when the pool resets the
    connection. Several rounds of concurrent reads, each using every pooled
    connection, must all still find the DID schema's tables."""
    ctx, tid = uuid4(), uuid4()
    await storage.submit_task(ctx, _message(ctx, tid))

    width = storage.pool_max
    for _ in range(4):
        tasks = await asyncio.gather(*(storage.load_task(tid) for _ in range(width)))
        assert all(t is not None and t["id"] == tid for t in tasks)
        missing = await asyncio.gather(
            *(storage.load_task(uuid4()) for _ in range(width))
        )
        assert missing == [None] * width

    engine = storage._engine
    assert engine is not None

    async def search_path():
        async with engine.connect() as conn:
            return (await conn.execute(text("SHOW search_path"))).scalar()

    paths = await asyncio.gather(*(search_path() for _ in range(width)))
    assert {p.strip('"') for p in paths} == {storage.schema_name}


@pytest.mark.asyncio
async def test_concurrent_writes_and_reads_across_pool(storage):
    async def submit_and_read():
        ctx, tid = uuid4(), uuid4()
        await storage.submit_task(ctx, _message(ctx, tid))
        loaded = await storage.load_task(tid)
        return loaded is not None and loaded["id"] == tid

    for _ in range(3):
        results = await asyncio.gather(
            *(submit_and_read() for _ in range(storage.pool_max))
        )
        assert all(results)
