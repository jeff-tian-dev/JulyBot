"""Post Legends purchase events to a server's purchase-alert channel.

`render_event` is pure (event in, message text out) so the wording is testable
without Discord. `post_events` claims each event in the DB before sending it and
releases the claim if the send fails, so an alert is never posted twice and a
failed one is retried on the next poll.

**Only the configured staff roles are pinged.** The buyer is shown (as a
possible member match) but never notified: `AllowedMentions(users=False)`, and
their mention sits inside the embed anyway. Everything the buyer typed is shown
in a code span with backticks removed, so it can't break out into markdown or
mentions.
"""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from datetime import datetime, timezone
from types import SimpleNamespace

import asyncpg
import disnake

from modules.subscriptions import legends
from modules.subscriptions import legends_storage as storage

logger = logging.getLogger(__name__)

ALERT_COLOUR = 0xEC4899
WARN_COLOUR = 0xF59E0B
SEND_TIMEOUT_SECONDS = 30
# How many results Discord's member search returns when the cache misses.
MEMBER_SEARCH_LIMIT = 10
# Stripe error text goes into embed fields (1024 chars max); keep it well short.
MAX_ERROR_LENGTH = 300

_PINGING = {
    legends.EVENT_NEW,
    legends.EVENT_UPGRADE,
    legends.EVENT_PAYMENT_FAILED,
    legends.EVENT_ENDED,
}


def _code(text: str | None) -> str:
    if not text:
        return "*(not given)*"
    return f"`{text.replace('`', chr(39))[:100]}`"


def _when(value: datetime | None) -> str:
    """A Discord timestamp: shows in each viewer's own time zone, with the time."""
    if value is None:
        return "unknown"
    value = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
    return f"<t:{int(value.timestamp())}:f>"


def _error(row: dict) -> str:
    return (row.get("align_error") or "unknown error")[:MAX_ERROR_LENGTH]


def _money(cents: int | None) -> str:
    return f"${cents / 100:.2f}" if cents is not None else "unknown"


def _tier(row: dict) -> str:
    return legends.TIER_LABELS.get(row.get("tier"), "Legends Sub")


def find_member(guild: disnake.Guild | None, username_norm: str | None):
    """(member, exact) for a typed username, or (None, False).

    Exact means the Discord username matched. Otherwise a single member whose
    display name or nickname matches is offered, since buyers often type that.
    """
    # A channel fetched without the gateway cache carries only a bare
    # disnake.Object for its guild, with no member list: no match, not a crash.
    members = getattr(guild, "members", None) or []
    if not username_norm:
        return None, False
    for member in members:
        if member.name.lower() == username_norm:
            return member, True
    loose = [
        m
        for m in members
        if (m.global_name or "").lower() == username_norm or (m.nick or "").lower() == username_norm
    ]
    if len(loose) == 1:
        return loose[0], False
    return None, False


async def resolve_member(guild, username_norm: str | None):
    """find_member, falling back to Discord's member search when the cache misses.

    The live bot's member cache is normally complete, but a member can be
    missing from it (not chunked yet, or a guild fetched over REST only). The
    search is by username/nickname prefix; the same exact-then-loose rule then
    picks from its results.
    """
    match = find_member(guild, username_norm)
    if match[0] is not None or not username_norm or not hasattr(guild, "search_members"):
        return match
    try:
        results = await asyncio.wait_for(
            guild.search_members(username_norm, limit=MEMBER_SEARCH_LIMIT), SEND_TIMEOUT_SECONDS
        )
    except Exception:  # noqa: BLE001 — a failed search just means no match
        logger.warning("Member search for %r failed", username_norm)
        return None, False
    return find_member(SimpleNamespace(members=list(results)), username_norm)


def _discord_line(row: dict, match) -> str:
    member, exact = match
    line = _code(row.get("discord_username"))
    if member is None:
        return f"{line} · ⚠️ not found in the server"
    return f"{line} · {member.mention}" + ("" if exact else " (display name match)")


def _paid_fields(embed: disnake.Embed, row: dict) -> None:
    embed.add_field(
        name="Paid by",
        value=disnake.utils.escape_markdown(row.get("payer_name") or "unknown"),
        inline=True,
    )
    embed.add_field(name="Amount", value=_money(row.get("amount_cents")), inline=True)


