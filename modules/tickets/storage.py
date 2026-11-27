"""Ticket storage: raw asyncpg reads/writes on a ticket system's tables.

Every function takes `system` (default TICKETS); its table names come from
modules/tickets/systems.py constants, never from input.

Pool-first and Discord-free, so it stays testable with a mocked pool. See the
table comments in database/models.py for why each table is shaped the way it is.

Every id a button or command hands in is global, so callers must compare the
returned row's `guild_id` with the server the click came from (the service
layer does) — the same rule the purchase commands follow.
"""
from __future__ import annotations

import logging

import asyncpg

from modules.tickets.systems import TICKETS, TicketSystem

logger = logging.getLogger(__name__)

# A server's first ticket is #1000, then 1001, 1002, ...
FIRST_TICKET_NUMBER = 1000


class DuplicateTypeError(ValueError):
    """A live ticket type in this server already has that name."""


class DuplicateButtonError(ValueError):
    """An info button in this server already has that label."""


def _dict(row) -> dict | None:
    return dict(row) if row is not None else None


# --- config -------------------------------------------------------------------

async def get_config(pool: asyncpg.Pool, guild_id: int, *, system: TicketSystem = TICKETS) -> dict | None:
    """A server's ticket settings, or None if /ticket setup was never run."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(f"SELECT * FROM {system.config_table} WHERE guild_id = $1;", guild_id)
    return _dict(row)


async def set_locations(
    pool: asyncpg.Pool,
    guild_id: int,
    *,
    panel_channel_id: int,
    category_id: int,
    log_channel_id: int,
    system: TicketSystem = TICKETS,
) -> dict:
    """Save the panel channel, tickets category and log channel.

    Moving the panel to another channel forgets the old panel message: a
    message can't be moved, so the next publish posts a new one there.
    """
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"""
            INSERT INTO {system.config_table} (guild_id, panel_channel_id, category_id, log_channel_id, updated_at)
            VALUES ($1, $2, $3, $4, NOW())
            ON CONFLICT (guild_id) DO UPDATE
                SET panel_message_id = CASE
                        WHEN {system.config_table}.panel_channel_id IS DISTINCT FROM EXCLUDED.panel_channel_id
                        THEN NULL ELSE {system.config_table}.panel_message_id END,
                    panel_channel_id = EXCLUDED.panel_channel_id,
                    category_id = EXCLUDED.category_id,
                    log_channel_id = EXCLUDED.log_channel_id,
                    updated_at = NOW()
            RETURNING *;
            """,
            guild_id,
            panel_channel_id,
            category_id,
            log_channel_id,
        )
    logger.info(
        "Ticket locations for guild=%s: panel=%s category=%s log=%s",
        guild_id, panel_channel_id, category_id, log_channel_id,
    )
    return dict(row)


async def set_panel_content(
    pool: asyncpg.Pool,
    guild_id: int,
    *,
    title: str | None,
    body: str | None,
    image: str | None,
    thumbnail: str | None,
    system: TicketSystem = TICKETS,
) -> None:
    """Overwrite what the panel says. Every value is the final one."""
    async with pool.acquire() as conn:
        await conn.execute(
            f"""
            UPDATE {system.config_table}
            SET panel_title = $2, panel_body = $3, panel_image = $4, panel_thumbnail = $5,
                updated_at = NOW()
            WHERE guild_id = $1;
            """,
            guild_id,
            title,
            body,
            image,
            thumbnail,
        )


async def set_panel_message(pool: asyncpg.Pool, guild_id: int, message_id: int | None, *, system: TicketSystem = TICKETS) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            f"UPDATE {system.config_table} SET panel_message_id = $2, updated_at = NOW() WHERE guild_id = $1;",
            guild_id,
            message_id,
        )


# --- ticket types -------------------------------------------------------------

async def list_types(pool: asyncpg.Pool, guild_id: int, *, system: TicketSystem = TICKETS) -> list[dict]:
    """A server's live ticket types, oldest first (the panel's button order)."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT * FROM {system.types_table} WHERE guild_id = $1 AND removed_at IS NULL ORDER BY id;",
            guild_id,
        )
    return [dict(r) for r in rows]


