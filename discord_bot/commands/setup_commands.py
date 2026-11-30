"""/setup and /toggle — per-server configuration, plus the welcome message on join.

/toggle sets a posting feature (roll call, watchdog, X, YouTube) to on, testing
or off; see modules/guild_config/modes.py for what each mode does.

Thin Cog layer: parse args, call modules.guild_config, format the reply. Every
value set here is scoped to the server it was run in; nothing falls back to
another server's channel or role (see the 2026-11-02 CLAUDE.md entry).
"""
from __future__ import annotations

import logging

import disnake
from disnake.ext import commands

from config.settings import settings
from modules.guild_config import modes, storage
from modules.guild_config.setup import SetupError, add_family_clan
from modules.subscriptions import legends, products
from modules.subscriptions import legends_storage
from modules.tickets import service as ticket_service
from modules.tickets import storage as ticket_storage
from modules.tickets.systems import EVENT_TICKETS, TICKETS, TicketSystem
from modules.welcome import storage as welcome_storage
from modules.welcome.welcomer import mode_of as welcome_mode_of

logger = logging.getLogger(__name__)

ADMIN_PERMS = disnake.Permissions(administrator=True)
NO_PINGS = disnake.AllowedMentions.none()
SETUP_COLOUR = 0x5865F2
FEED_CHOICES = {"X": "x", "YouTube": "youtube"}
FEED_LABELS = {"x": "X", "youtube": "YouTube"}
FEATURE_CHOICES = {f.label: key for key, f in modes.FEATURES.items()}
MODE_CHOICES = {"On": modes.ON, "Testing": modes.TESTING, "Off": modes.OFF}
# The command that sets each feature's own channel (used in hints).
SET_CHANNEL_COMMANDS = {
    "rollcall": "/setup rollcall",
    "watchdog": "/setup watchdog",
    "x": "/x setchannel",
    "youtube": "/yt setchannel",
}
# How many ticket staff roles /setup status names before summarising the rest.
MAX_STATUS_STAFF_ROLES = 5
# How many roles one purchase alert can ping.
MAX_ALERT_ROLES = 3
# What the bot needs in any channel it posts embeds to.
POSTING_PERMS = ("view_channel", "send_messages", "embed_links")


def _perm_label(name: str) -> str:
    return name.replace("_", " ").title()


def missing_post_perms(channel) -> list[str]:
    """Permissions the bot lacks to post embeds in `channel` (empty if fine)."""
    perms = channel.permissions_for(channel.guild.me)
    return [_perm_label(p) for p in POSTING_PERMS if not getattr(perms, p)]


# /setup status marks. Only WARN counts towards "needs attention"; UNSET is for
# things that are optional, or only matter once a feature is switched on.
OK = "✅"
WARN = "⚠️"
UNSET = "➖"
MODE_BADGES = {modes.ON: "🟢 On", modes.TESTING: "🧪 Testing", modes.OFF: "⚪ Off"}


def _channel_status(
    guild: disnake.Guild, channel_id: int | None, fix: str, *, required: bool = True
) -> str:
    """✅ #channel, or what's wrong and the one command that fixes it."""
    if not channel_id:
        return f"{WARN if required else UNSET} not set · `{fix}`"
    channel = guild.get_channel(channel_id)
    if channel is None:
        return f"{WARN} deleted · `{fix}`"
    missing = missing_post_perms(channel)
    if missing:
        return f"{WARN} {channel.mention} · missing {', '.join(missing)}"
    return f"{OK} {channel.mention}"


def _ping_status(guild: disnake.Guild, role_id: int | None) -> str:
    fix = "/setup pingrole"
    if not role_id:
        return f"{UNSET} none · `{fix}`"
    role = guild.get_role(role_id)
    if role is None:
        return f"{WARN} deleted · `{fix}`"
    if not role.mentionable and not guild.me.guild_permissions.mention_everyone:
        return f"{WARN} {role.mention} · not mentionable"
    return f"{OK} {role.mention}"


def _feature_title(config: dict, feature: str, title: str) -> str:
    """A section title carrying the feature's /toggle mode, e.g. "Watchdog · 🟢 On"."""
    return f"{title} · {MODE_BADGES[modes.mode_of(config, feature)]}"