def _new_embed(event: legends.LegendsEvent, match) -> disnake.Embed:
    row = event.row
    embed = disnake.Embed(title=f"🆕 New {_tier(row)}", colour=ALERT_COLOUR)
    embed.add_field(name="Discord", value=_discord_line(row, match), inline=False)
    _paid_fields(embed, row)

    state = row.get("align_state")
    if state == storage.ALIGN_DONE:
        next_charge = _when(row.get("cycle_target"))
    elif state == storage.ALIGN_TOO_LATE:
        next_charge = (
            f"⚠️ {_when(row.get('current_period_end'))} (not moved onto the cycle: "
            f"{_error(row)}; fix it in the Stripe Dashboard)"
        )
    elif state == storage.ALIGN_NOT_NEEDED:
        next_charge = "None (already canceled)"
    else:
        next_charge = f"⚠️ Not set yet ({_error(row) if row.get('align_error') else 'pending'}), retrying"
    embed.add_field(name="Next charge", value=next_charge, inline=False)

    if event.related:
        others = ", ".join(f"{_tier(r)} ({_code(r.get('discord_username'))})" for r in event.related[:5])
        embed.add_field(name="⚠️ Possible double purchase", value=f"Already has: {others}", inline=False)
        embed.colour = WARN_COLOUR
    return embed


def _upgrade_embed(event: legends.LegendsEvent, match) -> disnake.Embed:
    row = event.row
    result = row.get("upgrade_result")

    if result == storage.UPGRADE_SWITCHED:
        embed = disnake.Embed(title="⬆️ Upgraded to Legends Sub L1", colour=ALERT_COLOUR)
        embed.add_field(name="Discord", value=_discord_line(row, match), inline=False)
        _paid_fields(embed, row)
        target = event.related[0] if event.related else None
        if target:
            embed.add_field(name="Next charge", value=_when(target.get("current_period_end")), inline=False)
        return embed

    # Nothing changed in Stripe, so staff have to act: say what and where.
    embed = disnake.Embed(title="⚠️ Upgrade not applied", colour=WARN_COLOUR)
    reason = {
        storage.UPGRADE_NO_MATCH: "No L2/3 subscription matches this username or email.",
        storage.UPGRADE_AMBIGUOUS: "More than one subscription matches.",
        storage.UPGRADE_ALREADY_L1: "Already on L1.",
    }.get(result, f"Stripe refused the switch: {_error(row)}")
    if result != storage.UPGRADE_ALREADY_L1:
        reason += " Switch it to L1 in the Stripe Dashboard (no proration)."
    embed.add_field(name="Discord", value=_discord_line(row, match), inline=False)
    _paid_fields(embed, row)
    embed.add_field(name="Why", value=reason, inline=False)
    if result == storage.UPGRADE_AMBIGUOUS and event.related:
        embed.add_field(
            name="Matches",
            value="\n".join(f"{_tier(r)} — {_code(r.get('discord_username'))}" for r in event.related[:10]),
            inline=False,
        )
    return embed


def _lifecycle_embed(event: legends.LegendsEvent, match) -> disnake.Embed:
    row = event.row
    if event.kind == legends.EVENT_PAYMENT_FAILED:
        embed = disnake.Embed(title=f"💳 Renewal failed — {_tier(row)}", colour=WARN_COLOUR)
        extra = ("Status", "Stripe is retrying the card")
    elif event.kind == legends.EVENT_ENDED:
        embed = disnake.Embed(title=f"🛑 Ended — {_tier(row)}", colour=WARN_COLOUR)
        extra = ("Status", f"`{row.get('status')}`")
    else:
        embed = disnake.Embed(title=f"🗓️ Cancelled — {_tier(row)}", colour=ALERT_COLOUR)
        extra = ("Access ends", _when(row.get("current_period_end")))
    embed.add_field(name="Discord", value=_discord_line(row, match), inline=False)
    embed.add_field(name=extra[0], value=extra[1], inline=False)
    return embed


