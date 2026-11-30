"""Legends poll/refresh flow against a real Postgres, with a fake Stripe.

`FakeStripe` keeps its own subscriptions and checkouts and implements the
stripe_api functions legends.py calls, so these tests exercise the real SQL and
the real decision logic end to end: ingest -> align -> upgrade -> alert claims
-> refresh. What Stripe itself does with `trial_end` is not provable here; that
is the test-mode check in the CLAUDE.md entry.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from modules.subscriptions import legends, stripe_api
from modules.subscriptions import legends_storage as storage
from modules.subscriptions.stripe_api import CheckoutRecord, LiveSubscription, StripeApiError

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

UTC = timezone.utc
GUILD = 1
UG_GUILD = 2
L2, L1, UP, UG = "plink_l2", "plink_l1", "plink_up", "plink_ug"
PRICES = {L2: "price_l2", L1: "price_l1", UP: "price_up", UG: "price_ug"}


class FakeStripe:
    def __init__(self) -> None:
        self.subs: dict[str, LiveSubscription] = {}
        self.checkouts: dict[str, list[CheckoutRecord]] = {L2: [], L1: [], UP: [], UG: []}
        self.modify_calls: list[tuple] = []
        self.fail_next_modify: str | None = None
        self._n = 0

    def buy(self, link=L2, *, username="Jane_D", email="jane@example.com", paid_at=None, paid=True):
        """A completed checkout, as a Payment Link would produce it."""
        self._n += 1
        paid_at = paid_at or datetime.now(UTC) - timedelta(hours=1)
        sub = None
        if link != UP:
            sub = LiveSubscription(
                id=f"sub_{self._n}",
                status="active",
                created=paid_at,
                cancel_at_period_end=False,
                current_period_end=paid_at + legends.PERIOD,
                item_id=f"si_{self._n}",
                price_id=PRICES[link],
                customer_id=f"cus_{self._n}",
                metadata={},
            )
            self.subs[sub.id] = sub
        record = CheckoutRecord(
            session_id=f"cs_{self._n}",
            payment_link_id=link,
            mode="payment" if link == UP else "subscription",
            paid=paid,
            created=paid_at - timedelta(minutes=5),
            customer_id=f"cus_{self._n}",
            name="Jane Doe",
            email=email,
            amount_cents=1500 if link == UP else 2000,
            custom_fields={"discordusername": username} if username else {},
            subscription_id=sub.id if sub else None,
            subscription=sub,
        )
        self.checkouts[link].append(record)
        return record

    async def list_completed_checkouts(self, link, since):
        return list(self.checkouts[link])

    async def get_live_subscription(self, sub_id):
        return self.subs[sub_id]

    async def set_cycle_end(self, sub_id, cycle_end):
        self.modify_calls.append(("cycle", sub_id, cycle_end))
        if self.fail_next_modify:
            message, self.fail_next_modify = self.fail_next_modify, None
            raise StripeApiError(message)
        sub = replace(
            self.subs[sub_id],
            status="trialing",
            current_period_end=cycle_end,
            # Stripe merges metadata keys on update; it doesn't replace the dict.
            metadata={**self.subs[sub_id].metadata, stripe_api.META_CYCLE_END: cycle_end.isoformat()},
        )
        self.subs[sub_id] = sub
        return sub

    async def switch_price(self, sub_id, item_id, price_id, *, marker):
        self.modify_calls.append(("price", sub_id, item_id, price_id))
        sub = replace(
            self.subs[sub_id],
            price_id=price_id,
            metadata={**self.subs[sub_id].metadata, stripe_api.META_UPGRADED: marker},
        )
        self.subs[sub_id] = sub
        return sub

    async def get_link_price(self, link):
        return PRICES[link]

    def set(self, sub_id, **changes):
        self.subs[sub_id] = replace(self.subs[sub_id], **changes)


@pytest.fixture
def fake():
    fake = FakeStripe()
    config = SimpleNamespace(
        DISCORD_GUILD_ID=GUILD,
        LEGENDS_L2_PAYMENT_LINK=L2,
        LEGENDS_L1_PAYMENT_LINK=L1,
        LEGENDS_UPGRADE_PAYMENT_LINK=UP,
        LEGENDS_UG_PAYMENT_LINK=UG,
        LEGENDS_UG_GUILD_ID=UG_GUILD,
        LEGENDS_CYCLE_ANCHOR="2026-11-30T05:00:00+00:00",
    )
    legends._price_cache.clear()
    with patch.object(legends, "settings", config), \
         patch.object(stripe_api, "is_configured", return_value=True), \
         patch.multiple(
             stripe_api,
             list_completed_checkouts=fake.list_completed_checkouts,
             get_live_subscription=fake.get_live_subscription,
             set_cycle_end=fake.set_cycle_end,
             switch_price=fake.switch_price,
             get_link_price=fake.get_link_price,
         ):
        yield fake
    legends._price_cache.clear()


def _kinds(events):
    return [e.kind for e in events]


async def test_a_new_subscription_is_aligned_and_announced_once(db_pool, fake) -> None:
    record = fake.buy()

    events = await legends.poll_legends(db_pool)

    target = legends.cycle_target(record.subscription.created)
    assert fake.modify_calls == [("cycle", "sub_1", target)]
    [event] = events
    assert event.kind == legends.EVENT_NEW and event.guild_id == GUILD
    row = event.row
    assert row["align_state"] == storage.ALIGN_DONE
    assert row["cycle_target"] == target.replace(tzinfo=None)
    assert row["discord_username"] == "Jane_D" and row["discord_username_norm"] == "jane_d"
    assert row["status"] == "trialing" and row["tier"] == storage.TIER_L2
    assert event.related == []

    # Until someone claims it (legends_alerts does, when it posts), it stays due.
    assert _kinds(await legends.poll_legends(db_pool)) == [legends.EVENT_NEW]
    assert len(fake.modify_calls) == 1  # never re-aligned
    assert await storage.claim_notification(db_pool, "cs_1") is True
    assert await legends.poll_legends(db_pool) == []
    assert await storage.claim_notification(db_pool, "cs_1") is False


async def test_unpaid_checkouts_are_ignored(db_pool, fake) -> None:
    fake.buy(paid=False)
    assert await legends.poll_legends(db_pool) == []
    assert await storage.get_purchase(db_pool, "cs_1") is None


async def test_a_failed_alignment_is_announced_with_a_warning_and_retried(db_pool, fake) -> None:
    fake.buy()
    fake.fail_next_modify = "rate limited"

    [event] = await legends.poll_legends(db_pool)
    assert event.row["align_state"] == storage.ALIGN_PENDING
    assert event.row["align_error"] == "rate limited"
    await storage.claim_notification(db_pool, "cs_1")

    assert await legends.poll_legends(db_pool) == []  # announced already; no repeat
    row = await storage.get_purchase(db_pool, "cs_1")
    assert row["align_state"] == storage.ALIGN_DONE and row["align_error"] is None
    assert [c[0] for c in fake.modify_calls] == ["cycle", "cycle"]


async def test_a_subscription_already_moved_by_the_bot_is_not_moved_again(db_pool, fake) -> None:
    """A crash after Stripe accepted the change but before the DB saved it."""
    fake.buy()
    marked = datetime(2027, 1, 25, 5, tzinfo=UTC)
    fake.set("sub_1", metadata={stripe_api.META_CYCLE_END: marked.isoformat()})

    [event] = await legends.poll_legends(db_pool)

    assert fake.modify_calls == []
    assert event.row["align_state"] == storage.ALIGN_DONE
    assert event.row["cycle_target"] == datetime(2027, 1, 25, 5)


async def test_a_cycle_date_that_already_passed_is_reported_not_guessed(db_pool, fake) -> None:
    """The bot was down past the purchase's first cycle date (but within the lookback)."""
    anchor = legends.cycle_anchor()
    now = datetime.now(UTC)
    # The latest cycle date at least an hour ago, bought exactly a week before it.
    passed = anchor + ((now - timedelta(hours=1) - anchor) // legends.PERIOD) * legends.PERIOD
    fake.buy(paid_at=passed - legends.MIN_LEAD)

    [event] = await legends.poll_legends(db_pool)

    assert fake.modify_calls == []
    assert event.row["align_state"] == storage.ALIGN_TOO_LATE


async def test_a_second_purchase_by_the_same_buyer_is_flagged(db_pool, fake) -> None:
    fake.buy(L2)
    fake.buy(L1, username="someone_else")  # same email

    events = await legends.poll_legends(db_pool)

    by_session = {e.row["checkout_session_id"]: e for e in events}
    assert [r["checkout_session_id"] for r in by_session["cs_2"].related] == ["cs_1"]
    assert [r["checkout_session_id"] for r in by_session["cs_1"].related] == ["cs_2"]


async def test_an_upgrade_switches_the_one_matching_subscription_to_l1(db_pool, fake) -> None:
    fake.buy(L2)
    # A different email: the match is by username.
    fake.buy(UP, username="@JANE_D#0", email="other@example.com")

    events = await legends.poll_legends(db_pool)

    assert ("price", "sub_1", "si_1", "price_l1") in fake.modify_calls
    upgrade = next(e for e in events if e.kind == legends.EVENT_UPGRADE)
    assert upgrade.row["upgrade_result"] == storage.UPGRADE_SWITCHED
    assert upgrade.row["stripe_subscription_id"] == "sub_1"
    assert [r["stripe_subscription_id"] for r in upgrade.related] == ["sub_1"]
    assert (await storage.get_purchase(db_pool, "cs_1"))["tier"] == storage.TIER_L1


async def test_an_upgrade_already_applied_before_a_crash_counts_as_switched(db_pool, fake) -> None:
    """Stripe took the switch but the DB never saved it: don't tell staff
    "already on L1, maybe a mistake" about the bot's own switch."""
    fake.buy(L2)
    upgrade = fake.buy(UP)
    fake.set("sub_1", price_id="price_l1", metadata={stripe_api.META_UPGRADED: upgrade.session_id})

    await legends.poll_legends(db_pool)

    row = await storage.get_purchase(db_pool, upgrade.session_id)
    assert row["upgrade_result"] == storage.UPGRADE_SWITCHED
    assert not [c for c in fake.modify_calls if c[0] == "price"]


async def test_an_upgrade_in_the_same_poll_as_its_subscription_still_matches(db_pool, fake) -> None:
    """Subscribe links are ingested before the upgrade link."""
    fake.buy(UP)
    fake.buy(L2)
    events = await legends.poll_legends(db_pool)
    upgrade = next(e for e in events if e.kind == legends.EVENT_UPGRADE)
    assert upgrade.row["upgrade_result"] == storage.UPGRADE_SWITCHED


@pytest.mark.parametrize(
    ("setup", "result"),
    [
        ("none", storage.UPGRADE_NO_MATCH),
        ("two", storage.UPGRADE_AMBIGUOUS),
        ("l1", storage.UPGRADE_ALREADY_L1),
        ("canceled", storage.UPGRADE_NO_MATCH),
    ],
)
async def test_an_uncertain_upgrade_changes_nothing(db_pool, fake, setup, result) -> None:
    if setup == "two":
        fake.buy(L2)
        fake.buy(L2, username="jane_alt")  # same email, second subscription
    elif setup == "l1":
        fake.buy(L1)
    elif setup == "canceled":
        fake.buy(L2)
        await legends.poll_legends(db_pool)
        fake.set("sub_1", status="canceled")
        await legends.refresh_legends(db_pool)
    fake.buy(UP)

    await legends.poll_legends(db_pool)

    upgrade = [r for r in fake.checkouts[UP]][0]
    row = await storage.get_purchase(db_pool, upgrade.session_id)
    assert row["upgrade_result"] == result
    assert not [c for c in fake.modify_calls if c[0] == "price"]


async def test_refresh_alerts_once_per_lapse_and_again_after_recovery(db_pool, fake) -> None:
    fake.buy()
    await legends.poll_legends(db_pool)
    await storage.claim_notification(db_pool, "cs_1")

    fake.set("sub_1", status="past_due")
    events = await legends.refresh_legends(db_pool)
    assert _kinds(events) == [legends.EVENT_PAYMENT_FAILED]
    assert await storage.claim_lapse(db_pool, "sub_1", "past_due") is True
    assert await legends.refresh_legends(db_pool) == []

    fake.set("sub_1", status="active")  # the retry went through
    assert await legends.refresh_legends(db_pool) == []
    fake.set("sub_1", status="past_due")  # and a later renewal fails
    assert _kinds(await legends.refresh_legends(db_pool)) == [legends.EVENT_PAYMENT_FAILED]


async def test_an_ended_subscription_alerts_and_is_then_left_alone(db_pool, fake) -> None:
    fake.buy()
    await legends.poll_legends(db_pool)
    await storage.claim_notification(db_pool, "cs_1")

    fake.set("sub_1", status="canceled")
    [event] = await legends.refresh_legends(db_pool)
    assert event.kind == legends.EVENT_ENDED and event.row["status"] == "canceled"
    await storage.claim_lapse(db_pool, "sub_1", "canceled")
    assert await storage.list_for_refresh(db_pool) == []  # terminal: no more polling


async def test_a_scheduled_cancellation_alerts_once(db_pool, fake) -> None:
    fake.buy()
    await legends.poll_legends(db_pool)
    await storage.claim_notification(db_pool, "cs_1")

    fake.set("sub_1", cancel_at_period_end=True)
    assert _kinds(await legends.refresh_legends(db_pool)) == [legends.EVENT_CANCEL_SCHEDULED]
    assert await storage.claim_cancel(db_pool, "sub_1") is True
    assert await legends.refresh_legends(db_pool) == []

    # Un-cancelled, then cancelled again: that's a new decision worth hearing about.
    fake.set("sub_1", cancel_at_period_end=False)
    await legends.refresh_legends(db_pool)
    fake.set("sub_1", cancel_at_period_end=True)
    assert _kinds(await legends.refresh_legends(db_pool)) == [legends.EVENT_CANCEL_SCHEDULED]


async def test_releasing_a_claim_makes_the_alert_due_again(db_pool, fake) -> None:
    fake.buy()
    await legends.poll_legends(db_pool)
    assert await storage.claim_notification(db_pool, "cs_1") is True
    await storage.release_notification(db_pool, "cs_1")
    assert _kinds(await legends.poll_legends(db_pool)) == [legends.EVENT_NEW]


async def test_nothing_runs_when_legends_is_not_configured(db_pool, fake) -> None:
    fake.buy()
    with patch.object(stripe_api, "is_configured", return_value=False):
        assert await legends.poll_legends(db_pool) == []
        assert await legends.refresh_legends(db_pool) == []
    assert await storage.get_purchase(db_pool, "cs_1") is None


async def test_list_live_and_alert_config(db_pool, fake) -> None:
    fake.buy(L2)
    fake.buy(L1, username="bob", email="bob@example.com")
    await legends.poll_legends(db_pool)
    fake.set("sub_2", status="canceled")
    await legends.refresh_legends(db_pool)

    live = await storage.list_live(db_pool, GUILD)
    assert [r["stripe_subscription_id"] for r in live] == ["sub_1"]
    assert await storage.list_live(db_pool, GUILD + 1) == []

    assert await storage.get_alert_config(db_pool, GUILD) is None
    await storage.set_alert_config(db_pool, GUILD, channel_id=5, role_ids=[10, 11])
    await storage.set_alert_config(db_pool, GUILD, channel_id=6, role_ids=[12])
    config = await storage.get_alert_config(db_pool, GUILD)
    assert (config["channel_id"], list(config["role_ids"])) == (6, [12])


# --- two servers ----------------------------------------------------------------


async def test_a_ug_purchase_belongs_to_the_ug_server_only(db_pool, fake) -> None:
    record = fake.buy(UG)

    [event] = await legends.poll_legends(db_pool)

    assert event.guild_id == UG_GUILD
    assert event.row["tier"] == storage.TIER_UG
    assert event.row["align_state"] == storage.ALIGN_DONE
    assert fake.modify_calls == [("cycle", record.subscription_id, legends.cycle_target(record.subscription.created))]
    assert [r["stripe_subscription_id"] for r in await storage.list_live(db_pool, UG_GUILD)] == [record.subscription_id]
    assert await storage.list_live(db_pool, GUILD) == []


async def test_the_same_buyer_on_both_servers_is_not_a_double_purchase(db_pool, fake) -> None:
    fake.buy(L2)
    fake.buy(UG)  # same username and email, other server

    events = await legends.poll_legends(db_pool)

    assert {e.guild_id for e in events} == {GUILD, UG_GUILD}
    assert all(e.related == [] for e in events)


async def test_an_upgrade_never_touches_a_ug_subscription(db_pool, fake) -> None:
    """UG has one tier; an upgrade from someone with only a UG sub matches nothing."""
    fake.buy(UG)
    upgrade = fake.buy(UP)

    await legends.poll_legends(db_pool)

    row = await storage.get_purchase(db_pool, upgrade.session_id)
    assert row["upgrade_result"] == storage.UPGRADE_NO_MATCH
    assert not [c for c in fake.modify_calls if c[0] == "price"]


async def test_a_link_without_its_server_id_is_ignored(db_pool, fake) -> None:
    fake.buy(UG)
    config = SimpleNamespace(**{**vars(legends.settings), "LEGENDS_UG_GUILD_ID": 0})
    with patch.object(legends, "settings", config):
        assert UG not in legends.configured_links()
        assert legends.guild_ids() == {GUILD}
        await legends.poll_legends(db_pool)
    assert await storage.get_purchase(db_pool, "cs_1") is None
