"""Legends subscriptions: cycle math, Stripe parsing/writes, alert rendering and posting.

No database (see test_db_legends.py for the poll/refresh flow against Postgres)
and no network: Stripe SDK calls are patched, and their fixtures are real
StripeObjects so a missing `.to_dict()` can't hide.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import disnake
import pytest
import stripe
from stripe._stripe_object import StripeObject

from discord_bot.commands import managesub_commands
from modules.subscriptions import legends, legends_alerts, stripe_api
from modules.subscriptions import legends_storage as storage

UTC = timezone.utc
ANCHOR = datetime(2026, 11, 30, 5, tzinfo=UTC)
DAY = timedelta(days=1)


def _obj(data: dict) -> StripeObject:
    return StripeObject.construct_from(data, "sk_test_stub")


# --- cycle math -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("paid_at", "expected"),
    [
        # The worked examples confirmed with the user (2026-11-29).
        (datetime(2026, 12, 10, 12, tzinfo=UTC), datetime(2026, 12, 28, 5, tzinfo=UTC)),
        (datetime(2026, 12, 23, 12, tzinfo=UTC), datetime(2027, 1, 25, 5, tzinfo=UTC)),
        (datetime(2026, 11, 29, 12, tzinfo=UTC), datetime(2026, 12, 28, 5, tzinfo=UTC)),
        # Long before the anchor still lands on a cycle date.
        (datetime(2026, 11, 1, 12, tzinfo=UTC), datetime(2026, 11, 30, 5, tzinfo=UTC)),
        # Exactly on a cycle instant: the next one is a full period away.
        (ANCHOR, ANCHOR + legends.PERIOD),
        # Far future: still on the 28-day grid, still 05:00 UTC (no DST drift).
        (datetime(2027, 7, 1, tzinfo=UTC), datetime(2027, 7, 12, 5, tzinfo=UTC)),
    ],
)
def test_cycle_target(paid_at, expected) -> None:
    assert legends.cycle_target(paid_at, ANCHOR) == expected


def test_exactly_seven_days_left_is_a_normal_purchase() -> None:
    """Confirmed: only strictly less than a week skips a cycle."""
    next_cycle = datetime(2026, 12, 28, 5, tzinfo=UTC)
    assert legends.cycle_target(next_cycle - legends.MIN_LEAD, ANCHOR) == next_cycle
    just_under = next_cycle - legends.MIN_LEAD + timedelta(seconds=1)
    assert legends.cycle_target(just_under, ANCHOR) == next_cycle + legends.PERIOD


def test_every_target_is_on_the_grid_and_at_least_a_week_out() -> None:
    paid_at = datetime(2026, 11, 2, tzinfo=UTC)
    while paid_at < datetime(2027, 3, 1, tzinfo=UTC):
        target = legends.cycle_target(paid_at, ANCHOR)
        assert (target - ANCHOR) % legends.PERIOD == timedelta(0)
        assert legends.MIN_LEAD <= target - paid_at <= legends.PERIOD + legends.MIN_LEAD
        paid_at += timedelta(hours=7, minutes=13)


def test_naive_times_are_read_as_utc() -> None:
    aware = datetime(2026, 12, 10, 12, tzinfo=UTC)
    assert legends.cycle_target(aware.replace(tzinfo=None), ANCHOR) == legends.cycle_target(aware, ANCHOR)


def test_anchor_setting_is_parsed_as_utc() -> None:
    with patch.object(legends, "settings", SimpleNamespace(LEGENDS_CYCLE_ANCHOR="2026-11-30T00:00:00-05:00")):
        assert legends.cycle_anchor() == ANCHOR


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Foo_Bar", "foo_bar"),
        ("  @foo.bar ", "foo.bar"),
        ("Foo#1234", "foo"),
        ("foo#0", "foo"),
        ("", None),
        ("@", None),
        (None, None),
    ],
)
def test_normalize_username(raw, expected) -> None:
    assert legends.normalize_username(raw) == expected


def test_ug_only_is_configured_without_the_home_server_links() -> None:
    config = SimpleNamespace(
        DISCORD_GUILD_ID=1,
        LEGENDS_L2_PAYMENT_LINK="",
        LEGENDS_L1_PAYMENT_LINK="",
        LEGENDS_UPGRADE_PAYMENT_LINK="",
        LEGENDS_UG_PAYMENT_LINK="plink_ug",
        LEGENDS_UG_GUILD_ID=2,
    )
    with patch.object(legends, "settings", config), patch.object(stripe_api, "is_configured", return_value=True):
        assert legends.configured_links() == {"plink_ug": (storage.KIND_SUBSCRIBE, storage.TIER_UG, 2)}
        assert legends.guild_ids() == {2}
        assert legends.is_configured()


def test_username_falls_back_to_the_only_custom_field() -> None:
    assert legends._username({"discordusername": "a"}) == "a"
    assert legends._username({"somethingelse": "b"}) == "b"
    assert legends._username({"x": "1", "y": "2"}) is None


# --- stripe_api ------------------------------------------------------------------


def _session(**overrides) -> dict:
    data = {
        "id": "cs_1",
        "mode": "subscription",
        "payment_status": "paid",
        "created": 1796000000,
        "customer": "cus_1",
        "customer_details": {"name": "Jane Doe", "email": "jane@example.com"},
        "amount_total": 2000,
        "payment_link": "plink_l2",
        "custom_fields": [
            {"key": "discordusername", "type": "text", "label": {}, "text": {"value": "Jane_D"}}
        ],
        "subscription": {
            "id": "sub_1",
            "status": "active",
            "created": 1796000100,
            "cancel_at_period_end": False,
            "customer": "cus_1",
            "metadata": {},
            "items": {
                "data": [
                    {"id": "si_1", "current_period_end": 1798419300, "price": {"id": "price_l2"}}
                ]
            },
        },
    }
    data.update(overrides)
    return data


def _listing(*items) -> MagicMock:
    listing = MagicMock()
    listing.auto_paging_iter.return_value = iter([_obj(i) for i in items])
    return listing


@pytest.fixture
def stripe_key():
    with patch.object(stripe_api, "settings", SimpleNamespace(STRIPE_SECRET_KEY="sk_test_x")):
        yield


@pytest.mark.asyncio
async def test_completed_checkouts_are_parsed_with_their_subscription(stripe_key) -> None:
    since = datetime(2026, 12, 1, tzinfo=UTC)
    with patch.object(stripe.checkout.Session, "list", return_value=_listing(_session())) as listed:
        [record] = await stripe_api.list_completed_checkouts("plink_l2", since)

    kwargs = listed.call_args.kwargs
    assert kwargs["payment_link"] == "plink_l2"
    assert kwargs["status"] == "complete"
    assert kwargs["created"] == {"gte": int(since.timestamp())}
    assert kwargs["expand"] == ["data.subscription"]

    assert record.paid and record.mode == "subscription"
    assert record.custom_fields == {"discordusername": "Jane_D"}
    assert record.subscription_id == "sub_1"
    sub = record.subscription
    assert sub.item_id == "si_1" and sub.price_id == "price_l2"
    # In API "dahlia" the period end lives on the item, not the subscription.
    assert sub.current_period_end == datetime.fromtimestamp(1798419300, UTC)
    assert sub.created == datetime.fromtimestamp(1796000100, UTC)


@pytest.mark.asyncio
async def test_an_unexpanded_subscription_still_yields_its_id(stripe_key) -> None:
    with patch.object(stripe.checkout.Session, "list", return_value=_listing(_session(subscription="sub_9"))):
        [record] = await stripe_api.list_completed_checkouts("plink_l2", datetime.now(UTC))
    assert record.subscription_id == "sub_9" and record.subscription is None


@pytest.mark.asyncio
async def test_set_cycle_end_moves_the_date_without_prorating(stripe_key) -> None:
    target = datetime(2026, 12, 28, 5, tzinfo=UTC)
    returned = _obj(_session()["subscription"])
    with patch.object(stripe.Subscription, "modify", return_value=returned) as modify:
        await stripe_api.set_cycle_end("sub_1", target)

    modify.assert_called_once_with(
        "sub_1",
        trial_end=int(target.timestamp()),
        proration_behavior="none",
        metadata={stripe_api.META_CYCLE_END: "2026-12-28T05:00:00+00:00"},
    )


@pytest.mark.asyncio
async def test_switch_price_keeps_the_item_and_prorates_nothing(stripe_key) -> None:
    returned = _obj(_session()["subscription"])
    with patch.object(stripe.Subscription, "modify", return_value=returned) as modify:
        await stripe_api.switch_price("sub_1", "si_1", "price_l1", marker="cs_up")
    args, kwargs = modify.call_args
    assert args == ("sub_1",)
    assert kwargs["items"] == [{"id": "si_1", "price": "price_l1"}]
    assert kwargs["proration_behavior"] == "none"
    assert kwargs["metadata"] == {stripe_api.META_UPGRADED: "cs_up"}


@pytest.mark.asyncio
async def test_stripe_errors_become_stripe_api_error(stripe_key) -> None:
    with patch.object(stripe.Subscription, "modify", side_effect=stripe.error.InvalidRequestError("no", "x")):
        with pytest.raises(stripe_api.StripeApiError):
            await stripe_api.set_cycle_end("sub_1", datetime(2026, 12, 28, tzinfo=UTC))


@pytest.mark.asyncio
async def test_link_price_is_read_from_its_line_item(stripe_key) -> None:
    items = _obj({"data": [{"id": "li_1", "price": {"id": "price_l1"}}]})
    with patch.object(stripe.PaymentLink, "list_line_items", return_value=items):
        assert await stripe_api.get_link_price("plink_l1") == "price_l1"


# --- rendering -------------------------------------------------------------------


def _member(name, global_name=None, nick=None, member_id=77):
    m = MagicMock()
    m.name, m.global_name, m.nick = name, global_name, nick
    m.mention = f"<@{member_id}>"
    return m


def _guild(*members, guild_id=1):
    return SimpleNamespace(id=guild_id, members=list(members))


def _row(**overrides) -> dict:
    row = {
        "checkout_session_id": "cs_1",
        "guild_id": 1,
        "kind": storage.KIND_SUBSCRIBE,
        "tier": storage.TIER_L1,
        "stripe_subscription_id": "sub_1",
        "payer_name": "Jane *Doe*",
        "email": "jane@example.com",
        "discord_username": "Jane_D",
        "discord_username_norm": "jane_d",
        "amount_cents": 3500,
        "paid_at": datetime(2026, 12, 10, 12),
        "align_state": storage.ALIGN_DONE,
        "cycle_target": datetime(2026, 12, 28, 5),
        "align_error": None,
        "upgrade_result": None,
        "status": "trialing",
        "current_period_end": datetime(2026, 12, 28, 5),
    }
    row.update(overrides)
    return row


def _text(embed: disnake.Embed) -> str:
    return " ".join([embed.title or ""] + [f"{f.name} {f.value}" for f in embed.fields])


def test_new_purchase_pings_roles_and_names_the_member_without_pinging_them() -> None:
    event = legends.LegendsEvent(legends.EVENT_NEW, 1, _row())
    content, embed = legends_alerts.render_event(event, _guild(_member("jane_d")), [10, 11])

    assert content.startswith("<@&10> <@&11> ")
    assert "Legends Sub L1" in content and "`Jane_D`" in content
    text = _text(embed)
    assert "`Jane_D` · <@77>" in text and "display name" not in text
    assert "<t:1798434000:f>" in text  # Dec 28 05:00 UTC, shown in each viewer's zone
    assert "Jane \\*Doe\\*" in text  # payer name can't inject markdown
    assert "jane@example.com" not in text + content  # email stays out of the channel


def test_typed_username_cannot_break_out_of_its_code_span() -> None:
    event = legends.LegendsEvent(
        legends.EVENT_NEW, 1, _row(discord_username="`@everyone`", discord_username_norm="@everyone")
    )
    content, _ = legends_alerts.render_event(event, _guild(), [])
    assert content == "New **Legends Sub L1** — `'@everyone'`"


def test_a_new_purchase_shows_only_the_facts() -> None:
    """Asked for 2026-11-29: who, paid by, amount, next charge — no extra notes."""
    row = _row(paid_at=datetime(2026, 12, 23, 12), cycle_target=datetime(2027, 1, 25, 5))
    _, embed = legends_alerts.render_event(legends.LegendsEvent(legends.EVENT_NEW, 1, row), _guild(), [])
    assert [f.name for f in embed.fields] == ["Discord", "Paid by", "Amount", "Next charge"]
    assert embed.fields[-1].value == "<t:1800853200:f>"
    assert embed.footer.text is None


def test_unaligned_and_too_late_purchases_warn() -> None:
    pending = _row(align_state=storage.ALIGN_PENDING, align_error="rate limited")
    _, embed = legends_alerts.render_event(legends.LegendsEvent(legends.EVENT_NEW, 1, pending), _guild(), [])
    assert "Not set yet (rate limited)" in _text(embed)

    late = _row(align_state=storage.ALIGN_TOO_LATE, align_error="its cycle date had already passed")
    _, embed = legends_alerts.render_event(legends.LegendsEvent(legends.EVENT_NEW, 1, late), _guild(), [])
    assert "fix it in the Stripe Dashboard" in _text(embed)


def test_a_double_purchase_is_flagged() -> None:
    event = legends.LegendsEvent(legends.EVENT_NEW, 1, _row(), [_row(tier=storage.TIER_L2, checkout_session_id="cs_0")])
    _, embed = legends_alerts.render_event(event, _guild(), [])
    assert "Possible double purchase" in _text(embed)


def test_member_lookup_prefers_username_and_refuses_ambiguous_display_names() -> None:
    exact = _member("jane_d", member_id=1)
    loose = _member("someone", global_name="Jane_D", member_id=2)
    assert legends_alerts.find_member(_guild(loose, exact), "jane_d") == (exact, True)
    assert legends_alerts.find_member(_guild(loose), "jane_d") == (loose, False)
    twin = _member("other", nick="jane_d", member_id=3)
    assert legends_alerts.find_member(_guild(loose, twin), "jane_d") == (None, False)


def test_a_guild_without_a_member_list_renders_without_a_match() -> None:
    """A channel fetched over REST only carries a bare Object for its guild."""
    event = legends.LegendsEvent(legends.EVENT_NEW, 1, _row())
    _, embed = legends_alerts.render_event(event, disnake.Object(1), [])
    assert "not found in the server" in _text(embed)


@pytest.mark.asyncio
async def test_a_member_missing_from_the_cache_is_found_by_search() -> None:
    found = _member("jane_d", member_id=5)
    guild = SimpleNamespace(id=1, members=[], search_members=AsyncMock(return_value=[found]))
    assert await legends_alerts.resolve_member(guild, "jane_d") == (found, True)
    guild.search_members.assert_awaited_once_with("jane_d", limit=legends_alerts.MEMBER_SEARCH_LIMIT)


@pytest.mark.asyncio
async def test_a_failed_member_search_is_just_no_match() -> None:
    guild = SimpleNamespace(id=1, members=[], search_members=AsyncMock(side_effect=disnake.HTTPException(MagicMock(status=500), "x")))
    assert await legends_alerts.resolve_member(guild, "jane_d") == (None, False)


@pytest.mark.parametrize(
    ("result", "phrase"),
    [
        (storage.UPGRADE_SWITCHED, "Upgraded to Legends Sub L1"),
        (storage.UPGRADE_NO_MATCH, "No L2/3 subscription matches"),
        (storage.UPGRADE_AMBIGUOUS, "More than one subscription matches"),
        (storage.UPGRADE_ALREADY_L1, "Already on L1"),
        (storage.UPGRADE_ERROR, "Stripe refused the switch"),
    ],
)
def test_upgrade_outcomes_are_explained(result, phrase) -> None:
    row = _row(kind=storage.KIND_UPGRADE, tier=None, upgrade_result=result, align_state=None)
    event = legends.LegendsEvent(legends.EVENT_UPGRADE, 1, row, [_row()])
    content, embed = legends_alerts.render_event(event, _guild(), [10])
    assert content.startswith("<@&10>")
    assert phrase in _text(embed)


def test_cancellation_is_posted_without_a_ping_but_failures_ping() -> None:
    cancel = legends.LegendsEvent(legends.EVENT_CANCEL_SCHEDULED, 1, _row(cancel_at_period_end=True))
    content, embed = legends_alerts.render_event(cancel, _guild(), [10])
    assert "<@&10>" not in content and "Access ends" in _text(embed)

    for kind in (legends.EVENT_PAYMENT_FAILED, legends.EVENT_ENDED):
        content, _ = legends_alerts.render_event(legends.LegendsEvent(kind, 1, _row(status="past_due")), _guild(), [10])
        assert content.startswith("<@&10>")


# --- posting ---------------------------------------------------------------------


def _channel(guild_id=1):
    channel = MagicMock()
    channel.guild = _guild(guild_id=guild_id)
    channel.send = AsyncMock()
    return channel


def _bot(channel):
    bot = MagicMock()
    bot.get_channel = MagicMock(return_value=channel)
    bot.fetch_channel = AsyncMock(side_effect=disnake.NotFound(MagicMock(status=404), "gone"))
    bot.fetch_guild = AsyncMock(side_effect=disnake.NotFound(MagicMock(status=404), "gone"))
    return bot


@pytest.fixture
def alert_storage():
    with patch.object(storage, "get_alert_config", AsyncMock(return_value={"channel_id": 5, "role_ids": [10]})), \
         patch.object(storage, "claim_notification", AsyncMock(return_value=True)) as claim, \
         patch.object(storage, "release_notification", AsyncMock()) as release:
        yield SimpleNamespace(claim=claim, release=release)


@pytest.mark.asyncio
async def test_post_claims_then_sends_with_only_role_mentions(alert_storage) -> None:
    channel = _channel()
    summary = await legends_alerts.post_events(
        MagicMock(), _bot(channel), [legends.LegendsEvent(legends.EVENT_NEW, 1, _row())]
    )

    assert summary == {"posted": 1, "waiting": 0, "errors": 0}
    alert_storage.claim.assert_awaited_once()
    mentions = channel.send.call_args.kwargs["allowed_mentions"]
    assert mentions.users is False and mentions.everyone is False
    assert [r.id for r in mentions.roles] == [10]


@pytest.mark.asyncio
async def test_a_failed_send_releases_the_claim_for_a_retry(alert_storage) -> None:
    channel = _channel()
    channel.send.side_effect = disnake.HTTPException(MagicMock(status=500), "boom")
    summary = await legends_alerts.post_events(
        MagicMock(), _bot(channel), [legends.LegendsEvent(legends.EVENT_NEW, 1, _row())]
    )
    assert summary["errors"] == 1
    alert_storage.release.assert_awaited_once()
    assert alert_storage.release.call_args.args[1] == "cs_1"


@pytest.mark.asyncio
async def test_an_alert_that_cannot_be_rendered_is_never_claimed(alert_storage) -> None:
    """Claiming first and then crashing would lose the alert permanently."""
    channel = _channel()
    with patch.object(legends_alerts, "render_event", side_effect=RuntimeError("bad row")):
        summary = await legends_alerts.post_events(
            MagicMock(), _bot(channel), [legends.LegendsEvent(legends.EVENT_NEW, 1, _row())]
        )
    assert summary["errors"] == 1
    alert_storage.claim.assert_not_awaited()
    channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unexpected_send_error_still_releases_the_claim(alert_storage) -> None:
    channel = _channel()
    channel.send.side_effect = RuntimeError("anything")
    await legends_alerts.post_events(
        MagicMock(), _bot(channel), [legends.LegendsEvent(legends.EVENT_NEW, 1, _row())]
    )
    alert_storage.release.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_already_claimed_event_is_not_sent_again(alert_storage) -> None:
    alert_storage.claim.return_value = False
    channel = _channel()
    await legends_alerts.post_events(MagicMock(), _bot(channel), [legends.LegendsEvent(legends.EVENT_NEW, 1, _row())])
    channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_channel_or_another_servers_channel_keeps_the_event_waiting(alert_storage) -> None:
    event = legends.LegendsEvent(legends.EVENT_NEW, 1, _row())

    alert_storage_none = AsyncMock(return_value=None)
    with patch.object(storage, "get_alert_config", alert_storage_none):
        summary = await legends_alerts.post_events(MagicMock(), _bot(_channel()), [event])
    assert summary["waiting"] == 1

    foreign = _channel(guild_id=999)
    summary = await legends_alerts.post_events(MagicMock(), _bot(foreign), [event])
    assert summary["waiting"] == 1
    foreign.send.assert_not_awaited()
    alert_storage.claim.assert_not_awaited()


# --- /managesub ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_managesub_shows_the_portal_link_privately() -> None:
    with patch.object(managesub_commands, "settings", SimpleNamespace(STRIPE_PORTAL_URL="https://billing.stripe.com/p/login/x")):
        reply = managesub_commands.build_managesub_reply()
    assert reply["ephemeral"] is True
    [button] = reply["view"].children
    assert button.url == "https://billing.stripe.com/p/login/x"


def test_managesub_without_a_portal_says_to_ask_staff() -> None:
    with patch.object(managesub_commands, "settings", SimpleNamespace(STRIPE_PORTAL_URL="")):
        reply = managesub_commands.build_managesub_reply()
    assert reply == {
        "content": "Subscription management isn't set up yet — ask a staff member.",
        "ephemeral": True,
    }
