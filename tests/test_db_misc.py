"""Smaller storage modules against a real Postgres: links, feeds, server settings, base posts, welcome."""
from __future__ import annotations

from unittest.mock import AsyncMock

import asyncpg
import pytest

from database.models import create_tables
from modules.account_linker import linker
from modules.announce import base_storage
from modules.guild_config import modes
from modules.guild_config import storage as guild_storage
from modules.welcome import storage as welcome_storage
from modules.x_monitor import storage as x_storage
from tests.db import HOME_GUILD_ID

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

GUILD = 1
OTHER_GUILD = 2


# --- account links ----------------------------------------------------------------


@pytest.fixture
def player_exists(monkeypatch):
    monkeypatch.setattr(linker, "_lookup_player", AsyncMock(return_value=("ok", "Chief")))


async def test_admin_link_is_stored_unverified(db_pool, player_exists) -> None:
    result = await linker.admin_link_account(db_pool, 42, "2pp0jccl", admin_id=9)

    assert result["success"] and not result["already"]
    assert await linker.get_linked_accounts(db_pool, 42) == [
        {"discord_id": 42, "coc_tag": "#2PP0JCCL", "coc_name": "Chief", "verified": False}
    ]


async def test_admin_link_never_takes_or_downgrades_a_tag(db_pool, player_exists) -> None:
    await linker.admin_link_account(db_pool, 77, "#2PP0JCCL", admin_id=9)
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE users SET verified = TRUE WHERE coc_tag = '#2PP0JCCL'")

    stolen = await linker.admin_link_account(db_pool, 42, "#2PP0JCCL", admin_id=9)
    again = await linker.admin_link_account(db_pool, 77, "#2PP0JCCL", admin_id=9)

    assert (stolen["success"], stolen["holder_id"]) == (False, 77)
    assert (again["success"], again["already"], again["verified"]) == (True, True, True)
    assert (await linker.get_linked_accounts(db_pool, 77))[0]["verified"] is True


async def test_unlink_only_removes_your_own_link(db_pool, player_exists) -> None:
    await linker.admin_link_account(db_pool, 77, "#2PP0JCCL", admin_id=9)

    assert await linker.unlink_account(db_pool, discord_id=42, coc_tag="#2pp0jccl") is False
    assert await linker.unlink_account(db_pool, discord_id=77, coc_tag="#2pp0jccl") is True


async def test_account_dump_only_lists_the_given_members(db_pool, player_exists) -> None:
    await linker.admin_link_account(db_pool, 11, "#2PP", admin_id=9)
    await linker.admin_link_account(db_pool, 22, "#2PQ", admin_id=9)
    await linker.admin_link_account(db_pool, 33, "#2PR", admin_id=9)

    rows = await linker.get_all_accounts(db_pool, [11, 22])

    assert [(r["discord_id"], r["coc_tag"]) for r in rows] == [(11, "#2PP"), (22, "#2PQ")]


# --- X feed dedup -----------------------------------------------------------------


async def test_each_server_gets_every_tweet_once(db_pool) -> None:
    assert await x_storage.mark_tweets_seen(db_pool, GUILD, "u", [100, 101]) == [100, 101]
    assert await x_storage.mark_tweets_seen(db_pool, GUILD, "u", [100, 102]) == [102]
    assert await x_storage.mark_tweets_seen(db_pool, OTHER_GUILD, "u", [100]) == [100]


async def test_unmarking_lets_only_that_server_retry(db_pool) -> None:
    await x_storage.mark_tweets_seen(db_pool, GUILD, "u", [100])
    await x_storage.mark_tweets_seen(db_pool, OTHER_GUILD, "u", [100])

    await x_storage.unmark_tweet_seen(db_pool, GUILD, 100)

    assert await x_storage.mark_tweets_seen(db_pool, GUILD, "u", [100]) == [100]
    assert await x_storage.mark_tweets_seen(db_pool, OTHER_GUILD, "u", [100]) == []


async def test_watchdog_membership_is_tracked_per_server(db_pool) -> None:
    async with db_pool.acquire() as conn:
        insert = "INSERT INTO clan_membership (guild_id, coc_tag, in_clan) VALUES ($1, '#2PP', TRUE)"
        await conn.execute(insert, GUILD)
        await conn.execute(insert, OTHER_GUILD)
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(insert, GUILD)


# --- server settings --------------------------------------------------------------


async def test_an_unknown_server_has_nothing_set(db_pool) -> None:
    config = await guild_storage.get_guild_config(db_pool, GUILD)

    assert config["mod_log_channel_id"] is None and config["clan_watch_channel_id"] is None


async def test_legacy_env_config_is_copied_in_once(db_pool) -> None:
    await guild_storage.set_ping_role(db_pool, GUILD, "x", 999)  # set before the import: kept

    assert await guild_storage.import_legacy_config(
        db_pool, GUILD, mod_log_channel_id=11, clan_watch_channel_id=22, twitter_ping_role_id=33,
        youtube_ping_role_id=0, clan_tags=["2pp", "#2PP", "", "q0"],
    ) is True

    config = await guild_storage.get_guild_config(db_pool, GUILD)
    assert (config["mod_log_channel_id"], config["clan_watch_channel_id"]) == (11, 22)
    assert (config["twitter_ping_role_id"], config["youtube_ping_role_id"]) == (999, None)  # 0 means unset
    assert sorted(c["clan_tag"] for c in await guild_storage.list_clans(db_pool, GUILD)) == ["#2PP", "#Q0"]


