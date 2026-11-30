"""Legends subscriptions: fixed 4-week billing cycles, found by polling Stripe.

Buyers subscribe through two recurring Payment Links (L2/3 and L1), each with a
required "Discord username" field, and buy upgrades through a one-time link.
There is no webhook (nothing of ours is publicly reachable), so the bot polls
those links' Checkout Sessions and then:

  1. **Moves each new subscription onto the fixed cycle.** Every cycle date is
     `LEGENDS_CYCLE_ANCHOR` + a multiple of 28 days. The buyer pays in full at
     checkout; the next charge is the next cycle date, or the one after it when
     less than `MIN_LEAD` (7 days) is left. See `cycle_target`. Payment Links
     can't set a billing date, so this is done after the fact with
     `stripe_api.set_cycle_end` (a `trial_end`, the only way Stripe allows).
  2. **Switches an upgrader's L2/3 subscription to L1** when exactly one live
     subscription matches the upgrade's username or email. Anything less certain
     is left to staff.
  3. **Reports what happened** as `LegendsEvent`s, which legends_alerts.py posts
     to the home server's purchase-alert channel. Roles are never given or taken
     here — staff do that.

The target is computed from when the buyer PAID (the subscription's `created`),
never from when the bot got round to it, so a slow poll can't move a purchase
across the 7-day line.

Each link belongs to one server: L2/3, L1 and the upgrade to the home server
(`DISCORD_GUILD_ID`), the UG link to `LEGENDS_UG_GUILD_ID`. A purchase is stored,
matched and announced only within its own server, so one server's staff never
see another's buyers.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import asyncpg

from config.settings import settings
from modules.subscriptions import legends_storage as storage
from modules.subscriptions import stripe_api
from modules.subscriptions.stripe_api import (
    META_CYCLE_END,
    META_UPGRADED,
    TERMINAL_STATUSES,
    StripeApiError,
    StripeNotConfiguredError,
)

logger = logging.getLogger(__name__)

# Stripe bills `interval=week, interval_count=4`: exactly 28 days in UTC, so the
# cycle never drifts with daylight saving (it's 05:00 UTC all year).
PERIOD = timedelta(days=28)
# Less than this left before the next cycle date, and the purchase covers the
# next cycle too. Exactly 7 days is a normal purchase (confirmed 2026-11-29).
MIN_LEAD = timedelta(days=7)
# The every-minute poll looks this far back. A Checkout Session's `created` is
# when the page opened, up to 24h before payment, so this needs to exceed that.
RECENT_LOOKBACK = timedelta(days=2)
# The hourly catch-up looks back further than any first period (28 + 7 days),
# so a purchase made while the bot was down is still found while it matters.
FULL_LOOKBACK = timedelta(days=36)
# A subscription whose period already ends this close to the target is on the
# cycle already (e.g. bought exactly at a cycle instant).
CYCLE_MATCH_TOLERANCE = timedelta(seconds=60)
# Don't set a trial_end this close to now: Stripe needs it in the future, and a
# date that close means the bot was down past the purchase's first cycle date.
MIN_ALIGN_MARGIN = timedelta(minutes=5)

# The Payment Links' custom field key (Stripe keys are alphanumeric only).
USERNAME_FIELD_KEY = "discordusername"

TIER_LABELS = {
    storage.TIER_L2: "Legends Sub L2/3",
    storage.TIER_L1: "Legends Sub L1",
    storage.TIER_UG: "UG Legends Sub",
}
TIER_SHORT = {storage.TIER_L2: "L2/3", storage.TIER_L1: "L1", storage.TIER_UG: "UG"}
# Only these tiers can be upgraded (to L1); a UG subscription never is.
UPGRADABLE_TIERS = (storage.TIER_L2, storage.TIER_L1)

# Statuses after which a subscription grants nothing. `unpaid` can recover, so
# it's still polled; the other two are terminal (TERMINAL_STATUSES).
ENDED_STATUSES = ("canceled", "unpaid", "incomplete_expired")
PAST_DUE = "past_due"

EVENT_NEW = "new"
EVENT_UPGRADE = "upgrade"
EVENT_PAYMENT_FAILED = "payment_failed"
EVENT_ENDED = "ended"
EVENT_CANCEL_SCHEDULED = "cancel_scheduled"

_DISCRIMINATOR = re.compile(r"#\d{1,4}$")

# {plink_id: price_id}; a Payment Link's price never changes, so cache it.
_price_cache: dict[str, str] = {}


@dataclass
class LegendsEvent:
    """Something staff should hear about. Posting (and claiming) is legends_alerts.py's job."""

    kind: str
    guild_id: int
    row: dict
    # EVENT_NEW: the buyer's other live subscriptions (a likely double purchase).
    # EVENT_UPGRADE: the subscription that was (or would have been) switched.
    related: list[dict] = field(default_factory=list)


