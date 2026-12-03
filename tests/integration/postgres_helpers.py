"""Lifecycle for a throwaway DID-scoped PostgresStorage in integration tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

from sqlalchemy import text

from bindu.server.storage.postgres_storage import PostgresStorage


@asynccontextmanager
async def did_schema_storage(
    database_url: str, did_prefix: str
) -> AsyncIterator[PostgresStorage]:
    """Yield a connected PostgresStorage on a fresh DID schema.

    Cleanup is entered before ``connect()``, so a schema created by a
    connect that then fails is still dropped, and ``close()`` runs even if
    the drop fails.
    """
    storage = PostgresStorage(
        database_url=database_url, did=f"did:bindu:{did_prefix}-{uuid4().hex}"
    )
    try:
        await storage.connect()
        yield storage
    finally:
        try:
            if storage._engine is not None:
                async with storage._engine.begin() as conn:
                    await conn.execute(
                        text(f'DROP SCHEMA IF EXISTS "{storage.schema_name}" CASCADE')
                    )
        finally:
            await storage.close()