def render_event(
    event: legends.LegendsEvent, guild, role_ids: list[int], match=None
) -> tuple[str, disnake.Embed]:
    """(content, embed). Content carries the role pings and a one-line summary,
    since that's what shows in a notification. `match` is a (member, exact) pair
    from resolve_member; without one the guild's member cache is searched."""
    row = event.row
    if match is None:
        match = find_member(guild, row.get("discord_username_norm"))
    if event.kind == legends.EVENT_NEW:
        summary = f"New **{_tier(row)}** — {_code(row.get('discord_username'))}"
        embed = _new_embed(event, match)
    elif event.kind == legends.EVENT_UPGRADE:
        summary = f"Legends upgrade — {_code(row.get('discord_username'))}"
        embed = _upgrade_embed(event, match)
    else:
        summary = f"{_tier(row)} update — {_code(row.get('discord_username'))}"
        embed = _lifecycle_embed(event, match)

    pings = " ".join(f"<@&{rid}>" for rid in role_ids) if event.kind in _PINGING else ""
    return (f"{pings} {summary}".strip(), embed)


async def _claim(pool: asyncpg.Pool, event: legends.LegendsEvent) -> bool:
    row = event.row
    if event.kind in (legends.EVENT_NEW, legends.EVENT_UPGRADE):
        return await storage.claim_notification(pool, row["checkout_session_id"])
    if event.kind == legends.EVENT_CANCEL_SCHEDULED:
        return await storage.claim_cancel(pool, row["stripe_subscription_id"])
    return await storage.claim_lapse(pool, row["stripe_subscription_id"], row["status"])


async def _release(pool: asyncpg.Pool, event: legends.LegendsEvent) -> None:
    row = event.row
    if event.kind in (legends.EVENT_NEW, legends.EVENT_UPGRADE):
        await storage.release_notification(pool, row["checkout_session_id"])
    elif event.kind == legends.EVENT_CANCEL_SCHEDULED:
        await storage.release_cancel(pool, row["stripe_subscription_id"])
    else:
        await storage.release_lapse(pool, row["stripe_subscription_id"])


async def _alert_channel(bot, guild_id: int, channel_id: int):
    """The configured channel, only if it really belongs to that server."""
    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await asyncio.wait_for(bot.fetch_channel(channel_id), SEND_TIMEOUT_SECONDS)
        except (disnake.HTTPException, asyncio.TimeoutError):
            return None
    if getattr(getattr(channel, "guild", None), "id", None) != guild_id:
        return None
    return channel


async def post_events(pool: asyncpg.Pool, bot, events: list[legends.LegendsEvent]) -> dict:
    """Post each due event once. A server without an alert channel keeps its events for later."""
    summary = {"posted": 0, "waiting": 0, "errors": 0}
    by_guild: dict[int, list] = defaultdict(list)
    for event in events:
        by_guild[event.guild_id].append(event)

    for guild_id, guild_events in by_guild.items():
        config = await storage.get_alert_config(pool, guild_id)
        channel = None
        if config and config["channel_id"]:
            channel = await _alert_channel(bot, guild_id, config["channel_id"])
        if channel is None:
            summary["waiting"] += len(guild_events)
            continue
        role_ids = list(config["role_ids"] or [])
        guild = channel.guild
        if not hasattr(guild, "search_members"):
            # A channel fetched over REST has only a bare Object for its guild.
            try:
                guild = await asyncio.wait_for(bot.fetch_guild(guild_id), SEND_TIMEOUT_SECONDS)
            except Exception:  # noqa: BLE001 — best effort; the alert still posts without a match
                logger.warning("Couldn't fetch guild=%s for member lookup", guild_id)
        mentions = disnake.AllowedMentions(
            everyone=False, users=False, roles=[disnake.Object(rid) for rid in role_ids]
        )
        for event in guild_events:
            # Render BEFORE claiming: a claim taken and then abandoned by an
            # exception would lose the alert for good (it's never re-offered).
            try:
                match = await resolve_member(guild, event.row.get("discord_username_norm"))
                content, embed = render_event(event, guild, role_ids, match)
            except Exception:  # noqa: BLE001 — one bad row must not stop the rest
                logger.exception("Couldn't render Legends alert %s", event.kind)
                summary["errors"] += 1
                continue
            if not await _claim(pool, event):
                continue
            try:
                await asyncio.wait_for(
                    channel.send(content=content, embed=embed, allowed_mentions=mentions),
                    SEND_TIMEOUT_SECONDS,
                )
            except Exception as exc:  # noqa: BLE001 — any failure must release the claim
                logger.warning("Couldn't post Legends alert in guild=%s: %s", guild_id, exc)
                await _release(pool, event)
                summary["errors"] += 1
                continue
            summary["posted"] += 1
    return summary