def cycle_anchor() -> datetime:
    return datetime.fromisoformat(settings.LEGENDS_CYCLE_ANCHOR).astimezone(timezone.utc)


def cycle_target(paid_at: datetime, anchor: datetime | None = None) -> datetime:
    """When a subscription paid at `paid_at` should next be charged.

    The first cycle date strictly after `paid_at`; if that's less than MIN_LEAD
    away, the one after. Works for purchases before the anchor too.
    """
    anchor = anchor or cycle_anchor()
    paid_at = _aware(paid_at)
    # timedelta // timedelta is exact integer floor division (no float rounding).
    cycles = (paid_at - anchor) // PERIOD + 1
    target = anchor + cycles * PERIOD
    if target - paid_at < MIN_LEAD:
        target += PERIOD
    return target


def normalize_username(raw: str | None) -> str | None:
    """A typed Discord username reduced to what Discord stores.

    Drops a leading @ and an old-style #1234 discriminator, and lowercases
    (Discord usernames are lowercase and unique). Not validated further: staff
    see the raw text either way.
    """
    if not raw:
        return None
    text = raw.strip().lstrip("@").strip()
    text = _DISCRIMINATOR.sub("", text).strip().lower()
    return text or None


def configured_links() -> dict[str, tuple[str, str | None, int]]:
    """{plink_id: (kind, tier, guild_id)} for every Legends link that's set.

    A link whose server id is missing (0) is left out rather than guessed:
    posting one server's buyers to another is the failure to avoid.
    """
    home, ug = settings.DISCORD_GUILD_ID, settings.LEGENDS_UG_GUILD_ID
    candidates = (
        (settings.LEGENDS_L2_PAYMENT_LINK, storage.KIND_SUBSCRIBE, storage.TIER_L2, home),
        (settings.LEGENDS_L1_PAYMENT_LINK, storage.KIND_SUBSCRIBE, storage.TIER_L1, home),
        (settings.LEGENDS_UPGRADE_PAYMENT_LINK, storage.KIND_UPGRADE, None, home),
        (settings.LEGENDS_UG_PAYMENT_LINK, storage.KIND_SUBSCRIBE, storage.TIER_UG, ug),
    )
    return {
        link: (kind, tier, guild_id)
        for link, kind, tier, guild_id in candidates
        if link and guild_id
    }


def guild_ids() -> set[int]:
    """The servers that sell a Legends subscription."""
    return {
        guild_id
        for kind, _tier, guild_id in configured_links().values()
        if kind == storage.KIND_SUBSCRIBE
    }


def is_configured() -> bool:
    return bool(stripe_api.is_configured() and guild_ids())


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    """DB times are naive UTC; Stripe's are aware. Compare them as aware UTC."""
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _username(fields: dict) -> str | None:
    """The buyer's typed username: the expected key, else the only field there is."""
    if USERNAME_FIELD_KEY in fields:
        return fields[USERNAME_FIELD_KEY]
    if len(fields) == 1:
        return next(iter(fields.values()))
    return None


async def _price_for(payment_link_id: str) -> str:
    if payment_link_id not in _price_cache:
        _price_cache[payment_link_id] = await stripe_api.get_link_price(payment_link_id)
    return _price_cache[payment_link_id]


# --- ingest -------------------------------------------------------------------


async def _ingest(
    pool: asyncpg.Pool, link_id: str, kind: str, tier: str | None, guild_id: int, since: datetime
) -> int:
    """Store every new paid checkout on one link; returns how many were new."""
    records = await stripe_api.list_completed_checkouts(link_id, since)
    new = 0
    for record in records:
        if not record.paid:
            continue
        if kind == storage.KIND_SUBSCRIBE and not record.subscription_id:
            continue
        sub = record.subscription
        username = _username(record.custom_fields)
        paid_at = (sub.created if sub and sub.created else record.created) or _now()
        row = await storage.insert_purchase(
            pool,
            checkout_session_id=record.session_id,
            guild_id=guild_id,
            kind=kind,
            tier=tier,
            stripe_subscription_id=record.subscription_id if kind == storage.KIND_SUBSCRIBE else None,
            customer_id=record.customer_id or None,
            payer_name=record.name,
            email=record.email,
            discord_username=username[:100] if username else None,
            discord_username_norm=(normalize_username(username) or "")[:100] or None,
            amount_cents=record.amount_cents,
            paid_at=paid_at,
            status=sub.status if sub else None,
            current_period_end=sub.current_period_end if sub else None,
        )
        if row is not None:
            new += 1
            logger.info(
                "Legends %s recorded: session=%s sub=%s tier=%s",
                kind,
                record.session_id,
                record.subscription_id,
                tier,
            )
    return new


