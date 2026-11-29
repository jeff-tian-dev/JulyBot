"""Raw asyncpg access to `welcome_config` (one row per server).

A row is created by whichever /welcome command runs first; every setter is an
upsert that touches only its own columns, so setting the channel never wipes
the message and vice versa.
"""
from __future__ import annotations

import asyncpg

from modules.guild_config import modes

# Column names are interpolated into SQL by _upsert, so they only ever come
# from these call sites, never from user input.
_CHANNEL = ("channel_id",)
_MODE = ("mode", "enabled")
_CONTENT = ("title", "body", "image")


async def get_config(pool: asyncpg.Pool, guild_id: int) -> dict | None:
    """The server's welcome settings, or None if /welcome was never used there."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM welcome_config WHERE guild_id = $1;", guild_id)
    return dict(row) if row else None


async def _upsert(pool: asyncpg.Pool, guild_id: int, columns: tuple[str, ...], values: list) -> None:
    placeholders = ", ".join(f"${i}" for i in range(2, len(columns) + 2))
    updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in columns)
    async with pool.acquire() as conn:
        await conn.execute(
            f"""
            INSERT INTO welcome_config (guild_id, {', '.join(columns)}, updated_at)
            VALUES ($1, {placeholders}, NOW())
            ON CONFLICT (guild_id) DO UPDATE SET {updates}, updated_at = NOW();
            """,
            guild_id,
            *values,
        )


async def set_channel(pool: asyncpg.Pool, guild_id: int, channel_id: int | None) -> None:
    await _upsert(pool, guild_id, _CHANNEL, [channel_id])


async def set_mode(pool: asyncpg.Pool, guild_id: int, mode: str) -> None:
    """Set on / testing / off. `enabled` is kept in step for rows read without a mode."""
    if mode not in modes.MODES:
        raise ValueError(f"Unknown mode {mode!r}")
    await _upsert(pool, guild_id, _MODE, [mode, mode != modes.OFF])


async def set_content(
    pool: asyncpg.Pool, guild_id: int, *, title: str | None, body: str | None, image: str | None
) -> None:
    """Overwrite the message. Every value is the final one (None clears it)."""
    await _upsert(pool, guild_id, _CONTENT, [title, body, image])