def _is_on(config: dict, feature: str) -> bool:
    return modes.mode_of(config, feature) == modes.ON


def _test_channel_status(guild: disnake.Guild, config: dict, also_testing: tuple = ()) -> str:
    testing = [
        f.label for key, f in modes.FEATURES.items() if modes.mode_of(config, key) == modes.TESTING
    ] + list(also_testing)
    if not config.get(modes.TEST_CHANNEL_COLUMN) and testing:
        return f"{WARN} needed for {', '.join(testing)} · `/setup testchannel`"
    return _channel_status(
        guild, config.get(modes.TEST_CHANNEL_COLUMN), "/setup testchannel", required=False
    )


def toggle_reply(config: dict, feature: str, mode: str) -> str:
    """What /toggle says after changing a feature's mode, including anything missing."""
    label = modes.FEATURES[feature].label
    if mode == modes.OFF:
        return f"**{label}** is now **off** — it won't post anything."
    if mode == modes.TESTING:
        test_channel_id = config.get(modes.TEST_CHANNEL_COLUMN)
        if not test_channel_id:
            return (
                f"**{label}** is now **testing**, but there's no test channel, so nothing will "
                "post until you run `/setup testchannel`."
            )
        return (
            f"**{label}** is now **testing** — it posts in <#{test_channel_id}>, "
            "without pinging anyone."
        )
    channel_id = config.get(modes.FEATURES[feature].channel_column)
    if not channel_id:
        return (
            f"**{label}** is now **on**, but it has no channel yet — "
            f"`{SET_CHANNEL_COMMANDS[feature]}`."
        )
    return f"**{label}** is now **on** — it posts in <#{channel_id}>."


def tickets_line(
    guild: disnake.Guild, tickets: dict | None, system: TicketSystem = TICKETS
) -> str:
    """The Tickets (or Event tickets) section of /setup status.

    `tickets` is {"config", "staff_role_ids", "type_count", "open_count"}, or
    None when that system's setup command was never run.
    """
    config = (tickets or {}).get("config")
    if not config:
        return f"{UNSET} not set up · {system.cmd('setup')}"
    redo = system.cmd("setup")
    panel = guild.get_channel(config.get("panel_channel_id") or 0)
    category = guild.get_channel(config.get("category_id") or 0)
    log = guild.get_channel(config.get("log_channel_id") or 0)
    lines = []

    if panel is None:
        lines.append(f"Panel: {WARN} deleted · {redo}")
    elif not config.get("panel_message_id"):
        lines.append(f"Panel: {WARN} not posted in {panel.mention} · {system.cmd('panel')}")
    else:
        lines.append(f"Panel: {OK} {panel.mention}")

    if category is None:
        lines.append(f"Category: {WARN} deleted · {redo}")
    else:
        open_count, limit = tickets.get("open_count", 0), ticket_service.CATEGORY_CHANNEL_LIMIT
        mark = WARN if open_count >= limit else OK
        lines.append(f"Category: {mark} **{category.name}** · {open_count}/{limit} open")

    if log is None:
        lines.append(f"Transcripts: {WARN} deleted · {redo}")
    else:
        lines.append(f"Transcripts: {OK} {log.mention}")

    type_count = tickets.get("type_count", 0)
    lines.append(
        f"Types: {OK} {type_count}" if type_count
        else f"Types: {WARN} none · {system.cmd('type add')}"
    )

    role_ids = tickets.get("staff_role_ids") or []
    if role_ids:
        # An embed field holds 1024 characters; a long role list would overflow it.
        shown = ", ".join(f"<@&{rid}>" for rid in role_ids[:MAX_STATUS_STAFF_ROLES])
        extra = len(role_ids) - MAX_STATUS_STAFF_ROLES
        lines.append(f"Staff: {shown}" + (f" +{extra} more" if extra > 0 else ""))
    else:
        lines.append(f"Staff: {UNSET} admins only · {system.cmd('role add')}")

    if panel is not None and category is not None and log is not None:
        problems = ticket_service.setup_problems(guild, panel, category, log)
        lines.extend(f"{WARN} {problem}" for problem in problems)
    return "\n".join(lines)