# --- align --------------------------------------------------------------------


async def _align(pool: asyncpg.Pool, row) -> None:
    """Put one new subscription's next charge on its cycle date.

    Safe to repeat: a subscription that already carries the bot's metadata
    marker (it was moved, then the bot crashed before saving that) is just
    recorded as done.
    """
    session_id = row["checkout_session_id"]
    sub_id = row["stripe_subscription_id"]
    try:
        live = await stripe_api.get_live_subscription(sub_id)
    except StripeApiError as exc:
        logger.warning("Couldn't read Legends subscription %s: %s", sub_id, exc)
        await storage.set_alignment(
            pool, session_id, state=storage.ALIGN_PENDING, cycle_target=None, error=str(exc)
        )
        return

    target = cycle_target(live.created or _aware(row["paid_at"]))
    common = {"status": live.status, "current_period_end": live.current_period_end}

    if live.metadata.get(META_CYCLE_END):
        try:
            target = datetime.fromisoformat(live.metadata[META_CYCLE_END])
        except ValueError:
            pass
        await storage.set_alignment(
            pool, session_id, state=storage.ALIGN_DONE, cycle_target=target, **common
        )
        return

    if live.status in TERMINAL_STATUSES:
        await storage.set_alignment(
            pool, session_id, state=storage.ALIGN_NOT_NEEDED, cycle_target=None, **common
        )
        return

    if live.current_period_end and abs(live.current_period_end - target) <= CYCLE_MATCH_TOLERANCE:
        await storage.set_alignment(
            pool, session_id, state=storage.ALIGN_DONE, cycle_target=target, **common
        )
        return

    if target - _now() < MIN_ALIGN_MARGIN:
        logger.error(
            "Legends subscription %s: cycle date %s passed before it could be aligned",
            sub_id,
            target.isoformat(),
        )
        await storage.set_alignment(
            pool,
            session_id,
            state=storage.ALIGN_TOO_LATE,
            cycle_target=target,
            error="its cycle date had already passed when the bot got to it",
            **common,
        )
        return

    try:
        live = await stripe_api.set_cycle_end(sub_id, target)
    except StripeApiError as exc:
        logger.warning("Couldn't align Legends subscription %s: %s", sub_id, exc)
        await storage.set_alignment(
            pool, session_id, state=storage.ALIGN_PENDING, cycle_target=target, error=str(exc)
        )
        return

    logger.info("Aligned Legends subscription %s to %s", sub_id, target.isoformat())
    await storage.set_alignment(
        pool,
        session_id,
        state=storage.ALIGN_DONE,
        cycle_target=target,
        status=live.status,
        current_period_end=live.current_period_end or target,
    )


# --- upgrade ------------------------------------------------------------------


async def _apply_upgrade(pool: asyncpg.Pool, row) -> None:
    """Switch the upgrader's subscription to L1, only when the match is unambiguous."""
    session_id = row["checkout_session_id"]
    matches = [
        m
        for m in await storage.find_live_subscriptions(
            pool, row["guild_id"], username_norm=row["discord_username_norm"], email=row["email"]
        )
        if m["tier"] in UPGRADABLE_TIERS
    ]
    if not matches:
        await storage.set_upgrade_result(pool, session_id, storage.UPGRADE_NO_MATCH)
        return
    if len(matches) > 1:
        await storage.set_upgrade_result(pool, session_id, storage.UPGRADE_AMBIGUOUS)
        return

    match = matches[0]
    sub_id = match["stripe_subscription_id"]
    if match["tier"] == storage.TIER_L1:
        await storage.set_upgrade_result(
            pool, session_id, storage.UPGRADE_ALREADY_L1, subscription_id=sub_id
        )
        return
    if not settings.LEGENDS_L1_PAYMENT_LINK:
        await storage.set_upgrade_result(
            pool,
            session_id,
            storage.UPGRADE_ERROR,
            subscription_id=sub_id,
            error="the L1 Payment Link isn't configured",
        )
        return

    try:
        l1_price = await _price_for(settings.LEGENDS_L1_PAYMENT_LINK)
        live = await stripe_api.get_live_subscription(sub_id)
        if live.price_id == l1_price:
            # Our own switch from a run that crashed before saving the result
            # carries this upgrade's session id; anything else was already L1.
            own = live.metadata.get(META_UPGRADED) == session_id
            await storage.set_tier(pool, sub_id, storage.TIER_L1)
            await storage.set_upgrade_result(
                pool,
                session_id,
                storage.UPGRADE_SWITCHED if own else storage.UPGRADE_ALREADY_L1,
                subscription_id=sub_id,
            )
            return
        if not live.item_id:
            raise StripeApiError(f"subscription {sub_id} has no items")
        await stripe_api.switch_price(sub_id, live.item_id, l1_price, marker=session_id)
    except StripeApiError as exc:
        logger.warning("Couldn't switch %s to L1: %s", sub_id, exc)
        await storage.set_upgrade_result(
            pool, session_id, storage.UPGRADE_ERROR, subscription_id=sub_id, error=str(exc)
        )
        return

    logger.info("Upgraded Legends subscription %s to L1 (session %s)", sub_id, session_id)
    await storage.set_tier(pool, sub_id, storage.TIER_L1)
    await storage.set_upgrade_result(
        pool, session_id, storage.UPGRADE_SWITCHED, subscription_id=sub_id
    )


