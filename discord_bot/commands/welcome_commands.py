"""/welcome — ping new members and post an embed in a set channel.

Thin Cog layer: the listener and commands call modules.welcome and format the
reply. Admin-only; everything is per server.
"""
from __future__ import annotations

import logging

import disnake
from disnake.ext import commands

from modules.guild_config import modes
from modules.guild_config import storage as guild_storage
from modules.tickets.render import expand_custom_emojis
from modules.welcome import storage, welcomer
from modules.welcome.welcomer import WelcomeError

logger = logging.getLogger(__name__)

ADMIN_PERMS = disnake.Permissions(administrator=True)
NO_PINGS = disnake.AllowedMentions.none()
MODAL_TIMEOUT_SECONDS = 1800
STATE_CHOICES = {"On": modes.ON, "Testing": modes.TESTING, "Off": modes.OFF}


def _usable_emojis(bot, guild) -> list:
    """Custom emojis the bot can post, this server's first (so :name: works without Nitro)."""
    return list(guild.emojis) + [e for e in bot.emojis if e.guild_id != guild.id]


async def _test_channel_id(pool, guild_id: int) -> int | None:
    return (await guild_storage.get_guild_config(pool, guild_id)).get(modes.TEST_CHANNEL_COLUMN)


def where_it_posts(config: dict | None, test_channel_id: int | None) -> str:
    """One line on where welcomes go right now, and the fix if they go nowhere."""
    mode = welcomer.mode_of(config)
    if mode == modes.OFF:
        return "welcomes are off — `/welcome toggle`"
    if mode == modes.TESTING:
        if not test_channel_id:
            return "testing, but no test channel — `/setup testchannel`"
        return f"testing — posts in <#{test_channel_id}> without the ping"
    channel_id = (config or {}).get("channel_id")
    if not channel_id:
        return "no channel yet — `/welcome channel`"
    return f"posts in <#{channel_id}>"


async def _send_preview(inter: disnake.Interaction, config: dict | None) -> None:
    """Show the admin the welcome as it would look for them, without pinging anyone."""
    config = config or {}
    pool = inter.bot.pool
    test_channel_id = await _test_channel_id(pool, inter.guild.id)
    banner = await welcomer.load_banner(inter.guild.id, config.get("image"))
    content, embed = welcomer.build_welcome(
        inter.author,
        config,
        banner.filename if banner else None,
        ping=welcomer.mode_of(config) != modes.TESTING,
    )
    where = where_it_posts(config, test_channel_id)
    kwargs = {"file": banner} if banner else {}
    await inter.followup.send(
        content=f"**Preview** ({where})\n{content}",
        embed=embed,
        ephemeral=True,
        allowed_mentions=NO_PINGS,
        **kwargs,
    )


class WelcomeModal(disnake.ui.Modal):
    """Title + message popup. Not persistent: a restart while it's open loses the text."""

    def __init__(self, *, title_value: str, body_value: str, on_submit, custom_id: str) -> None:
        super().__init__(
            title="Welcome message",
            custom_id=custom_id,
            timeout=MODAL_TIMEOUT_SECONDS,
            components=[
                disnake.ui.TextInput(
                    label="Title",
                    custom_id="title",
                    value=title_value or None,
                    required=False,
                    max_length=welcomer.MAX_TITLE_LENGTH,
                    style=disnake.TextInputStyle.short,
                ),
                disnake.ui.TextInput(
                    label="Message",
                    custom_id="body",
                    value=body_value or None,
                    placeholder=welcomer.PLACEHOLDER_HELP,
                    required=False,
                    max_length=welcomer.MAX_BODY_LENGTH,
                    style=disnake.TextInputStyle.paragraph,
                ),
            ],
        )
        self._on_submit = on_submit

    async def callback(self, inter: disnake.ModalInteraction) -> None:
        await inter.response.defer(ephemeral=True)
        values = inter.text_values
        try:
            await self._on_submit(inter, values.get("title"), values.get("body"))
        except WelcomeError as exc:
            await inter.edit_original_response(content=f"⚠️ {exc}")
        except Exception:  # noqa: BLE001 — surface it instead of a silent timeout
            logger.exception("Welcome modal failed")
            await inter.edit_original_response(content="⚠️ Something went wrong — it's in the log.")