def purchase_alerts_status(guild: disnake.Guild, config: dict | None) -> str:
    """Where Legends purchase alerts go. Only needed on the server Legends belongs to."""
    needed = legends.is_configured() and guild.id == settings.DISCORD_GUILD_ID
    config = config or {}
    channel = _channel_status(
        guild, config.get("channel_id"), "/setup purchasealerts", required=needed
    )
    if not config.get("channel_id"):
        return channel
    roles = []
    for role_id in config.get("role_ids") or []:
        role = guild.get_role(role_id)
        if role is None:
            roles.append(f"{WARN} deleted role")
        elif not role.mentionable and not guild.me.guild_permissions.mention_everyone:
            roles.append(f"{WARN} {role.mention} not mentionable")
        else:
            roles.append(role.mention)
    return f"{channel} · pings {', '.join(roles) if roles else 'nobody'}"


async def ticket_status(pool, guild_id: int, system: TicketSystem = TICKETS) -> dict:
    """What tickets_line needs, for one server and one ticket system."""
    return {
        "config": await ticket_storage.get_config(pool, guild_id, system=system),
        "staff_role_ids": await ticket_storage.list_staff_roles(pool, guild_id, system=system),
        "type_count": len(await ticket_storage.list_types(pool, guild_id, system=system)),
        "open_count": await ticket_storage.count_open(pool, guild_id, system=system),
    }


def build_status_embed(
    guild: disnake.Guild,
    config: dict,
    clans: list[dict],
    product_count: int = 0,
    tickets: dict | None = None,
    event_tickets: dict | None = None,
    welcome: dict | None = None,
    purchase_alerts: dict | None = None,
) -> disnake.Embed:
    """The /setup status checklist: what's set on this server and what's missing.

    Each row is "Label: <mark> value". A command is only shown when something
    is missing, and a feature's mode lives in its section title.
    """
    embed = disnake.Embed(title=f"Setup — {guild.name}", colour=SETUP_COLOUR)
    welcome = welcome or {}
    welcome_mode = welcome_mode_of(welcome)

    embed.add_field(
        name="General",
        value=(
            f"Mod log: {_channel_status(guild, config.get('mod_log_channel_id'), '/setup modlog')}\n"
            "Test channel: "
            + _test_channel_status(
                guild, config, ("Welcome",) if welcome and welcome_mode == modes.TESTING else ()
            )
        ),
        inline=False,
    )

    watchdog_on = _is_on(config, "watchdog")
    if clans:
        clan_text = ", ".join(f"{c['clan_name'] or 'Unknown'} (`{c['clan_tag']}`)" for c in clans)
        clan_status = f"{OK} {clan_text}"
    else:
        clan_status = f"{WARN if watchdog_on else UNSET} none · `/setup clan add`"
    alerts = _channel_status(
        guild, config.get("clan_watch_channel_id"), "/setup watchdog", required=watchdog_on
    )
    embed.add_field(
        name=_feature_title(config, "watchdog", "Watchdog"),
        value=f"Alerts: {alerts}\nClans: {clan_status}",
        inline=False,
    )

    reports = _channel_status(
        guild,
        config.get("rollcall_channel_id"),
        "/setup rollcall",
        required=_is_on(config, "rollcall"),
    )
    embed.add_field(
        name=_feature_title(config, "rollcall", "Roll call"),
        value=f"Reports: {reports}",
        inline=False,
    )

    for feed, title, channel_key, role_key, fix in (
        ("x", "X", "twitter_channel_id", "twitter_ping_role_id", "/x setchannel"),
        ("youtube", "YouTube", "youtube_channel_id", "youtube_ping_role_id", "/yt setchannel"),
    ):
        if feed == "x" and not settings.X_COOKIES:
            embed.add_field(name=title, value=f"{UNSET} Not available on this bot", inline=False)
            continue
        channel = _channel_status(
            guild, config.get(channel_key), fix, required=_is_on(config, feed)
        )
        embed.add_field(
            name=_feature_title(config, feed, title),
            value=f"Channel: {channel}\nPing: {_ping_status(guild, config.get(role_key))}",
            inline=False,
        )

    if welcome:
        welcome_channel = _channel_status(
            guild, welcome.get("channel_id"), "/welcome channel", required=welcome_mode == modes.ON
        )
        embed.add_field(
            name=f"Welcome · {MODE_BADGES[welcome_mode]}",
            value=f"Channel: {welcome_channel}",
            inline=False,
        )
    else:
        embed.add_field(
            name="Welcome", value=f"Channel: {UNSET} not set · `/welcome channel`", inline=False
        )

    buttons = f"{OK} {product_count}" if product_count else f"{UNSET} none · `/product add`"
    embed.add_field(
        name="Purchases",
        value=f"`/subscribe` buttons: {buttons}\nAlerts: {purchase_alerts_status(guild, purchase_alerts)}",
        inline=False,
    )
    embed.add_field(name="Tickets", value=tickets_line(guild, tickets), inline=False)
    embed.add_field(
        name="Event tickets",
        value=tickets_line(guild, event_tickets, EVENT_TICKETS),
        inline=False,
    )

    attention = sum(field.value.count(WARN) for field in embed.fields)
    embed.description = (
        f"{WARN} **{attention} thing{'s' if attention != 1 else ''} to fix**"
        if attention
        else f"{OK} **Nothing to fix**"
    )
    embed.set_footer(text="/toggle switches features on, off or testing · /help lists every command")
    return embed


