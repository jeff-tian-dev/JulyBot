"""The real schema, built and re-applied against Postgres (see tests/db.py)."""
from __future__ import annotations

import pytest

from database.models import create_tables, drop_tables
from tests.db import HOME_GUILD_ID

pytestmark = [pytest.mark.db, pytest.mark.asyncio]


async def _tables(pool) -> set:
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    return {r["tablename"] for r in rows}


async def test_create_tables_can_run_again_on_an_existing_database(db_pool) -> None:
    # The template already ran it once; startup runs it on every boot.
    await create_tables(db_pool, HOME_GUILD_ID)
    await create_tables(db_pool, HOME_GUILD_ID)


async def test_drop_tables_knows_every_table(db_pool) -> None:
    """A table missing from ALL_TABLES survives drop_tables and breaks a reset."""
    assert await _tables(db_pool)

    await drop_tables(db_pool)

    assert await _tables(db_pool) == set()


async def _columns(pool, table: str) -> set:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT column_name, data_type, is_nullable FROM information_schema.columns WHERE table_name = $1",
            table,
        )
    return {tuple(r) for r in rows}


async def _foreign_keys(pool, table: str) -> set:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT confrelid::regclass::text FROM pg_constraint WHERE conrelid = $1::regclass AND contype = 'f'",
            table,
        )
    return {r[0] for r in rows}


@pytest.mark.parametrize("system_attr", ["config_table", "types_table", "staff_table", "tickets_table", "buttons_table"])
async def test_event_ticket_tables_match_their_ticket_twins(db_pool, system_attr) -> None:
    """The shared storage code reads and writes the same columns on both systems.
    A column added to one ticket table and not its event twin fails here."""
    from modules.tickets.systems import EVENT_TICKETS, TICKETS

    regular, event = getattr(TICKETS, system_attr), getattr(EVENT_TICKETS, system_attr)

    assert await _columns(db_pool, event) == await _columns(db_pool, regular)
    # References stay inside their own system.
    assert {t.replace("event_", "") for t in await _foreign_keys(db_pool, event)} == await _foreign_keys(db_pool, regular)
    assert not any(not t.startswith("event_") for t in await _foreign_keys(db_pool, event))


async def test_create_tables_rebuilds_from_nothing(db_pool) -> None:
    await drop_tables(db_pool)

    await create_tables(db_pool, HOME_GUILD_ID)

    assert {
        "tickets", "event_tickets", "welcome_config", "subscribers", "stripe_payment_links",
        "legends_purchases", "purchase_alert_config",
    } <= await _tables(db_pool)
