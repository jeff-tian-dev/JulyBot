"""Ticket storage against a real Postgres, for both ticket systems.

The interesting behaviour is concurrency — the partial unique index and the
config-row lock — which a mocked pool can't show at all.
"""
from __future__ import annotations

import asyncio

import asyncpg
import pytest

from database.models import create_tables
from modules.tickets import storage
from modules.tickets.systems import EVENT_TICKETS, TICKETS
from tests.db import HOME_GUILD_ID

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

GUILD = 1
OTHER_GUILD = 2
ADMIN = 555

both_systems = pytest.mark.parametrize("system", [TICKETS, EVENT_TICKETS], ids=["tickets", "events"])


async def _setup(pool, system, guild_id=GUILD):
    await storage.set_locations(
        pool, guild_id, panel_channel_id=10, category_id=20, log_channel_id=30, system=system
    )
    return await storage.create_type(
        pool, guild_id, name="Support", emoji=None, title=None, body=None, created_by=ADMIN, system=system
    )


async def _open(pool, system, ticket_type, opener_id, guild_id=GUILD):
    return await storage.create_ticket(
        pool, guild_id, type_id=ticket_type["id"], type_name="Support", opener_id=opener_id, system=system
    )


@both_systems
async def test_simultaneous_opens_get_distinct_numbers_from_1000(db_pool, system) -> None:
    ticket_type = await _setup(db_pool, system)

    tickets = await asyncio.gather(*(_open(db_pool, system, ticket_type, opener) for opener in range(10)))

    assert sorted(t["number"] for t in tickets) == list(range(1000, 1010))


@both_systems
async def test_simultaneous_presses_by_one_member_open_one_ticket(db_pool, system) -> None:
    ticket_type = await _setup(db_pool, system)

    results = await asyncio.gather(*(_open(db_pool, system, ticket_type, 42) for _ in range(6)))

    assert sum(r is not None for r in results) == 1
    assert (await storage.get_open_ticket(db_pool, GUILD, 42, ticket_type["id"], system=system))["number"] == 1000


@both_systems
async def test_a_closed_ticket_frees_the_slot_and_numbers_keep_counting(db_pool, system) -> None:
    ticket_type = await _setup(db_pool, system)
    first = await _open(db_pool, system, ticket_type, 42)

    assert await storage.claim_close(db_pool, first["id"], ADMIN, system=system) is not None
    assert await storage.claim_close(db_pool, first["id"], ADMIN, system=system) is None  # only once

    second = await _open(db_pool, system, ticket_type, 42)
    assert second["number"] == 1001


@both_systems
async def test_a_failed_open_gives_its_number_back(db_pool, system) -> None:
    ticket_type = await _setup(db_pool, system)
    failed = await _open(db_pool, system, ticket_type, 42)

    await storage.delete_ticket(db_pool, failed["id"], system=system)

    assert (await _open(db_pool, system, ticket_type, 43))["number"] == 1000


async def test_each_server_and_each_system_numbers_on_its_own(db_pool) -> None:
    regular = await _setup(db_pool, TICKETS)
    event = await _setup(db_pool, EVENT_TICKETS)
    elsewhere = await _setup(db_pool, TICKETS, guild_id=OTHER_GUILD)

    await _open(db_pool, TICKETS, regular, 1)
    await _open(db_pool, TICKETS, regular, 2)

    assert (await _open(db_pool, EVENT_TICKETS, event, 1))["number"] == 1000
    assert (await _open(db_pool, TICKETS, elsewhere, 1, guild_id=OTHER_GUILD))["number"] == 1000
    assert await storage.count_open(db_pool, GUILD, system=TICKETS) == 2
    assert await storage.count_open(db_pool, GUILD, system=EVENT_TICKETS) == 1


@both_systems
async def test_removing_a_type_is_a_soft_delete_scoped_to_the_server(db_pool, system) -> None:
    ticket_type = await _setup(db_pool, system)
    ticket = await _open(db_pool, system, ticket_type, 42)

    assert await storage.remove_type(db_pool, OTHER_GUILD, ticket_type["id"], system=system) is False
    assert await storage.remove_type(db_pool, GUILD, ticket_type["id"], system=system) is True

    assert await storage.list_types(db_pool, GUILD, system=system) == []
    assert (await storage.get_ticket(db_pool, ticket["id"], system=system))["type_id"] == ticket_type["id"]
    # The name is free again for a new type.
    await storage.create_type(db_pool, GUILD, name="Support", emoji=None, title=None, body=None, created_by=ADMIN, system=system)


async def _restart_with_a_reader_on(db_pool, db_uri, tables) -> None:
    """Run create_tables while another session holds a read lock on `tables`.
    A migration that ALTERs one of them fails with LockNotAvailableError after 0.5s
    rather than waiting forever."""
    async with db_pool.acquire() as reader:
        async with reader.transaction():
            for table in tables:
                await reader.execute(f"SELECT 1 FROM {table} LIMIT 1")  # holds ACCESS SHARE until commit
            impatient = await asyncpg.create_pool(
                db_uri, min_size=1, max_size=1, statement_cache_size=0, server_settings={"lock_timeout": "500"}
            )
            try:
                await create_tables(impatient, HOME_GUILD_ID)
            finally:
                await impatient.close()


async def test_the_lock_check_catches_an_alter(db_pool, db_uri) -> None:
    """guild_settings still has unguarded startup ALTERs, so this proves the check bites."""
    with pytest.raises(asyncpg.LockNotAvailableError):
        await _restart_with_a_reader_on(db_pool, db_uri, ["guild_settings"])


async def test_a_restart_never_waits_for_a_reader_of_the_ticket_or_welcome_tables(db_pool, db_uri) -> None:
    """A startup ALTER on a table someone is reading waits behind them; on
    2026-10-29 a stuck reader turned that into a hung restart. These tables'
    migrations are guarded so that, once applied, startup takes no table lock."""
    tables = [
        t
        for system in (TICKETS, EVENT_TICKETS)
        for t in (system.config_table, system.types_table, system.staff_table, system.tickets_table, system.buttons_table)
    ] + ["welcome_config", "legends_purchases", "purchase_alert_config"]

    await _restart_with_a_reader_on(db_pool, db_uri, tables)