async def _purchase_event(pool: asyncpg.Pool, row) -> LegendsEvent:
    row = dict(row)
    matches = await storage.find_live_subscriptions(
        pool, row["guild_id"], username_norm=row["discord_username_norm"], email=row["email"]
    )
    if row["kind"] == storage.KIND_UPGRADE:
        # Switched (or already L1): the one subscription it applied to. Otherwise
        # every candidate, so staff can see why it was ambiguous.
        if row["stripe_subscription_id"]:
            matches = [m for m in matches if m["stripe_subscription_id"] == row["stripe_subscription_id"]]
        return LegendsEvent(EVENT_UPGRADE, row["guild_id"], row, [dict(m) for m in matches])

    duplicates = [
        dict(m) for m in matches if m["checkout_session_id"] != row["checkout_session_id"]
    ]
    return LegendsEvent(EVENT_NEW, row["guild_id"], row, duplicates)


# --- entry points (scheduled) -------------------------------------------------


async def poll_legends(
    pool: asyncpg.Pool, *, lookback: timedelta = RECENT_LOOKBACK
) -> list[LegendsEvent]:
    """Find new purchases, align and upgrade them; return the alerts that are due.

    One link failing doesn't stop the others. Alerts are returned unclaimed:
    legends_alerts.py claims each one as it posts it, so an alert whose channel
    isn't set up yet is simply returned again next time.
    """
    if not is_configured():
        return []
    since = _now() - lookback

    # Subscribe links first, so an upgrade bought in the same minute as its
    # subscription can find it.
    links = sorted(configured_links().items(), key=lambda item: item[1][0] != storage.KIND_SUBSCRIBE)
    for link_id, (kind, tier, guild_id) in links:
        try:
            await _ingest(pool, link_id, kind, tier, guild_id, since)
        except StripeNotConfiguredError:
            return []
        except StripeApiError as exc:
            logger.warning("Couldn't list Legends checkouts for %s: %s", link_id, exc)

    for row in await storage.list_pending_alignment(pool):
        await _align(pool, row)
    for row in await storage.list_pending_upgrades(pool):
        await _apply_upgrade(pool, row)

    rows = await storage.list_unnotified(pool, since=_now() - FULL_LOOKBACK)
    return [await _purchase_event(pool, row) for row in rows]


async def refresh_legends(pool: asyncpg.Pool) -> list[LegendsEvent]:
    """Re-read every live Legends subscription; return lapse/cancel alerts that are due.

    Also runs a full-lookback poll, so purchases from a longer outage are found.
    """
    if not is_configured():
        return []
    events: list[LegendsEvent] = []
    for row in await storage.list_for_refresh(pool):
        sub_id = row["stripe_subscription_id"]
        try:
            live = await stripe_api.get_live_subscription(sub_id)
        except StripeNotConfiguredError:
            return events
        except StripeApiError as exc:
            logger.warning("Couldn't refresh Legends subscription %s: %s", sub_id, exc)
            continue

        updated = await storage.update_status(
            pool,
            sub_id,
            status=live.status,
            cancel_at_period_end=live.cancel_at_period_end,
            current_period_end=live.current_period_end,
        )
        if updated is None:
            continue
        if updated["status"] != row["status"]:
            logger.info("Legends subscription %s: %s -> %s", sub_id, row["status"], live.status)
        updated = dict(updated)
        if live.status == PAST_DUE and updated["lapse_notified_status"] != PAST_DUE:
            events.append(LegendsEvent(EVENT_PAYMENT_FAILED, updated["guild_id"], updated))
        elif live.status in ENDED_STATUSES and updated["lapse_notified_status"] != live.status:
            events.append(LegendsEvent(EVENT_ENDED, updated["guild_id"], updated))
        elif (
            live.cancel_at_period_end
            and live.status not in ENDED_STATUSES
            and updated["cancel_notified_at"] is None
        ):
            events.append(LegendsEvent(EVENT_CANCEL_SCHEDULED, updated["guild_id"], updated))

    events.extend(await poll_legends(pool, lookback=FULL_LOOKBACK))
    return events
