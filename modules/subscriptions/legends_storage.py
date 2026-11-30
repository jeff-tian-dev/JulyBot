"""Persistence for Legends subscription purchases and purchase-alert config.

Raw asyncpg, pool-first, no Stripe or Discord imports (see legends.py for the
logic and stripe_api.py for the calls).

**Every alert is claimed before it is sent** (`claim_*`), with an atomic UPDATE
that only one caller can win, and released (`release_*`) if the send fails. A
crash between claim and send loses that one alert rather than posting it twice
on every later poll — the same trade-off as the X/YouTube ping cooldown.
"""
from __future__ import annotations

from datetime import datetime

import asyncpg

from modules.subscriptions.storage import _db_time
from modules.subscriptions.stripe_api import TERMINAL_STATUSES

KIND_SUBSCRIBE = "subscribe"
KIND_UPGRADE = "upgrade"

TIER_L2 = "l2"
TIER_L1 = "l1"
# The UG server's only tier. Never upgraded and never matched by an upgrade.
TIER_UG = "ug"

# align_state values. NULL is never stored for a subscribe row.
ALIGN_PENDING = "pending"
ALIGN_DONE = "aligned"
# The cycle date had already passed when the bot got to it (it was down for
# longer than a week). Nothing is guessed; staff are told.
ALIGN_TOO_LATE = "too_late"
# The subscription was already canceled before it could be aligned.
ALIGN_NOT_NEEDED = "not_needed"

# upgrade_result values; NULL = not processed yet.
UPGRADE_SWITCHED = "switched"
UPGRADE_NO_MATCH = "no_match"
UPGRADE_AMBIGUOUS = "ambiguous"
UPGRADE_ALREADY_L1 = "already_l1"
UPGRADE_ERROR = "error"

# Subscription statuses still worth matching an upgrade or a duplicate against.
LIVE_STATUSES = ("active", "trialing", "past_due")


async def insert_purchase(
    pool: asyncpg.Pool,
    *,
    checkout_session_id: str,
    guild_id: int,
    kind: str,
    tier: str | None,
    stripe_subscription_id: str | None,
    customer_id: str | None,
    payer_name: str | None,
    email: str | None,
    discord_username: str | None,
    discord_username_norm: str | None,
    amount_cents: int | None,
    paid_at: datetime,
    status: str | None,
    current_period_end: datetime | None,
) -> asyncpg.Record | None:
    """Record a checkout the first time it's seen; None if it was already stored."""
    align_state = ALIGN_PENDING if kind == KIND_SUBSCRIBE else None
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            """
            INSERT INTO legends_purchases (
                checkout_session_id, guild_id, kind, tier, stripe_subscription_id,
                customer_id, payer_name, email, discord_username, discord_username_norm,
                amount_cents, paid_at, status, current_period_end, align_state
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15)
            ON CONFLICT DO NOTHING
            RETURNING *;
            """,
            checkout_session_id,
            guild_id,
            kind,
            tier,
            stripe_subscription_id,
            customer_id,
            payer_name,
            email,
            discord_username,
            discord_username_norm,
            amount_cents,
            _db_time(paid_at),
            status,
            _db_time(current_period_end),
            align_state,
        )


async def get_purchase(pool: asyncpg.Pool, checkout_session_id: str) -> asyncpg.Record | None:
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT * FROM legends_purchases WHERE checkout_session_id = $1;",
            checkout_session_id,
        )


async def list_pending_alignment(pool: asyncpg.Pool) -> list[asyncpg.Record]:
    async with pool.acquire() as conn:
        return await conn.fetch(
            """
            SELECT * FROM legends_purchases
            WHERE kind = $1 AND align_state = $2
            ORDER BY paid_at;
            """,
            KIND_SUBSCRIBE,
            ALIGN_PENDING,
        )


async def set_alignment(
    pool: asyncpg.Pool,
    checkout_session_id: str,
    *,
    state: str,
    cycle_target: datetime | None,
    error: str | None = None,
    status: str | None = None,
    current_period_end: datetime | None = None,
) -> None:
    """Store the outcome of an alignment attempt (a pending retry keeps its state)."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE legends_purchases
            SET align_state = $2,
                cycle_target = $3,
                align_error = $4,
                status = COALESCE($5, status),
                current_period_end = COALESCE($6, current_period_end),
                updated_at = NOW()
            WHERE checkout_session_id = $1;
            """,
            checkout_session_id,
            state,
            _db_time(cycle_target),
            error,
            status,
            _db_time(current_period_end),
        )