class WelcomeCommands(commands.Cog):
    def __init__(self, bot: commands.InteractionBot) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_member_join(self, member: disnake.Member) -> None:
        try:
            await welcomer.send_welcome(self.bot.pool, member)
        except Exception:  # noqa: BLE001 — one bad join must not break the listener
            logger.exception("Welcome failed for user=%s in guild=%s", member.id, member.guild.id)

    @commands.slash_command(
        name="welcome",
        description="Admin: greet new members in a channel.",
        default_member_permissions=ADMIN_PERMS,
    )
    async def welcome(self, inter: disnake.ApplicationCommandInteraction) -> None:
        """Parent group; disnake never invokes this directly."""

    @welcome.sub_command(name="channel", description="Set where welcomes post. Leave it out to stop.")
    async def channel(
        self,
        inter: disnake.ApplicationCommandInteraction,
        channel: disnake.TextChannel = commands.Param(default=None, description="The welcome channel."),
    ) -> None:
        config = await storage.get_config(self.bot.pool, inter.guild.id) or {}
        if channel is not None:
            missing = welcomer.channel_problems(channel, with_banner=bool(config.get("image")))
            if missing:
                await inter.response.send_message(
                    f"⚠️ I can't post in {channel.mention} — I'm missing: {', '.join(missing)}.",
                    ephemeral=True,
                )
                return
        await storage.set_channel(self.bot.pool, inter.guild.id, channel.id if channel else None)
        if channel is None:
            reply = "Welcome channel cleared — new members won't be greeted."
        else:
            reply = f"New members will be welcomed in {channel.mention}."
            mode = welcomer.mode_of(config)
            if mode == modes.OFF:
                reply += " Welcomes are off right now — `/welcome toggle state:On`."
            elif mode == modes.TESTING:
                reply += " Welcomes are in testing, so they go to the test channel for now."
        await inter.response.send_message(reply, ephemeral=True)

    @welcome.sub_command(name="message", description="Write the welcome title and message.")
    async def message(
        self,
        inter: disnake.ApplicationCommandInteraction,
        image: disnake.Attachment = commands.Param(
            default=None, description="A banner shown full width under the text."
        ),
        remove_image: bool = commands.Param(default=False, description="Take the current banner off."),
    ) -> None:
        config = await storage.get_config(self.bot.pool, inter.guild.id) or {}
        try:
            welcomer.check_image(image)
        except WelcomeError as exc:
            await inter.response.send_message(f"⚠️ {exc}", ephemeral=True)
            return

        async def submit(modal_inter: disnake.ModalInteraction, title, body) -> None:
            guild = modal_inter.guild
            emojis = _usable_emojis(self.bot, guild)
            title, body = welcomer.validate_content(
                expand_custom_emojis(title, emojis), expand_custom_emojis(body, emojis)
            )
            filename = await welcomer.apply_banner(guild.id, config.get("image"), image, remove_image)
            await storage.set_content(self.bot.pool, guild.id, title=title, body=body, image=filename)
            await modal_inter.edit_original_response(content="✅ Welcome message saved.")
            await _send_preview(modal_inter, await storage.get_config(self.bot.pool, guild.id))

        title_value, body_value = welcomer.content_of(config)
        await inter.response.send_modal(
            WelcomeModal(
                title_value=title_value,
                body_value=body_value,
                on_submit=submit,
                custom_id=f"welcome:modal:{inter.id}",
            )
        )

    @welcome.sub_command(name="preview", description="See the welcome as a new member would (no ping).")
    async def preview(self, inter: disnake.ApplicationCommandInteraction) -> None:
        await inter.response.defer(ephemeral=True)
        config = await storage.get_config(self.bot.pool, inter.guild.id)
        await inter.edit_original_response(content="Here's how it looks:")
        await _send_preview(inter, config)

    @welcome.sub_command(
        name="toggle", description="On, testing (test channel, no ping) or off."
    )
    async def toggle(
        self,
        inter: disnake.ApplicationCommandInteraction,
        state: str = commands.Param(choices=list(STATE_CHOICES)),
    ) -> None:
        mode = STATE_CHOICES[state]
        await storage.set_mode(self.bot.pool, inter.guild.id, mode)
        config = await storage.get_config(self.bot.pool, inter.guild.id) or {}
        test_channel_id = await _test_channel_id(self.bot.pool, inter.guild.id)
        reply = f"Welcomes are **{state.lower()}** — {where_it_posts(config, test_channel_id)}."
        await inter.response.send_message(reply, ephemeral=True)


def setup(bot: commands.InteractionBot) -> None:
    bot.add_cog(WelcomeCommands(bot))