async def get_type(pool: asyncpg.Pool, type_id: int, *, system: TicketSystem = TICKETS) -> dict | None:
    """One ticket type by id, INCLUDING removed ones (check `removed_at`)."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(f"SELECT * FROM {system.types_table} WHERE id = $1;", type_id)
    return _dict(row)


async def get_type_by_name(pool: asyncpg.Pool, guild_id: int, name: str, *, system: TicketSystem = TICKETS) -> dict | None:
    """A live ticket type of this server by name, case-insensitively."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"""
            SELECT * FROM {system.types_table}
            WHERE guild_id = $1 AND lower(name) = lower($2) AND removed_at IS NULL;
            """,
            guild_id,
            name,
        )
    return _dict(row)


async def create_type(
    pool: asyncpg.Pool,
    guild_id: int,
    *,
    name: str,
    emoji: str | None,
    title: str | None,
    body: str | None,
    created_by: int,
    system: TicketSystem = TICKETS,
) -> dict:
    """Add a ticket type. Raises DuplicateTypeError if the name is taken."""
    async with pool.acquire() as conn:
        try:
            row = await conn.fetchrow(
                f"""
                INSERT INTO {system.types_table} (guild_id, name, emoji, title, body, created_by)
                VALUES ($1, $2, $3, $4, $5, $6)
                RETURNING *;
                """,
                guild_id,
                name,
                emoji,
                title,
                body,
                created_by,
            )
        except asyncpg.UniqueViolationError as exc:
            raise DuplicateTypeError(name) from exc
    logger.info("Created ticket type id=%s %r in guild=%s", row["id"], name, guild_id)
    return dict(row)


async def update_type(
    pool: asyncpg.Pool,
    type_id: int,
    *,
    name: str,
    emoji: str | None,
    title: str | None,
    body: str | None,
    image: str | None,
    thumbnail: str | None,
    system: TicketSystem = TICKETS,
) -> dict | None:
    """Overwrite a live ticket type. Every value is the final one.

    Raises DuplicateTypeError if the new name belongs to another live type.
    """
    async with pool.acquire() as conn:
        try:
            row = await conn.fetchrow(
                f"""
                UPDATE {system.types_table}
                SET name = $2, emoji = $3, title = $4, body = $5, image = $6, thumbnail = $7
                WHERE id = $1 AND removed_at IS NULL
                RETURNING *;
                """,
                type_id,
                name,
                emoji,
                title,
                body,
                image,
                thumbnail,
            )
        except asyncpg.UniqueViolationError as exc:
            raise DuplicateTypeError(name) from exc
    return _dict(row)


async def remove_type(pool: asyncpg.Pool, guild_id: int, type_id: int, *, system: TicketSystem = TICKETS) -> bool:
    """Soft-delete a ticket type. True if it was live in this server."""
    async with pool.acquire() as conn:
        result = await conn.execute(
            f"""
            UPDATE {system.types_table} SET removed_at = NOW()
            WHERE id = $1 AND guild_id = $2 AND removed_at IS NULL;
            """,
            type_id,
            guild_id,
        )
    removed = result.endswith(" 1")
    if removed:
        logger.info("Removed ticket type id=%s from guild=%s", type_id, guild_id)
    return removed


# --- staff roles --------------------------------------------------------------

async def add_staff_role(pool: asyncpg.Pool, guild_id: int, role_id: int, added_by: int | None, *, system: TicketSystem = TICKETS) -> bool:
    """True if added, False if it was already a staff role."""
    async with pool.acquire() as conn:
        result = await conn.execute(
            f"""
            INSERT INTO {system.staff_table} (guild_id, role_id, added_by)
            VALUES ($1, $2, $3)
            ON CONFLICT (guild_id, role_id) DO NOTHING;
            """,
            guild_id,
            role_id,
            added_by,
        )
    return result.endswith(" 1")


async def remove_staff_role(pool: asyncpg.Pool, guild_id: int, role_id: int, *, system: TicketSystem = TICKETS) -> bool:
    async with pool.acquire() as conn:
        result = await conn.execute(
            f"DELETE FROM {system.staff_table} WHERE guild_id = $1 AND role_id = $2;", guild_id, role_id
        )
    return result.endswith(" 1")


async def list_staff_roles(pool: asyncpg.Pool, guild_id: int, *, system: TicketSystem = TICKETS) -> list[int]:
    """A server's ticket staff role ids, oldest first."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT role_id FROM {system.staff_table} WHERE guild_id = $1 ORDER BY added_at, role_id;",
            guild_id,
        )
    return [r["role_id"] for r in rows]


