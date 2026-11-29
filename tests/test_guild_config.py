"""Unit tests for modules.guild_config.storage (mocked pool)."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from modules.guild_config import storage


class _FakeCtx:
    def __init__(self, value=None) -> None:
        self._value = value

    async def __aenter__(self):
        return self._value

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


def _fake_pool(conn) -> MagicMock:
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=_FakeCtx(conn))
    conn.transaction = MagicMock(return_value=_FakeCtx())
    return pool


def _conn(*, already_imported: bool) -> MagicMock:
    conn = MagicMock()
    conn.fetchrow = AsyncMock(return_value={"legacy_config_imported": already_imported})
    conn.execute = AsyncMock()
    conn.executemany = AsyncMock()
    return conn


@pytest.mark.asyncio
async def test_import_legacy_config_needs_a_home_server() -> None:
    conn = _conn(already_imported=False)
    assert await storage.import_legacy_config(_fake_pool(conn), 0, mod_log_channel_id=11) is False
    conn.fetchrow.assert_not_awaited()


@pytest.mark.asyncio
async def test_set_channel_only_accepts_known_columns() -> None:
    conn = MagicMock()
    conn.execute = AsyncMock()
    pool = _fake_pool(conn)

    await storage.set_channel(pool, 7, "mod_log_channel_id", 99)
    sql, *args = conn.execute.await_args.args
    assert "mod_log_channel_id" in sql and args == [7, 99]

    # The column name is interpolated into SQL, so anything else is refused.
    with pytest.raises(ValueError):
        await storage.set_channel(pool, 7, "guild_id; DROP TABLE users", 1)
    with pytest.raises(ValueError):
        await storage.set_ping_role(pool, 7, "tiktok", 1)
