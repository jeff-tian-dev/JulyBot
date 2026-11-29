"""Agreement storage against a real Postgres: the guards are SQL, so test the SQL."""
from __future__ import annotations

import pytest

from database.models import create_tables
from modules.agreements import storage
from modules.subscriptions import products
from tests.db import HOME_GUILD_ID

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

GUILD = 7
BUYER = 4242
ADMIN = 555


async def _pending(pool, **kwargs):
    return await storage.create_pending_agreement(
        pool, guild_id=kwargs.pop("guild_id", GUILD), channel_id=99, buyer_id=BUYER, sent_by=ADMIN, **kwargs
    )


async def _manual(pool, method="PayPal"):
    return await storage.create_manual_agreement(
        pool,
        guild_id=GUILD,
        channel_id=99,
        buyer_id=BUYER,
        sent_by=ADMIN,
        payment_method=method,
        payer_name="Cash Buyer",
        amount_cents=3500,
        agreement_text="TERMS",
    )


async def _product(pool, name="July Sub"):
    return await products.add_product(
        pool, guild_id=GUILD, name=name, payment_link="https://example.com/sub", description=None, created_by=ADMIN
    )


async def test_a_new_purchase_starts_pending_with_no_payment_details(db_pool) -> None:
    row = await _pending(db_pool)

    assert row["signed_at"] is None and row["confirmed_at"] is None and row["voided_at"] is None
    # No schema default may fill these in: a Stripe receipt once said "PayPal" that way.
    assert row["payment_method"] is None and row["payer_name"] is None
    assert row["product_id"] is None and row["offered_product_ids"] is None
    assert row["agreement_text"] == ""


async def test_limiting_to_one_product_names_it_up_front(db_pool) -> None:
    sub = await _product(db_pool)
    other = await _product(db_pool, "CWL Pack")

    one = await _pending(db_pool, offered_products=[sub])
    two = await _pending(db_pool, offered_products=[sub, other])

    assert (one["product_id"], one["product_name"], one["offered_product_ids"]) == (sub["id"], "July Sub", [sub["id"]])
    assert two["product_id"] is None and two["offered_product_ids"] == [sub["id"], other["id"]]


async def test_manual_purchase_stores_how_it_was_paid(db_pool) -> None:
    row = await _manual(db_pool, "Venmo")

    assert (row["payment_method"], row["payer_name"], row["amount_cents"], row["agreement_text"]) == (
        "Venmo", "Cash Buyer", 3500, "TERMS"
    )


async def test_only_the_addressed_buyer_signs_and_only_once(db_pool) -> None:
    agreement = await _manual(db_pool)

    assert await storage.sign_agreement(db_pool, agreement["id"], 1111) is None  # someone else
    signed = await storage.sign_agreement(db_pool, agreement["id"], BUYER)
    assert signed["signed_at"] is not None
    assert await storage.sign_agreement(db_pool, agreement["id"], BUYER) is None  # double click


async def test_cancelling_keeps_the_signature_as_evidence(db_pool) -> None:
    agreement = await _manual(db_pool)
    signed = await storage.sign_agreement(db_pool, agreement["id"], BUYER)

    voided = await storage.void_agreement(db_pool, agreement["id"], voided_by=ADMIN, reason="refunded")

    assert (voided["voided_by"], voided["void_reason"]) == (ADMIN, "refunded")
    assert voided["signed_at"] == signed["signed_at"]
    assert await storage.get_agreement(db_pool, 12345) is None


async def test_a_cancelled_purchase_cannot_be_signed(db_pool) -> None:
    agreement = await _manual(db_pool)
    await storage.void_agreement(db_pool, agreement["id"], voided_by=ADMIN, reason="wrong buyer")

    assert await storage.sign_agreement(db_pool, agreement["id"], BUYER) is None


async def test_confirm_needs_no_signature_but_only_works_once(db_pool) -> None:
    # Terms are accepted in Stripe Checkout, so an unsigned purchase must be confirmable.
    agreement = await _pending(db_pool)

    confirmed = await storage.confirm_agreement(db_pool, agreement["id"], confirmed_by=ADMIN)
    assert confirmed["confirmed_by"] == ADMIN
    assert await storage.confirm_agreement(db_pool, agreement["id"], confirmed_by=ADMIN) is None


