"""Small helpers shared by test files (fixtures live in conftest.py)."""
from __future__ import annotations

from unittest.mock import MagicMock


class FakePoolAcquireCtx:
    """Stands in for `pool.acquire()`: an async context manager yielding `conn`."""

    def __init__(self, conn) -> None:
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


def fake_pool(conn) -> MagicMock:
    """A mock `asyncpg.Pool` whose `acquire()` hands out `conn` (usually a MagicMock
    with `fetch`/`fetchrow`/`execute` set to AsyncMocks)."""
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=FakePoolAcquireCtx(conn))
    return pool
