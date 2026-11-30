"""modules.subscriptions.storage against a real Postgres (replaces the mocked-pool tests)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import asyncpg
import pytest

from discord_bot.commands.purchase_commands import month_start
from modules.subscriptions import products, storage

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

GUILD = 1
BUYER = 4242
ADMIN = 555
# What Stripe's API helpers hand over: aware UTC.
PERIOD_END = datetime(2026, 9, 30, 12, tzinfo=timezone.utc)


async def _subscriber(pool, **overrides):
    kwargs = dict(
        discord_id=BUYER,
        guild_id=GUILD,
        agreement_id=None,
        stripe_subscription_id="sub_aug",
        stripe_customer_id="cus_1",
        payer_name="Jane Doe",
        email="jane@example.com",
        tier=None,
        status="active",
        current_period_end=PERIOD_END,
        linked_by=ADMIN,
    )
    kwargs.update(overrides)
    return await storage.create_subscriber(pool, **kwargs)


async def _manual(pool, **overrides):
    return await _subscriber(
        pool,
        stripe_subscription_id=None,
        stripe_customer_id=None,
        status=storage.MANUAL_STATUS,
        current_period_end=None,
        payment_method="PayPal",
        amount_cents=3500,
        **overrides,
    )


async def _backdate(pool, subscriber_id: int, days: int) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE subscribers SET created_at = NOW() - make_interval(days => $2) WHERE id = $1",
            subscriber_id, days,
        )


async def test_stripe_times_are_stored_as_utc(db_pool) -> None:
    """The columns are TIMESTAMP without a zone; Stripe's times arrive aware."""
    row = await _subscriber(db_pool)

    assert row["current_period_end"] == datetime(2026, 9, 30, 12)


async def test_a_resub_is_a_new_row_not_an_overwrite(db_pool) -> None:
    august = await _subscriber(db_pool, stripe_subscription_id="sub_aug")
    september = await _subscriber(db_pool, stripe_subscription_id="sub_sep")

    rows = await storage.list_subscribers_for_discord_id(db_pool, GUILD, BUYER)
    assert {r["id"] for r in rows} == {august["id"], september["id"]}


async def test_one_payment_cannot_belong_to_two_people(db_pool) -> None:
    await _subscriber(db_pool, discord_id=BUYER)

    with pytest.raises(asyncpg.UniqueViolationError):
        await _subscriber(db_pool, discord_id=9999)


async def test_any_number_of_manual_purchases_coexist(db_pool) -> None:
    """The unique index is partial: NULL Stripe ids never collide."""
    first = await _manual(db_pool)
    second = await _manual(db_pool, discord_id=9999)

    assert first["id"] != second["id"]
    assert (second["payment_method"], second["amount_cents"]) == ("PayPal", 3500)


async def test_linked_stripe_ids_lists_only_real_ids(db_pool) -> None:
    await _subscriber(db_pool, stripe_subscription_id="pi_a")
    await _subscriber(db_pool, stripe_subscription_id="sub_b")
    await _manual(db_pool)

    assert await storage.linked_stripe_ids(db_pool) == {"pi_a", "sub_b"}


async def test_active_means_paid_and_not_archived(db_pool) -> None:
    active = await _subscriber(db_pool, stripe_subscription_id="sub_a", status="active")
    one_time = await _subscriber(db_pool, stripe_subscription_id="pi_b", status="succeeded")
    manual = await _manual(db_pool)
    await _subscriber(db_pool, stripe_subscription_id="sub_c", status="past_due")
    await _subscriber(db_pool, stripe_subscription_id="sub_d", status="canceled")
    archived = await _subscriber(db_pool, stripe_subscription_id="pi_e", status="succeeded")
    await _backdate(db_pool, archived["id"], 40)
    await storage.archive_subscribers(db_pool, GUILD, before=month_start(), archived_by=ADMIN)
    await _subscriber(db_pool, guild_id=GUILD + 1, stripe_subscription_id="sub_other")

    rows = await storage.list_active_subscribers(db_pool, GUILD)

    assert {r["id"] for r in rows} == {active["id"], one_time["id"], manual["id"]}


async def test_refresh_only_polls_live_unarchived_recurring_subscriptions(db_pool) -> None:
    live = await _subscriber(db_pool, stripe_subscription_id="sub_live", status="active")
    await _subscriber(db_pool, stripe_subscription_id="sub_dead", status="canceled")
    await _subscriber(db_pool, stripe_subscription_id="pi_once", status="succeeded")
    await _manual(db_pool)
    # Archived by a release from before 2026-11-29, when the close-out still
    # archived subscriptions; today's archive_subscribers skips them.
    archived = await _subscriber(db_pool, stripe_subscription_id="sub_old", status="active")
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE subscribers SET archived_at = NOW() WHERE id = $1", archived["id"])

    rows = await storage.list_for_refresh(db_pool)

    assert [r["stripe_subscription_id"] for r in rows] == [live["stripe_subscription_id"]]


async def test_archive_never_closes_out_a_recurring_subscription(db_pool) -> None:
    """A live subscription's Stripe status decides its access; archiving it would
    drop a paying subscriber (e.g. a Legends one) out of the active list."""
    recurring = await _subscriber(db_pool, stripe_subscription_id="sub_rec", status="active")
    one_time = await _subscriber(db_pool, stripe_subscription_id="pi_once", status="succeeded")
    manual = await _manual(db_pool)
    for row in (recurring, one_time, manual):
        await _backdate(db_pool, row["id"], 40)

    archived = await storage.archive_subscribers(db_pool, GUILD, before=month_start(), archived_by=ADMIN)

    assert {r["id"] for r in archived} == {one_time["id"], manual["id"]}
    assert recurring["id"] in {r["id"] for r in await storage.list_active_subscribers(db_pool, GUILD)}