async def test_a_cancelled_purchase_cannot_be_confirmed(db_pool) -> None:
    agreement = await _pending(db_pool)
    await storage.void_agreement(db_pool, agreement["id"], voided_by=ADMIN, reason="no payment")

    assert await storage.confirm_agreement(db_pool, agreement["id"], confirmed_by=ADMIN) is None


async def test_set_product_never_overwrites_a_known_product(db_pool) -> None:
    sub = await _product(db_pool)
    other = await _product(db_pool, "CWL Pack")
    agreement = await _pending(db_pool)

    await storage.set_product(db_pool, agreement["id"], sub["id"], "July Sub")
    await storage.set_product(db_pool, agreement["id"], other["id"], "CWL Pack")

    row = await storage.get_agreement(db_pool, agreement["id"])
    assert (row["product_id"], row["product_name"]) == (sub["id"], "July Sub")


async def test_set_payer_name(db_pool) -> None:
    agreement = await _pending(db_pool)

    row = await storage.set_payer_name(db_pool, agreement["id"], "Jane Doe")

    assert row["payer_name"] == "Jane Doe"


async def test_buyer_history_is_newest_first_and_per_server(db_pool) -> None:
    first = await _pending(db_pool)
    second = await _pending(db_pool)
    await _pending(db_pool, guild_id=GUILD + 1)  # same buyer, another server
    async with db_pool.acquire() as conn:  # make the order unambiguous
        await conn.execute("UPDATE agreements SET created_at = created_at - interval '1 hour' WHERE id = $1", first["id"])

    rows = await storage.list_agreements_for_buyer(db_pool, GUILD, BUYER)

    assert [r["id"] for r in rows] == [second["id"], first["id"]]


async def test_only_live_published_purchases_get_their_buttons_restored(db_pool) -> None:
    live = await _pending(db_pool)
    unpublished = await _pending(db_pool)
    confirmed = await _pending(db_pool)
    voided = await _pending(db_pool)
    for row in (live, confirmed, voided):
        await storage.attach_message(db_pool, row["id"], 9000 + row["id"])
    await storage.confirm_agreement(db_pool, confirmed["id"], confirmed_by=ADMIN)
    await storage.void_agreement(db_pool, voided["id"], voided_by=ADMIN, reason="x")

    rows = await storage.list_views_to_restore(db_pool)

    assert [r["id"] for r in rows] == [live["id"]]
    assert unpublished["id"] not in [r["id"] for r in rows]


async def test_startup_clears_the_old_paypal_default_but_keeps_real_paypal_payments(db_pool) -> None:
    """The column once defaulted to 'PayPal', so early /subscribe rows say PayPal
    for Stripe payments; startup clears those. A real PayPal payment must survive
    any number of restarts — both the old moderator flow's (has payment_contact)
    and /agreement record's (has an amount, no payment_contact)."""
    async with db_pool.acquire() as conn:
        defaulted = await conn.fetchval(
            "INSERT INTO agreements (guild_id, channel_id, buyer_id, sent_by, agreement_text, payment_method) "
            "VALUES ($1, 99, $2, $3, '', 'PayPal') RETURNING id",
            GUILD, BUYER, ADMIN,
        )
        moderator_flow = await conn.fetchval(
            "INSERT INTO agreements (guild_id, channel_id, buyer_id, sent_by, agreement_text, payment_method, payment_contact) "
            "VALUES ($1, 99, $2, $3, 'TERMS', 'PayPal', 'buyer@example.com') RETURNING id",
            GUILD, BUYER, ADMIN,
        )
    manual = await _manual(db_pool, "PayPal")

    await create_tables(db_pool, HOME_GUILD_ID)  # a restart

    assert (await storage.get_agreement(db_pool, defaulted))["payment_method"] is None
    assert (await storage.get_agreement(db_pool, moderator_flow))["payment_method"] == "PayPal"
    assert (await storage.get_agreement(db_pool, manual["id"]))["payment_method"] == "PayPal"


async def test_payment_method_has_no_default(db_pool) -> None:
    async with db_pool.acquire() as conn:
        default = await conn.fetchval(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_name = 'agreements' AND column_name = 'payment_method'"
        )
    assert default is None
