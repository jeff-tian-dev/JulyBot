"""Products and Stripe Payment Link ownership against a real Postgres."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from modules.subscriptions import payment_links, products
from modules.subscriptions import storage as subscriber_storage

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

GUILD = 1
OTHER_GUILD = 2
ADMIN = 555
LINK = "https://seventhmonth.com/sub/"


async def _add(pool, name="July Sub", guild_id=GUILD):
    return await products.add_product(
        pool, guild_id=guild_id, name=name, payment_link=LINK, description="", created_by=ADMIN
    )


async def test_add_product_stores_cleaned_values(db_pool) -> None:
    row = await _add(db_pool, " July Sub ")

    assert (row["guild_id"], row["name"], row["payment_link"], row["description"]) == (GUILD, "July Sub", LINK, None)


async def test_names_are_unique_per_server_ignoring_case(db_pool) -> None:
    await _add(db_pool, "July Sub")

    with pytest.raises(products.DuplicateProductError, match="already exists"):
        await _add(db_pool, "july sub")
    assert (await _add(db_pool, "July Sub", guild_id=OTHER_GUILD))["guild_id"] == OTHER_GUILD


async def test_the_cap_counts_live_products_of_one_server(db_pool) -> None:
    for i in range(products.MAX_PRODUCTS_PER_GUILD):
        await _add(db_pool, f"P{i}")
    await _add(db_pool, "Elsewhere", guild_id=OTHER_GUILD)

    with pytest.raises(products.ProductError, match="Remove one first"):
        await _add(db_pool, "One more")

    await products.remove_product(db_pool, GUILD, "P0", removed_by=ADMIN)
    await _add(db_pool, "One more")  # a removed product frees its slot


async def test_remove_is_a_soft_delete_and_frees_the_name(db_pool) -> None:
    original = await _add(db_pool)

    removed = await products.remove_product(db_pool, GUILD, "JULY SUB", removed_by=ADMIN)

    assert (removed["id"], removed["removed_by"]) == (original["id"], ADMIN)
    assert removed["removed_at"] is not None
    assert await products.get_product_by_name(db_pool, GUILD, "July Sub") is None
    assert await products.list_products(db_pool, GUILD) == []
    assert await products.remove_product(db_pool, GUILD, "July Sub", removed_by=ADMIN) is None
    assert (await _add(db_pool))["id"] != original["id"]  # name reusable


async def test_lookups_only_see_one_servers_products(db_pool) -> None:
    mine = await _add(db_pool)
    await _add(db_pool, guild_id=OTHER_GUILD)

    assert (await products.get_product_by_name(db_pool, GUILD, "july sub"))["id"] == mine["id"]
    assert [p["id"] for p in await products.list_products(db_pool, GUILD)] == [mine["id"]]


async def test_product_purchases_count_as_access_and_get_archived(db_pool) -> None:
    sub = await _add(db_pool)
    row = await subscriber_storage.create_subscriber(
        db_pool, discord_id=4242, guild_id=GUILD, agreement_id=None, stripe_subscription_id="pi_1",
        stripe_customer_id=None, payer_name=None, email=None, tier=None, status="succeeded",
        current_period_end=None, linked_by=ADMIN, product_id=sub["id"],
    )
    assert [r["id"] for r in await subscriber_storage.list_active_subscribers(db_pool, GUILD)] == [row["id"]]

    archived = await subscriber_storage.archive_subscribers(
        db_pool, GUILD, before=datetime.utcnow() + timedelta(minutes=1), archived_by=ADMIN
    )
    assert [r["id"] for r in archived] == [row["id"]]


async def test_the_first_server_to_claim_a_link_owns_it(db_pool) -> None:
    mine = await _add(db_pool)
    theirs = await _add(db_pool, guild_id=OTHER_GUILD)

    assert await payment_links.claim_link(db_pool, GUILD, mine["id"], "plink_a", LINK) == GUILD
    assert await payment_links.claim_link(db_pool, OTHER_GUILD, theirs["id"], "plink_a", LINK) == GUILD
    assert await payment_links.claim_link(db_pool, GUILD, mine["id"], "plink_a", LINK) == GUILD  # re-scan
    assert await payment_links.owned_links(db_pool, GUILD) == {"plink_a": mine["id"]}
    assert await payment_links.owned_links(db_pool, OTHER_GUILD) == {}


async def test_a_link_names_its_product_only_on_the_owning_server(db_pool) -> None:
    mine = await _add(db_pool)
    await payment_links.claim_link(db_pool, GUILD, mine["id"], "plink_a", LINK)

    found = await payment_links.product_for_link(db_pool, GUILD, "plink_a")

    assert (found["id"], found["name"]) == (mine["id"], "July Sub")
    assert await payment_links.product_for_link(db_pool, OTHER_GUILD, "plink_a") is None
    assert await payment_links.product_for_link(db_pool, GUILD, None) is None


async def test_release_only_gives_up_that_products_links(db_pool) -> None:
    one = await _add(db_pool, "One")
    two = await _add(db_pool, "Two")
    await payment_links.claim_link(db_pool, GUILD, one["id"], "plink_a", LINK)
    await payment_links.claim_link(db_pool, GUILD, one["id"], "plink_b", LINK)
    await payment_links.claim_link(db_pool, GUILD, two["id"], "plink_c", LINK)

    assert await payment_links.release_product_links(db_pool, one["id"]) == 2
    assert await payment_links.owned_links(db_pool, GUILD) == {"plink_c": two["id"]}
