"""Unit tests for /welcome (modules.welcome + discord_bot.commands.welcome_commands)."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import disnake
import pytest

from discord_bot.commands import setup_commands, welcome_commands
from modules.welcome import storage, welcomer
from modules.welcome.welcomer import WelcomeError
from tests.helpers import fake_pool as _fake_pool

GUILD_ID = 7


def _perms(**overrides) -> SimpleNamespace:
    base = {"view_channel": True, "send_messages": True, "embed_links": True, "attach_files": True}
    base.update(overrides)
    return SimpleNamespace(**base)


def _guild(channel=None) -> MagicMock:
    guild = MagicMock()
    guild.id = GUILD_ID
    guild.name = "July"
    guild.member_count = 42
    guild.get_channel = MagicMock(side_effect=lambda cid: channel if channel and cid == channel.id else None)
    return guild


def _channel(guild=None, **perms) -> MagicMock:
    channel = MagicMock()
    channel.id = 55
    channel.mention = "<#55>"
    channel.guild = guild
    channel.permissions_for = MagicMock(return_value=_perms(**perms))
    channel.send = AsyncMock(return_value=MagicMock(id=999))
    return channel


def _member(guild, *, bot: bool = False) -> MagicMock:
    member = MagicMock()
    member.id = 123
    member.bot = bot
    member.mention = "<@123>"
    member.display_name = "Jeff"
    member.guild = guild
    member.display_avatar.url = "https://cdn.example/avatar.png"
    return member


# --- text ----------------------------------------------------------------------------


def test_placeholders_are_filled_and_other_braces_left_alone() -> None:
    member = _member(_guild())
    text = welcomer.fill("Hi {user} ({name}) — {server} has {count}. {unknown} {}", member)
    assert text == "Hi <@123> (Jeff) — July has 42. {unknown} {}"


def test_user_in_a_title_is_the_name_since_mentions_dont_render_there() -> None:
    member = _member(_guild())
    assert welcomer.fill("Welcome {user}", member, in_title=True) == "Welcome Jeff"


def test_defaults_are_used_only_when_nothing_is_set() -> None:
    assert welcomer.content_of(None) == (welcomer.DEFAULT_TITLE, welcomer.DEFAULT_BODY)
    assert welcomer.content_of({"title": None, "body": None}) == (
        welcomer.DEFAULT_TITLE,
        welcomer.DEFAULT_BODY,
    )
    assert welcomer.content_of({"title": "Hi", "body": None}) == ("Hi", "")


def test_validate_content_limits() -> None:
    assert welcomer.validate_content("  a   b ", "  body \n") == ("a b", "body")
    assert welcomer.validate_content("", "") == (None, None)
    with pytest.raises(WelcomeError):
        welcomer.validate_content("x" * (welcomer.MAX_TITLE_LENGTH + 1), None)
    with pytest.raises(WelcomeError):
        welcomer.validate_content(None, "x" * (welcomer.MAX_BODY_LENGTH + 1))


def test_build_welcome_pings_in_content_and_shows_avatar_and_banner() -> None:
    member = _member(_guild())
    content, embed = welcomer.build_welcome(member, {"title": "Hey {user}", "body": "Hi {user}"}, "banner.png")
    # The ping must be in content: a mention inside an embed never notifies.
    assert content == "<@123>"
    assert embed.title == "Hey Jeff"
    assert embed.description == "Hi <@123>"
    assert embed.thumbnail.url == "https://cdn.example/avatar.png"
    assert embed.image.url == "attachment://banner.png"
    assert embed.colour.value == welcomer.WELCOME_COLOUR


def test_build_welcome_caps_text_at_discords_embed_limits() -> None:
    guild = _guild()
    guild.name = "S" * 100
    member = _member(guild)
    config = {"title": "{server}" * 5, "body": "{server}" * 50}
    _content, embed = welcomer.build_welcome(member, config)
    assert len(embed.title) <= welcomer.EMBED_TITLE_LIMIT
    assert len(embed.description) <= welcomer.EMBED_DESCRIPTION_LIMIT


# --- banner --------------------------------------------------------------------------


def _attachment(filename="pic.png", content_type="image/png", size=10, data=b"img") -> MagicMock:
    att = MagicMock()
    att.filename = filename
    att.content_type = content_type
    att.size = size
    att.read = AsyncMock(return_value=data)
    return att


def test_check_image_rejects_non_images_and_big_files() -> None:
    welcomer.check_image(None)
    welcomer.check_image(_attachment())
    with pytest.raises(WelcomeError, match="supported image"):
        welcomer.check_image(_attachment("notes.txt", "text/plain"))
    with pytest.raises(WelcomeError, match="too big"):
        welcomer.check_image(_attachment(size=welcomer.MAX_IMAGE_BYTES + 1))


@pytest.mark.asyncio
async def test_banner_is_saved_replaced_loaded_and_removed(tmp_path) -> None:
    with patch.object(welcomer, "WELCOME_IMAGE_DIR", tmp_path):
        name = await welcomer.apply_banner(GUILD_ID, None, _attachment("a.png", data=b"one"), False)
        assert name == "banner.png"
        name = await welcomer.apply_banner(GUILD_ID, name, _attachment("b.jpg", "image/jpeg", data=b"two"), False)
        assert name == "banner.jpg"
        # Only one banner is kept per server.
        assert sorted(p.name for p in (tmp_path / str(GUILD_ID)).iterdir()) == ["banner.jpg"]

        file = await welcomer.load_banner(GUILD_ID, name)
        assert file.filename == "banner.jpg" and file.fp.read() == b"two"

        assert await welcomer.apply_banner(GUILD_ID, name, None, False) == name  # kept
        assert await welcomer.apply_banner(GUILD_ID, name, None, True) is None
        assert await welcomer.load_banner(GUILD_ID, name) is None


# --- sending -------------------------------------------------------------------------


def _pool_with(config: dict | None) -> MagicMock:
    conn = MagicMock()
    conn.fetchrow = AsyncMock(return_value=config)
    return _fake_pool(conn)


@pytest.mark.asyncio
async def test_send_welcome_pings_only_the_new_member() -> None:
    guild = _guild()
    channel = _channel(guild)
    guild.get_channel = MagicMock(return_value=channel)
    member = _member(guild)
    config = {"channel_id": 55, "enabled": True, "title": None, "body": None, "image": None}

    assert await welcomer.send_welcome(_pool_with(config), member) is not None

    kwargs = channel.send.await_args.kwargs
    assert kwargs["content"] == "<@123>"
    assert kwargs["embed"].title == "Welcome to July!"
    mentions = kwargs["allowed_mentions"]
    assert mentions.users == [member] and mentions.roles is False and mentions.everyone is False
    assert "file" not in kwargs


@pytest.mark.asyncio
async def test_send_welcome_attaches_the_banner(tmp_path) -> None:
    (tmp_path / str(GUILD_ID)).mkdir()
    (tmp_path / str(GUILD_ID) / "banner.png").write_bytes(b"img")
    guild = _guild()
    channel = _channel(guild)
    guild.get_channel = MagicMock(return_value=channel)
    config = {"channel_id": 55, "enabled": True, "title": "T", "body": "B", "image": "banner.png"}

    with patch.object(welcomer, "WELCOME_IMAGE_DIR", tmp_path):
        await welcomer.send_welcome(_pool_with(config), _member(guild))

    kwargs = channel.send.await_args.kwargs
    assert kwargs["file"].filename == "banner.png"
    assert kwargs["embed"].image.url == "attachment://banner.png"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config",
    [
        None,
        {"channel_id": None, "enabled": True},
        {"channel_id": 55, "enabled": False},
        {"channel_id": 999, "enabled": True},  # channel deleted
    ],
)
async def test_send_welcome_stays_quiet_when_it_shouldnt_post(config) -> None:
    guild = _guild()
    channel = _channel(guild)
    guild.get_channel = MagicMock(side_effect=lambda cid: channel if cid == 55 else None)
    assert await welcomer.send_welcome(_pool_with(config), _member(guild)) is None
    channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_bots_are_not_welcomed() -> None:
    pool = _pool_with({"channel_id": 55, "enabled": True})
    assert await welcomer.send_welcome(pool, _member(_guild(), bot=True)) is None
    pool.acquire.assert_not_called()


@pytest.mark.asyncio
async def test_a_failed_send_is_logged_not_raised() -> None:
    guild = _guild()
    channel = _channel(guild)
    channel.send = AsyncMock(side_effect=disnake.HTTPException(MagicMock(status=403), "nope"))
    guild.get_channel = MagicMock(return_value=channel)
    assert await welcomer.send_welcome(_pool_with({"channel_id": 55, "enabled": True}), _member(guild)) is None


def test_channel_problems_only_needs_attach_files_with_a_banner() -> None:
    channel = _channel(MagicMock(), attach_files=False)
    assert welcomer.channel_problems(channel, with_banner=False) == []
    assert welcomer.channel_problems(channel, with_banner=True) == ["Attach Files"]


# --- storage -------------------------------------------------------------------------


# --- cog -----------------------------------------------------------------------------


def _interaction(guild) -> MagicMock:
    inter = MagicMock()
    inter.guild = guild
    inter.response.send_message = AsyncMock()
    return inter


def _cog() -> welcome_commands.WelcomeCommands:
    bot = MagicMock()
    bot.pool = MagicMock()
    return welcome_commands.WelcomeCommands(bot)


@pytest.mark.asyncio
async def test_channel_command_refuses_a_channel_it_cant_post_in() -> None:
    guild = _guild()
    channel = _channel(guild, embed_links=False)
    inter = _interaction(guild)
    cog = _cog()
    with patch.object(storage, "get_config", AsyncMock(return_value=None)), patch.object(
        storage, "set_channel", AsyncMock()
    ) as set_channel:
        await cog.channel.callback(cog, inter, channel=channel)
    set_channel.assert_not_awaited()
    assert "Embed Links" in inter.response.send_message.await_args.args[0]


@pytest.mark.asyncio
async def test_channel_command_saves_and_mentions_when_welcomes_are_off() -> None:
    guild = _guild()
    channel = _channel(guild)
    inter = _interaction(guild)
    cog = _cog()
    with patch.object(storage, "get_config", AsyncMock(return_value={"enabled": False})), patch.object(
        storage, "set_channel", AsyncMock()
    ) as set_channel:
        await cog.channel.callback(cog, inter, channel=channel)
    assert set_channel.await_args.args[1:] == (GUILD_ID, 55)
    reply = inter.response.send_message.await_args.args[0]
    assert "<#55>" in reply and "/welcome toggle" in reply


async def _toggle(state: str, config: dict, test_channel_id=None) -> tuple[AsyncMock, str]:
    inter = _interaction(_guild())
    cog = _cog()
    with patch.object(storage, "set_mode", AsyncMock()) as set_mode, patch.object(
        storage, "get_config", AsyncMock(return_value=config)
    ), patch.object(
        welcome_commands.guild_storage,
        "get_guild_config",
        AsyncMock(return_value={"test_channel_id": test_channel_id}),
    ):
        await cog.toggle.callback(cog, inter, state=state)
    return set_mode, inter.response.send_message.await_args.args[0]


@pytest.mark.asyncio
async def test_toggle_on_without_a_channel_says_what_to_do() -> None:
    set_mode, reply = await _toggle("On", {"mode": "on", "channel_id": None})
    assert set_mode.await_args.args[1:] == (GUILD_ID, "on")
    assert "/welcome channel" in reply


@pytest.mark.asyncio
async def test_toggle_testing_names_the_test_channel_or_how_to_set_one() -> None:
    set_mode, reply = await _toggle("Testing", {"mode": "testing", "channel_id": 55}, 77)
    assert set_mode.await_args.args[1:] == (GUILD_ID, "testing")
    assert "<#77>" in reply and "without the ping" in reply
    _set_mode, reply = await _toggle("Testing", {"mode": "testing", "channel_id": 55}, None)
    assert "/setup testchannel" in reply


# --- testing mode --------------------------------------------------------------------


def test_mode_falls_back_to_the_enabled_flag_for_rows_without_one() -> None:
    assert welcomer.mode_of(None) == "on"
    assert welcomer.mode_of({"enabled": False}) == "off"
    assert welcomer.mode_of({"enabled": True, "mode": None}) == "on"
    assert welcomer.mode_of({"enabled": True, "mode": "testing"}) == "testing"


@pytest.mark.asyncio
async def test_set_mode_keeps_enabled_in_step() -> None:
    conn = MagicMock()
    conn.execute = AsyncMock()
    await storage.set_mode(_fake_pool(conn), GUILD_ID, "testing")
    assert conn.execute.await_args.args[1:] == (GUILD_ID, "testing", True)
    await storage.set_mode(_fake_pool(conn), GUILD_ID, "off")
    assert conn.execute.await_args.args[1:] == (GUILD_ID, "off", False)
    with pytest.raises(ValueError):
        await storage.set_mode(_fake_pool(conn), GUILD_ID, "maybe")


@pytest.mark.asyncio
async def test_testing_posts_in_the_test_channel_without_a_ping() -> None:
    guild = _guild()
    real = _channel(guild)
    test = _channel(guild)
    test.id = 77
    guild.get_channel = MagicMock(side_effect=lambda cid: {55: real, 77: test}.get(cid))
    config = {"channel_id": 55, "mode": "testing", "title": None, "body": None, "image": None}

    with patch.object(
        welcomer.guild_storage, "get_guild_config", AsyncMock(return_value={"test_channel_id": 77})
    ):
        assert await welcomer.send_welcome(_pool_with(config), _member(guild)) is not None

    real.send.assert_not_awaited()
    kwargs = test.send.await_args.kwargs
    assert kwargs["content"] == "@Jeff"
    mentions = kwargs["allowed_mentions"]
    assert mentions.users is False and mentions.roles is False and mentions.everyone is False
    assert kwargs["embed"].title == "Welcome to July!"


@pytest.mark.asyncio
async def test_testing_without_a_test_channel_posts_nothing() -> None:
    guild = _guild()
    real = _channel(guild)
    guild.get_channel = MagicMock(return_value=real)
    config = {"channel_id": 55, "mode": "testing"}
    with patch.object(
        welcomer.guild_storage, "get_guild_config", AsyncMock(return_value={"test_channel_id": None})
    ):
        assert await welcomer.send_welcome(_pool_with(config), _member(guild)) is None
    # Never falls back to the real welcome channel.
    real.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_join_listener_never_raises() -> None:
    cog = _cog()
    with patch.object(welcomer, "send_welcome", AsyncMock(side_effect=RuntimeError("boom"))):
        await cog.on_member_join(_member(_guild()))


# --- /setup status -------------------------------------------------------------------


def test_status_shows_the_welcome_section() -> None:
    guild = _guild()
    channel = _channel(guild)
    guild.get_channel = MagicMock(side_effect=lambda cid: channel if cid == 55 else None)
    guild.get_role = MagicMock(return_value=None)

    with patch.object(setup_commands, "settings", SimpleNamespace(X_COOKIES="")):
        unset = setup_commands.build_status_embed(guild, {}, [])
        on = setup_commands.build_status_embed(
            guild, {}, [], welcome={"channel_id": 55, "enabled": True}
        )
        off = setup_commands.build_status_embed(
            guild, {}, [], welcome={"channel_id": 55, "enabled": False}
        )

    def field(embed, prefix):
        return next(f for f in embed.fields if f.name.startswith(prefix))

    assert field(unset, "Welcome").value == "Channel: ➖ not set · `/welcome channel`"
    assert field(on, "Welcome").name == "Welcome · 🟢 On"
    assert field(on, "Welcome").value == "Channel: ✅ <#55>"
    assert field(off, "Welcome").name == "Welcome · ⚪ Off"


def test_status_flags_welcome_testing_without_a_test_channel() -> None:
    guild = _guild()
    guild.get_role = MagicMock(return_value=None)
    with patch.object(setup_commands, "settings", SimpleNamespace(X_COOKIES="")):
        embed = setup_commands.build_status_embed(
            guild, {}, [], welcome={"channel_id": None, "mode": "testing"}
        )
    fields = {f.name: f.value for f in embed.fields}
    assert "Welcome · 🧪 Testing" in fields
    # The welcome channel itself isn't needed while testing.
    assert fields["Welcome · 🧪 Testing"].startswith("Channel: ➖")
    assert "Test channel: ⚠️ needed for Welcome" in fields["General"]