# --- tickets ------------------------------------------------------------------

async def create_ticket(
    pool: asyncpg.Pool, guild_id: int, *, type_id: int, type_name: str, opener_id: int,
    system: TicketSystem = TICKETS,
) -> dict | None:
    """Claim a new open ticket, or None if this member already has one of this type.

    The partial unique index decides, so two simultaneous clicks can't both win.

    The ticket also gets the server's next ticket number, from FIRST_TICKET_NUMBER
    up. Locking the server's ticket_config row makes simultaneous opens take
    turns, so two members can't be handed the same number. A ticket whose open
    fails is deleted, so its number is reused rather than leaving a gap.
    """
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                f"SELECT 1 FROM {system.config_table} WHERE guild_id = $1 FOR UPDATE;", guild_id
            )
            row = await conn.fetchrow(
                f"""
                INSERT INTO {system.tickets_table} (guild_id, type_id, type_name, opener_id, number)
                VALUES (
                    $1, $2, $3, $4,
                    (SELECT COALESCE(MAX(number) + 1, $5) FROM {system.tickets_table} WHERE guild_id = $1)
                )
                ON CONFLICT (guild_id, opener_id, type_id) WHERE closed_at IS NULL DO NOTHING
                RETURNING *;
                """,
                guild_id,
                type_id,
                type_name,
                opener_id,
                FIRST_TICKET_NUMBER,
            )
    return _dict(row)


async def get_open_ticket(
    pool: asyncpg.Pool, guild_id: int, opener_id: int, type_id: int,
    *,
    system: TicketSystem = TICKETS,
) -> dict | None:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"""
            SELECT * FROM {system.tickets_table}
            WHERE guild_id = $1 AND opener_id = $2 AND type_id = $3 AND closed_at IS NULL;
            """,
            guild_id,
            opener_id,
            type_id,
        )
    return _dict(row)


async def get_ticket(pool: asyncpg.Pool, ticket_id: int, *, system: TicketSystem = TICKETS) -> dict | None:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(f"SELECT * FROM {system.tickets_table} WHERE id = $1;", ticket_id)
    return _dict(row)


async def attach_channel(pool: asyncpg.Pool, ticket_id: int, channel_id: int, *, system: TicketSystem = TICKETS) -> None:
    async with pool.acquire() as conn:
        await conn.execute(f"UPDATE {system.tickets_table} SET channel_id = $2 WHERE id = $1;", ticket_id, channel_id)


async def delete_ticket(pool: asyncpg.Pool, ticket_id: int, *, system: TicketSystem = TICKETS) -> None:
    """Roll back a ticket whose channel could never be created."""
    async with pool.acquire() as conn:
        await conn.execute(f"DELETE FROM {system.tickets_table} WHERE id = $1;", ticket_id)


async def claim_close(pool: asyncpg.Pool, ticket_id: int, closed_by: int | None, *, system: TicketSystem = TICKETS) -> dict | None:
    """Mark a ticket closed. Returns the row only for the caller that closed it.

    One atomic UPDATE, so two people pressing Close at once can't both go on to
    post a transcript and delete the channel.
    """
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"""
            UPDATE {system.tickets_table} SET closed_at = NOW(), closed_by = $2
            WHERE id = $1 AND closed_at IS NULL
            RETURNING *;
            """,
            ticket_id,
            closed_by,
        )
    return _dict(row)


async def reopen(pool: asyncpg.Pool, ticket_id: int, *, system: TicketSystem = TICKETS) -> None:
    """Undo claim_close when the transcript couldn't be saved."""
    async with pool.acquire() as conn:
        await conn.execute(
            f"UPDATE {system.tickets_table} SET closed_at = NULL, closed_by = NULL WHERE id = $1;", ticket_id
        )