async def test_a_value_cleared_after_the_import_stays_cleared(db_pool) -> None:
    await guild_storage.import_legacy_config(db_pool, GUILD, mod_log_channel_id=11)
    await guild_storage.set_channel(db_pool, GUILD, "mod_log_channel_id", None)

    assert await guild_storage.import_legacy_config(db_pool, GUILD, mod_log_channel_id=11) is False
    assert (await guild_storage.get_guild_config(db_pool, GUILD))["mod_log_channel_id"] is None


async def test_ping_roles_are_set_and_cleared_per_feed(db_pool) -> None:
    await guild_storage.set_ping_role(db_pool, GUILD, "youtube", 44)
    await guild_storage.set_ping_role(db_pool, GUILD, "x", 55)
    await guild_storage.set_ping_role(db_pool, GUILD, "youtube", None)

    config = await guild_storage.get_guild_config(db_pool, GUILD)
    assert (config["youtube_ping_role_id"], config["twitter_ping_role_id"]) == (None, 55)


async def test_clans_are_normalised_unique_and_grouped_per_server(db_pool) -> None:
    assert await guild_storage.add_clan(db_pool, GUILD, "2pp", "July", 5) is True
    assert await guild_storage.add_clan(db_pool, GUILD, "#2PP", "July", 5) is False
    await guild_storage.add_clan(db_pool, GUILD, "#Q0", None, 5)
    await guild_storage.add_clan(db_pool, OTHER_GUILD, "#2PP", None, 5)

    grouped = await guild_storage.clans_by_guild(db_pool)

    assert {g: sorted(tags) for g, tags in grouped.items()} == {GUILD: ["#2PP", "#Q0"], OTHER_GUILD: ["#2PP"]}
    assert await guild_storage.remove_clan(db_pool, GUILD, "2pp") is True
    assert await guild_storage.remove_clan(db_pool, GUILD, "2pp") is False


async def test_set_mode_keeps_the_old_enabled_flag_in_step(db_pool) -> None:
    await modes.set_mode(db_pool, GUILD, "x", modes.OFF)
    await modes.set_mode(db_pool, GUILD, "youtube", modes.TESTING)
    await modes.set_mode(db_pool, GUILD, "rollcall", modes.ON)

    config = await guild_storage.get_guild_config(db_pool, GUILD)
    assert (config["twitter_mode"], config["twitter_enabled"]) == ("off", False)
    assert (config["youtube_mode"], config["youtube_enabled"]) == ("testing", True)
    assert config["rollcall_mode"] == "on"


async def test_a_feed_paused_before_modes_existed_restarts_as_off(db_pool) -> None:
    async with db_pool.acquire() as conn:
        await conn.execute("INSERT INTO guild_settings (guild_id, twitter_enabled) VALUES ($1, FALSE)", GUILD)

    await create_tables(db_pool, HOME_GUILD_ID)

    config = await guild_storage.get_guild_config(db_pool, GUILD)
    assert (config["twitter_mode"], config["youtube_mode"], config["rollcall_mode"]) == ("off", "on", "off")


async def test_toggling_back_on_survives_a_restart(db_pool) -> None:
    await modes.set_mode(db_pool, GUILD, "x", "off")
    await modes.set_mode(db_pool, GUILD, "x", "on")

    await create_tables(db_pool, HOME_GUILD_ID)

    config = await guild_storage.get_guild_config(db_pool, GUILD)
    assert (config["twitter_mode"], config["twitter_enabled"]) == ("on", True)


# --- base posts -------------------------------------------------------------------


async def test_downloads_count_each_person_once(db_pool) -> None:
    post = await base_storage.create_base_post(db_pool, guild_id=GUILD, channel_id=5, author_id=9, link="https://example.com")

    await base_storage.record_download(db_pool, post["id"], 42)
    await base_storage.record_download(db_pool, post["id"], 42)
    count = await base_storage.record_download(db_pool, post["id"], 43)

    assert count == 2
    assert [r["user_id"] for r in await base_storage.list_downloaders(db_pool, post["id"])] == [42, 43]


async def test_deleting_a_post_takes_its_downloads_with_it(db_pool) -> None:
    post = await base_storage.create_base_post(db_pool, guild_id=GUILD, channel_id=5, author_id=9, link="https://example.com")
    await base_storage.record_download(db_pool, post["id"], 42)

    await base_storage.delete_base_post(db_pool, post["id"])

    assert await base_storage.count_downloads(db_pool, post["id"]) == 0


# --- welcome ----------------------------------------------------------------------


async def test_each_welcome_setter_leaves_the_other_settings_alone(db_pool) -> None:
    await welcome_storage.set_channel(db_pool, GUILD, 55)
    await welcome_storage.set_content(db_pool, GUILD, title="Hi {user}", body="Welcome", image="banner.png")
    await welcome_storage.set_mode(db_pool, GUILD, "off")
    await welcome_storage.set_channel(db_pool, GUILD, 66)

    config = await welcome_storage.get_config(db_pool, GUILD)
    assert (config["channel_id"], config["title"], config["body"], config["image"]) == (
        66, "Hi {user}", "Welcome", "banner.png"
    )
    assert (config["mode"], config["enabled"]) == ("off", False)
    assert await welcome_storage.get_config(db_pool, OTHER_GUILD) is None