async def list_pending_upgrades(pool: asyncpg.Pool) -> list[asyncpg.Record]:
    async with pool.acquire() as conn:
        return await conn.fetch(
            """
            SELECT * FROM legends_purchases
            WHERE kind = $1 AND upgrade_result IS NULL
            ORDER BY paid_at;
            """,
            KIND_UPGRADE,
        )


async def find_live_subscriptions(
    pool: asyncpg.Pool,
    guild_id: int,
    *,
    username_norm: str | None,
    email: str | None,
) -> list[asyncpg.Record]:
    """Live Legends subscriptions matching a username or an email (either one).

    Used to find whose subscription an upgrade belongs to, and to flag a buyer
    who already has one (a likely double purchase). Matching on either key is
    deliberate: a typed username can have a typo, and buyers often use a
    different email the second time; requiring both would miss real matches.
    """
    if not username_norm and not email:
        return []
    async with pool.acquire() as conn:
        return await conn.fetch(
            """
            SELECT * FROM legends_purchases
            WHERE guild_id = $1
              AND kind = $2
              AND status = ANY($3::text[])
              AND (
                    ($4::text IS NOT NULL AND discord_username_norm = $4::text)
                 OR ($5::text IS NOT NULL AND lower(email) = lower($5::text))
              )
            ORDER BY paid_at;
            """,
            guild_id,
            KIND_SUBSCRIBE,
            list(LIVE_STATUSES),
            username_norm,
            email,
        )


async def set_upgrade_result(
    pool: asyncpg.Pool,
    checkout_session_id: str,
    result: str,
    *,
    subscription_id: str | None = None,
    error: str | None = None,
) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE legends_purchases
            SET upgrade_result = $2, stripe_subscription_id = $3, align_error = $4,
                updated_at = NOW()
            WHERE checkout_session_id = $1;
            """,
            checkout_session_id,
            result,
            subscription_id,
            error,
        )


async def set_tier(pool: asyncpg.Pool, subscription_id: str, tier: str) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE legends_purchases SET tier = $2, updated_at = NOW()
            WHERE stripe_subscription_id = $1 AND kind = $3;
            """,
            subscription_id,
            tier,
            KIND_SUBSCRIBE,
        )


async def list_unnotified(pool: asyncpg.Pool, *, since: datetime) -> list[asyncpg.Record]:
    """Purchases whose new-purchase alert hasn't gone out, paid after `since`.

    A subscribe row waits until its alignment has been tried (state no longer
    pending, or tried at least once — `align_error` set), so the alert can say
    when the next charge is. An upgrade waits until it has been processed.
    """
    async with pool.acquire() as conn:
        return await conn.fetch(
            """
            SELECT * FROM legends_purchases
            WHERE notified_at IS NULL
              AND paid_at >= $1
              AND (
                    (kind = $2 AND (align_state <> $3 OR align_error IS NOT NULL))
                 OR (kind = $4 AND upgrade_result IS NOT NULL)
              )
            ORDER BY paid_at;
            """,
            _db_time(since),
            KIND_SUBSCRIBE,
            ALIGN_PENDING,
            KIND_UPGRADE,
        )