async def test_archive_closes_out_earlier_purchases_without_deleting(db_pool) -> None:
    """Called exactly as /purchases archive calls it, with month_start()."""
    old = await _subscriber(db_pool, stripe_subscription_id="pi_old")
    new = await _subscriber(db_pool, stripe_subscription_id="pi_new")
    other_server = await _subscriber(db_pool, guild_id=GUILD + 1, stripe_subscription_id="pi_x")
    await _backdate(db_pool, old["id"], 40)
    await _backdate(db_pool, other_server["id"], 40)

    archived = await storage.archive_subscribers(db_pool, GUILD, before=month_start(), archived_by=ADMIN)

    assert [r["id"] for r in archived] == [old["id"]]
    assert archived[0]["archived_by"] == ADMIN
    assert (await storage.get_subscriber(db_pool, new["id"]))["archived_at"] is None
    assert (await storage.get_subscriber(db_pool, other_server["id"]))["archived_at"] is None
    assert len(await storage.list_recent_subscribers(db_pool, GUILD)) == 2  # nothing deleted


async def test_archiving_again_does_not_restamp(db_pool) -> None:
    old = await _subscriber(db_pool, stripe_subscription_id="pi_aug", status="succeeded")
    await _backdate(db_pool, old["id"], 40)
    first = await storage.archive_subscribers(db_pool, GUILD, before=month_start(), archived_by=ADMIN)

    again = await storage.archive_subscribers(db_pool, GUILD, before=month_start(), archived_by=999)

    assert again == []
    row = await storage.get_subscriber(db_pool, old["id"])
    assert (row["archived_at"], row["archived_by"]) == (first[0]["archived_at"], ADMIN)


async def test_unarchive_fully_undoes_it(db_pool) -> None:
    old = await _subscriber(db_pool)
    await _backdate(db_pool, old["id"], 40)
    await storage.archive_subscribers(db_pool, GUILD, before=month_start(), archived_by=ADMIN)

    row = await storage.unarchive_subscriber(db_pool, old["id"])

    assert (row["archived_at"], row["archived_by"]) == (None, None)


async def test_relink_rewrites_the_payment_but_keeps_the_buyer_and_history(db_pool) -> None:
    sub = await products.add_product(
        db_pool, guild_id=GUILD, name="July Sub", payment_link="https://example.com", description=None, created_by=ADMIN
    )
    row = await _subscriber(db_pool, stripe_subscription_id="pi_wrong")

    fixed = await storage.relink_subscriber(
        db_pool, row["id"],
        stripe_subscription_id="pi_right", stripe_customer_id="cus_9", payer_name="Right Person",
        email="right@example.com", status="succeeded", current_period_end=PERIOD_END,
        relinked_by=999, product_id=sub["id"],
    )

    assert (fixed["stripe_subscription_id"], fixed["payer_name"], fixed["product_id"]) == ("pi_right", "Right Person", sub["id"])
    assert (fixed["discord_id"], fixed["linked_by"], fixed["relinked_by"]) == (BUYER, ADMIN, 999)
    assert fixed["relinked_at"] is not None
    assert (await storage.list_recent_subscribers(db_pool, GUILD))[0]["product_name"] == "July Sub"


async def test_relink_onto_someone_elses_payment_is_refused(db_pool) -> None:
    await _subscriber(db_pool, stripe_subscription_id="pi_taken", discord_id=9999)
    row = await _subscriber(db_pool, stripe_subscription_id="pi_mine")

    with pytest.raises(asyncpg.UniqueViolationError):
        await storage.relink_subscriber(
            db_pool, row["id"],
            stripe_subscription_id="pi_taken", stripe_customer_id="c", payer_name=None,
            email=None, status="succeeded", current_period_end=None, relinked_by=ADMIN,
        )


async def test_relink_or_status_update_of_a_missing_row_returns_none(db_pool) -> None:
    assert await storage.relink_subscriber(
        db_pool, 12345,
        stripe_subscription_id="pi_x", stripe_customer_id="c", payer_name=None,
        email=None, status="succeeded", current_period_end=None, relinked_by=ADMIN,
    ) is None
    assert await storage.update_subscriber_status(db_pool, "sub_missing", status="active", current_period_end=None) is None


async def test_status_update_takes_stripes_period_end(db_pool) -> None:
    await _subscriber(db_pool)
    later = PERIOD_END + timedelta(days=30)

    row = await storage.update_subscriber_status(db_pool, "sub_aug", status="canceled", current_period_end=later)

    assert (row["status"], row["current_period_end"]) == ("canceled", later.replace(tzinfo=None))


async def test_purchase_logs_are_newest_first_and_per_server(db_pool) -> None:
    older = await _subscriber(db_pool, stripe_subscription_id="pi_1")
    newer = await _subscriber(db_pool, stripe_subscription_id="pi_2")
    await _subscriber(db_pool, guild_id=GUILD + 1, stripe_subscription_id="pi_3")
    await _backdate(db_pool, older["id"], 1)

    by_buyer = await storage.list_subscribers_for_discord_id(db_pool, GUILD, BUYER)
    recent = await storage.list_recent_subscribers(db_pool, GUILD, limit=1)

    assert [r["id"] for r in by_buyer] == [newer["id"], older["id"]]
    assert [r["id"] for r in recent] == [newer["id"]]