async def close_by_channel(pool: asyncpg.Pool, channel_id: int, *, system: TicketSystem = TICKETS) -> dict | None:
    """Close the open ticket living in a channel that was just deleted, if any."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"""
            UPDATE {system.tickets_table} SET closed_at = NOW()
            WHERE channel_id = $1 AND closed_at IS NULL
            RETURNING *;
            """,
            channel_id,
        )
    return _dict(row)


async def count_open(pool: asyncpg.Pool, guild_id: int, *, system: TicketSystem = TICKETS) -> int:
    async with pool.acquire() as conn:
        return await conn.fetchval(
            f"SELECT COUNT(*) FROM {system.tickets_table} WHERE guild_id = $1 AND closed_at IS NULL;", guild_id
        )


# --- info buttons -------------------------------------------------------------

async def list_buttons(pool: asyncpg.Pool, guild_id: int, *, system: TicketSystem = TICKETS) -> list[dict]:
    """A server's info buttons, oldest first (they follow the ticket types on the panel)."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT * FROM {system.buttons_table} WHERE guild_id = $1 ORDER BY id;", guild_id
        )
    return [dict(r) for r in rows]


async def get_button(pool: asyncpg.Pool, button_id: int, *, system: TicketSystem = TICKETS) -> dict | None:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(f"SELECT * FROM {system.buttons_table} WHERE id = $1;", button_id)
    return _dict(row)


async def get_button_by_label(
    pool: asyncpg.Pool, guild_id: int, label: str, *, system: TicketSystem = TICKETS
) -> dict | None:
    """An info button of this server by label, case-insensitively."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"SELECT * FROM {system.buttons_table} WHERE guild_id = $1 AND lower(label) = lower($2);",
            guild_id,
            label,
        )
    return _dict(row)


async def create_button(
    pool: asyncpg.Pool,
    guild_id: int,
    *,
    label: str,
    emoji: str | None,
    title: str | None,
    body: str | None,
    created_by: int,
    system: TicketSystem = TICKETS,
) -> dict:
    """Add an info button. Raises DuplicateButtonError if the label is taken."""
    async with pool.acquire() as conn:
        try:
            row = await conn.fetchrow(
                f"""
                INSERT INTO {system.buttons_table} (guild_id, label, emoji, title, body, created_by)
                VALUES ($1, $2, $3, $4, $5, $6)
                RETURNING *;
                """,
                guild_id,
                label,
                emoji,
                title,
                body,
                created_by,
            )
        except asyncpg.UniqueViolationError as exc:
            raise DuplicateButtonError(label) from exc
    logger.info("Created %s info button id=%s %r in guild=%s", system.noun, row["id"], label, guild_id)
    return dict(row)


async def update_button(
    pool: asyncpg.Pool,
    button_id: int,
    *,
    label: str,
    emoji: str | None,
    title: str | None,
    body: str | None,
    system: TicketSystem = TICKETS,
) -> dict | None:
    """Overwrite an info button. Every value is the final one. None if it's gone.

    Raises DuplicateButtonError if the new label belongs to another button.
    """
    async with pool.acquire() as conn:
        try:
            row = await conn.fetchrow(
                f"""
                UPDATE {system.buttons_table}
                SET label = $2, emoji = $3, title = $4, body = $5
                WHERE id = $1
                RETURNING *;
                """,
                button_id,
                label,
                emoji,
                title,
                body,
            )
        except asyncpg.UniqueViolationError as exc:
            raise DuplicateButtonError(label) from exc
    return _dict(row)


async def remove_button(
    pool: asyncpg.Pool, guild_id: int, button_id: int, *, system: TicketSystem = TICKETS
) -> bool:
    """Delete an info button. True if it existed in this server."""
    async with pool.acquire() as conn:
        result = await conn.execute(
            f"DELETE FROM {system.buttons_table} WHERE id = $1 AND guild_id = $2;",
            button_id,
            guild_id,
        )
    return result.endswith(" 1")