async def claim_notification(pool: asyncpg.Pool, checkout_session_id: str) -> bool:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE legends_purchases SET notified_at = NOW()
            WHERE checkout_session_id = $1 AND notified_at IS NULL
            RETURNING checkout_session_id;
            """,
            checkout_session_id,
        )
    return row is not None


async def release_notification(pool: asyncpg.Pool, checkout_session_id: str) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE legends_purchases SET notified_at = NULL WHERE checkout_session_id = $1;",
            checkout_session_id,
        )


async def list_for_refresh(pool: asyncpg.Pool) -> list[asyncpg.Record]:
    """Subscriptions that can still change: anything not canceled or expired."""
    async with pool.acquire() as conn:
        return await conn.fetch(
            """
            SELECT * FROM legends_purchases
            WHERE kind = $1
              AND stripe_subscription_id IS NOT NULL
              AND (status IS NULL OR NOT (status = ANY($2::text[])))
            ORDER BY paid_at;
            """,
            KIND_SUBSCRIBE,
            list(TERMINAL_STATUSES),
        )


async def update_status(
    pool: asyncpg.Pool,
    subscription_id: str,
    *,
    status: str,
    cancel_at_period_end: bool,
    current_period_end: datetime | None,
) -> asyncpg.Record | None:
    """Store a subscription's live state; returns the updated row.

    A subscription back in good standing clears its lapse marker, and one whose
    cancellation was undone clears its cancel marker, so a LATER failure or
    cancellation alerts again instead of being suppressed by an old one.
    """
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            """
            UPDATE legends_purchases
            SET status = $2::text,
                cancel_at_period_end = $3::boolean,
                current_period_end = COALESCE($4, current_period_end),
                lapse_notified_status = CASE
                    WHEN $2::text IN ('active', 'trialing') THEN NULL
                    ELSE lapse_notified_status END,
                cancel_notified_at = CASE
                    WHEN NOT $3::boolean THEN NULL ELSE cancel_notified_at END,
                updated_at = NOW()
            WHERE stripe_subscription_id = $1 AND kind = $5
            RETURNING *;
            """,
            subscription_id,
            status,
            cancel_at_period_end,
            _db_time(current_period_end),
            KIND_SUBSCRIBE,
        )


async def claim_lapse(pool: asyncpg.Pool, subscription_id: str, status: str) -> bool:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE legends_purchases SET lapse_notified_status = $2
            WHERE stripe_subscription_id = $1 AND kind = $3
              AND lapse_notified_status IS DISTINCT FROM $2
            RETURNING checkout_session_id;
            """,
            subscription_id,
            status,
            KIND_SUBSCRIBE,
        )
    return row is not None


async def release_lapse(pool: asyncpg.Pool, subscription_id: str) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE legends_purchases SET lapse_notified_status = NULL
            WHERE stripe_subscription_id = $1 AND kind = $2;
            """,
            subscription_id,
            KIND_SUBSCRIBE,
        )


async def claim_cancel(pool: asyncpg.Pool, subscription_id: str) -> bool:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE legends_purchases SET cancel_notified_at = NOW()
            WHERE stripe_subscription_id = $1 AND kind = $2 AND cancel_notified_at IS NULL
            RETURNING checkout_session_id;
            """,
            subscription_id,
            KIND_SUBSCRIBE,
        )
    return row is not None


async def release_cancel(pool: asyncpg.Pool, subscription_id: str) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE legends_purchases SET cancel_notified_at = NULL
            WHERE stripe_subscription_id = $1 AND kind = $2;
            """,
            subscription_id,
            KIND_SUBSCRIBE,
        )


async def list_live(pool: asyncpg.Pool, guild_id: int) -> list[asyncpg.Record]:
    """A server's Legends subscriptions in good standing or retrying, for /purchases legends."""
    async with pool.acquire() as conn:
        return await conn.fetch(
            """
            SELECT * FROM legends_purchases
            WHERE guild_id = $1 AND kind = $2 AND status = ANY($3::text[])
            ORDER BY tier, lower(coalesce(discord_username_norm, ''));
            """,
            guild_id,
            KIND_SUBSCRIBE,
            list(LIVE_STATUSES),
        )


# --- purchase alert config -----------------------------------------------------


async def get_alert_config(pool: asyncpg.Pool, guild_id: int) -> asyncpg.Record | None:
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT * FROM purchase_alert_config WHERE guild_id = $1;", guild_id
        )


async def set_alert_config(
    pool: asyncpg.Pool, guild_id: int, *, channel_id: int | None, role_ids: list[int]
) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO purchase_alert_config (guild_id, channel_id, role_ids, updated_at)
            VALUES ($1, $2, $3, NOW())
            ON CONFLICT (guild_id) DO UPDATE
            SET channel_id = EXCLUDED.channel_id,
                role_ids = EXCLUDED.role_ids,
                updated_at = NOW();
            """,
            guild_id,
            channel_id,
            list(role_ids),
        )