def welcome_embed() -> disnake.Embed:
    """Posted once when the bot joins a server."""
    return disnake.Embed(
        title="Thanks for adding me!",
        description=(
            "Admins: run `/setup status` to see what to set up here — mod log, "
            "watchdog, roll call, X/YouTube post channels, welcomes, tickets, event tickets and `/subscribe` buttons. "
            "Everything is per server.\n\n"
            "Everyone: run `/help` to see what I can do."
        ),
        colour=SETUP_COLOUR,
    )


def welcome_channel(guild: disnake.Guild):
    """The system channel if the bot can post there, else the first text channel it can."""
    candidates = [guild.system_channel] if guild.system_channel else []
    candidates += sorted(guild.text_channels, key=lambda c: c.position)
    for channel in candidates:
        if channel is not None and not missing_post_perms(channel):
            return channel
    return None


async def _clan_autocomplete(inter: disnake.ApplicationCommandInteraction, string: str) -> list[str]:
    clans = await storage.list_clans(inter.bot.pool, inter.guild.id)
    needle = string.lower()
    return [
        c["clan_tag"]
        for c in clans
        if needle in c["clan_tag"].lower() or needle in (c["clan_name"] or "").lower()
    ][:25]


class SetupCommands(commands.Cog):
    def __init__(self, bot: commands.InteractionBot) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_guild_join(self, guild: disnake.Guild) -> None:
        logger.info("Joined guild=%s (%s)", guild.id, guild.name)
        channel = welcome_channel(guild)
        if channel is None:
            return
        try:
            await channel.send(embed=welcome_embed())
        except disnake.HTTPException:
            logger.warning("Couldn't post welcome message in guild=%s", guild.id)

    @commands.slash_command(
        name="setup",
        description="Admin: set the bot up for this server.",
        default_member_permissions=ADMIN_PERMS,
    )
    async def setup_group(self, inter: disnake.ApplicationCommandInteraction) -> None:
        """Parent group; disnake never invokes this directly."""

    @setup_group.sub_command(name="status", description="See what's set up on this server and what's missing.")
    async def status(self, inter: disnake.ApplicationCommandInteraction) -> None:
        await inter.response.defer(ephemeral=True)
        config = await storage.get_guild_config(self.bot.pool, inter.guild.id)
        clans = await storage.list_clans(self.bot.pool, inter.guild.id)
        rows = await products.list_products(self.bot.pool, inter.guild.id)
        tickets = await ticket_status(self.bot.pool, inter.guild.id)
        event_tickets = await ticket_status(self.bot.pool, inter.guild.id, EVENT_TICKETS)
        welcome = await welcome_storage.get_config(self.bot.pool, inter.guild.id)
        alerts = await legends_storage.get_alert_config(self.bot.pool, inter.guild.id)
        await inter.edit_original_response(
            embed=build_status_embed(
                inter.guild,
                config,
                clans,
                len(rows),
                tickets,
                event_tickets,
                welcome,
                dict(alerts) if alerts else None,
            )
        )

    async def _set_channel(
        self, inter: disnake.ApplicationCommandInteraction, column: str, channel, what: str
    ) -> None:
        if channel is not None:
            missing = missing_post_perms(channel)
            if missing:
                await inter.response.send_message(
                    f"I can't post in {channel.mention} — I'm missing: {', '.join(missing)}. "
                    "Fix the channel's permissions and try again.",
                    ephemeral=True,
                )
                return
        await storage.set_channel(self.bot.pool, inter.guild.id, column, channel.id if channel else None)
        if channel is None:
            await inter.response.send_message(f"{what} turned off for this server.", ephemeral=True)
        else:
            await inter.response.send_message(f"{what} will post in {channel.mention}.", ephemeral=True)

    @setup_group.sub_command(name="modlog", description="Set where kicks, bans and purges are logged.")
    async def modlog(
        self,
        inter: disnake.ApplicationCommandInteraction,
        channel: disnake.TextChannel = commands.Param(
            default=None, description="Leave empty to turn mod logging off."
        ),
    ) -> None:
        await self._set_channel(inter, "mod_log_channel_id", channel, "The mod log")

    @setup_group.sub_command(name="watchdog", description="Set where clan leave/rejoin alerts and daily boards post.")
    async def watchdog(
        self,
        inter: disnake.ApplicationCommandInteraction,
        channel: disnake.TextChannel = commands.Param(
            default=None, description="Leave empty to turn watchdog alerts off."
        ),
    ) -> None:
        await self._set_channel(inter, "clan_watch_channel_id", channel, "Watchdog")

    @setup_group.sub_command(
        name="rollcall", description="Set where the daily roll call (who missed the reset) posts."
    )
    async def rollcall(
        self,
        inter: disnake.ApplicationCommandInteraction,
        channel: disnake.TextChannel = commands.Param(
            default=None, description="Leave empty to clear it."
        ),
    ) -> None:
        await self._set_channel(inter, "rollcall_channel_id", channel, "Roll call")

    @setup_group.sub_command(
        name="testchannel", description="Set where features in testing mode post (no pings)."
    )
    async def testchannel(
        self,
        inter: disnake.ApplicationCommandInteraction,
        channel: disnake.TextChannel = commands.Param(
            default=None, description="Leave empty to clear it."
        ),
    ) -> None:
        await self._set_channel(inter, "test_channel_id", channel, "Testing mode")

    @setup_group.sub_command_group(name="clan")
    async def clan(self, inter: disnake.ApplicationCommandInteraction) -> None:
        """Subcommand group; disnake never invokes this directly."""

    @clan.sub_command(name="add", description="Add a clan to this server's family for the watchdog.")
    async def clan_add(
        self,
        inter: disnake.ApplicationCommandInteraction,
        tag: str = commands.Param(description="Clan tag, e.g. #2PP0JCCL"),
    ) -> None:
        await inter.response.defer(ephemeral=True)
        try:
            result = await add_family_clan(self.bot.pool, inter.guild.id, tag, inter.author.id)
        except SetupError as e:
            await inter.edit_original_response(f"⚠️ {e}")
            return
        name = result["name"] or "Unknown"
        if result["added"]:
            await inter.edit_original_response(
                f"Added **{name}** (`{result['tag']}`) to this server's clan family."
            )
        else:
            await inter.edit_original_response(f"**{name}** (`{result['tag']}`) is already in the family.")

    @clan.sub_command(name="remove", description="Remove a clan from this server's family.")
    async def clan_remove(
        self,
        inter: disnake.ApplicationCommandInteraction,
        tag: str = commands.Param(autocomplete=_clan_autocomplete, description="The clan tag."),
    ) -> None:
        try:
            removed = await storage.remove_clan(self.bot.pool, inter.guild.id, tag)
        except ValueError as e:
            await inter.response.send_message(f"⚠️ {e}", ephemeral=True)
            return
        if removed:
            await inter.response.send_message("Removed it from this server's clan family.", ephemeral=True)
        else:
            await inter.response.send_message(
                "That clan isn't in this server's family. See `/setup status`.", ephemeral=True
            )

    @setup_group.sub_command(name="pingrole", description="Set the role pinged for new X posts or YouTube videos.")
    async def pingrole(
        self,
        inter: disnake.ApplicationCommandInteraction,
        feed: str = commands.Param(choices=FEED_CHOICES, description="Which feed."),
        role: disnake.Role = commands.Param(default=None, description="Leave empty to stop pinging."),
    ) -> None:
        label = FEED_LABELS[feed]
        if role is not None and role.is_default():
            await inter.response.send_message(
                "Pick a specific role — pinging @everyone on every post isn't allowed.",
                ephemeral=True,
            )
            return
        await storage.set_ping_role(self.bot.pool, inter.guild.id, feed, role.id if role else None)
        if role is None:
            await inter.response.send_message(f"New {label} posts won't ping anyone.", ephemeral=True)
            return
        message = f"New {label} posts will ping {role.mention}."
        if not role.mentionable and not inter.guild.me.guild_permissions.mention_everyone:
            message += (
                "\n⚠️ That role isn't mentionable and I don't have Mention Everyone, "
                "so the ping won't notify anyone until one of those changes."
            )
        await inter.response.send_message(message, ephemeral=True, allowed_mentions=NO_PINGS)

    @setup_group.sub_command(
        name="purchasealerts",
        description="Set where new Legends subscriptions, upgrades and lapses are announced, and who's pinged.",
    )
    async def purchasealerts(
        self,
        inter: disnake.ApplicationCommandInteraction,
        channel: disnake.TextChannel = commands.Param(
            default=None, description="Leave empty to turn purchase alerts off."
        ),
        role: disnake.Role = commands.Param(default=None, description="A role to ping."),
        role2: disnake.Role = commands.Param(default=None, description="Another role to ping."),
        role3: disnake.Role = commands.Param(default=None, description="Another role to ping."),
    ) -> None:
        roles = list({r.id: r for r in (role, role2, role3) if r is not None}.values())
        if any(r.is_default() for r in roles):
            await inter.response.send_message(
                "Pick specific roles — pinging @everyone on every purchase isn't allowed.",
                ephemeral=True,
            )
            return
        if channel is None:
            await legends_storage.set_alert_config(
                self.bot.pool, inter.guild.id, channel_id=None, role_ids=[]
            )
            await inter.response.send_message("Purchase alerts turned off.", ephemeral=True)
            return
        missing = missing_post_perms(channel)
        if missing:
            await inter.response.send_message(
                f"I can't post in {channel.mention} — I'm missing: {', '.join(missing)}. "
                "Fix the channel's permissions and try again.",
                ephemeral=True,
            )
            return
        await legends_storage.set_alert_config(
            self.bot.pool, inter.guild.id, channel_id=channel.id, role_ids=[r.id for r in roles]
        )
        who = ", ".join(r.mention for r in roles) if roles else "nobody"
        message = f"Purchase alerts will post in {channel.mention} and ping {who}."
        if any(not r.mentionable for r in roles) and not inter.guild.me.guild_permissions.mention_everyone:
            message += (
                "\n⚠️ A role isn't mentionable and I don't have Mention Everyone, "
                "so it won't be notified until one of those changes."
            )
        if inter.guild.id != settings.DISCORD_GUILD_ID:
            message += "\nNote: Legends subscriptions belong to the bot's home server, so nothing posts here yet."
        await inter.response.send_message(message, ephemeral=True, allowed_mentions=NO_PINGS)

    @commands.slash_command(
        name="toggle",
        description="Admin: set a feature to on, testing (test channel, no pings) or off.",
        default_member_permissions=ADMIN_PERMS,
    )
    async def toggle(
        self,
        inter: disnake.ApplicationCommandInteraction,
        feature: str = commands.Param(choices=FEATURE_CHOICES, description="Which feature."),
        mode: str = commands.Param(choices=MODE_CHOICES, description="On, testing or off."),
    ) -> None:
        await modes.set_mode(self.bot.pool, inter.guild.id, feature, mode)
        config = await storage.get_guild_config(self.bot.pool, inter.guild.id)
        reply = toggle_reply(config, feature, mode)
        if feature == "x" and not settings.X_COOKIES:
            reply += "\nNote: X isn't available on this bot right now, so nothing posts either way."
        await inter.response.send_message(reply, ephemeral=True, allowed_mentions=NO_PINGS)


def setup(bot: commands.InteractionBot) -> None:
    bot.add_cog(SetupCommands(bot))
