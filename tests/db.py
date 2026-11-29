"""A real, throwaway Postgres for tests that exercise SQL.

The rest of the suite mocks the pool, which proves a query was *sent* but not
that it works: a mock accepts any SQL, and constraints, partial unique indexes,
`ON CONFLICT` and row locks don't exist in it. Tests that need those use the
`db_pool` fixture and the `db` marker.

How it works: one Postgres (pgserver, Postgres 16 + pgvector, same major as
Supabase) starts per test session. `create_tables` runs once into a template
database, and every test gets a fresh copy of it (`CREATE DATABASE … TEMPLATE`),
so tests never see each other's rows. Startup is ~1-2s, a copy ~50ms.

pgserver is a dev-only dependency (`requirements-dev.txt`). Without it the `db`
tests skip rather than fail.
"""
from __future__ import annotations

import asyncio
import itertools

import asyncpg
import pytest
import pytest_asyncio

TEMPLATE_DB = "blossom_template"
HOME_GUILD_ID = 1  # create_tables assigns pre-multi-server rows to this guild

_db_counter = itertools.count()


def _uri(base_uri: str, database: str) -> str:
    # pgserver URIs look like postgresql://postgres:@/postgres?host=/tmp/xyz
    head, _, query = base_uri.partition("?")
    return f"{head.rsplit('/', 1)[0]}/{database}?{query}"


async def make_pool(uri: str) -> asyncpg.Pool:
    """A pool configured like production's (`database.connection.get_pool`)."""
    import database.connection  # noqa: F401  (installs the acquire-timeout wrapper)

    return await asyncpg.create_pool(uri, min_size=1, max_size=4, statement_cache_size=0)


async def _build_template(base_uri: str) -> None:
    from database.models import create_tables

    admin = await asyncpg.connect(base_uri)
    try:
        await admin.execute(f"CREATE DATABASE {TEMPLATE_DB}")
    finally:
        await admin.close()
    pool = await make_pool(_uri(base_uri, TEMPLATE_DB))
    try:
        await create_tables(pool, HOME_GUILD_ID)
    finally:
        await pool.close()


@pytest.fixture(scope="session")
def pg_template(tmp_path_factory: pytest.TempPathFactory):
    """Start Postgres once and build the schema template. Yields the server's admin URI."""
    pgserver = pytest.importorskip("pgserver", reason="pgserver not installed (pip install -r requirements-dev.txt)")
    server = pgserver.get_server(str(tmp_path_factory.mktemp("pgdata")), cleanup_mode="delete")
    base_uri = server.get_uri()
    asyncio.run(_build_template(base_uri))
    yield base_uri
    server.cleanup()


@pytest_asyncio.fixture
async def db_uri(pg_template: str):
    """The URI of a fresh database with the full, current schema."""
    name = f"test_{next(_db_counter)}"
    admin = await asyncpg.connect(pg_template)
    try:
        await admin.execute(f"CREATE DATABASE {name} TEMPLATE {TEMPLATE_DB}")
    finally:
        await admin.close()
    try:
        yield _uri(pg_template, name)
    finally:
        admin = await asyncpg.connect(pg_template)
        try:
            await admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        finally:
            await admin.close()


@pytest_asyncio.fixture
async def db_pool(db_uri: str):
    """A pool on a fresh database with the full, current schema."""
    pool = await make_pool(db_uri)
    try:
        yield pool
    finally:
        await pool.close()
