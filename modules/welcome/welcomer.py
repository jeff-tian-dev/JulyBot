"""Build and send a server's welcome message.

Modes work like the other posting features (modules/guild_config/modes.py):
on posts in the welcome channel and pings the member; testing posts the same
welcome in the server's test channel with their plain @name instead of a ping;
off posts nothing.

The post is a plain-text ping of the new member (a mention inside an embed
never notifies anyone) followed by an embed: the admin's title and message
with placeholders filled in, the member's avatar top-right, and an optional
full-width banner.

The banner is kept on local disk (`WELCOME_IMAGE_DIR/<guild_id>/banner.<ext>`)
and re-uploaded with every welcome, for the same reason as ticket banners:
Discord's attachment URLs are signed and expire. data/ is gitignored, and a
missing file just means the welcome goes out without a picture.
"""
from __future__ import annotations

import asyncio
import io
import logging
from pathlib import Path

import asyncpg
import disnake

from modules.guild_config import modes
from modules.guild_config import storage as guild_storage
from modules.tickets.images import ALLOWED_EXTENSIONS, MAX_IMAGE_BYTES, extension_of
from modules.welcome import storage

logger = logging.getLogger(__name__)

WELCOME_COLOUR = 0xEC4899
_REPO_ROOT = Path(__file__).resolve().parents[2]
WELCOME_IMAGE_DIR = _REPO_ROOT / "data" / "welcome"
BANNER_STEM = "banner"

# Limits on what an admin types, leaving room for placeholders to grow
# ({server} can be 100 characters) inside Discord's 256/4096 embed caps.
MAX_TITLE_LENGTH = 200
MAX_BODY_LENGTH = 3000
EMBED_TITLE_LIMIT = 256
EMBED_DESCRIPTION_LIMIT = 4096

DEFAULT_TITLE = "Welcome to {server}!"
DEFAULT_BODY = "Hey {user}, glad you're here! You're member **#{count}**."
PLACEHOLDER_HELP = "{user} ping · {name} their name · {server} server name · {count} member count"

# What the bot needs in the welcome channel. Attach Files only matters with a banner.
POSTING_PERMS = ("view_channel", "send_messages", "embed_links")
BANNER_PERMS = ("attach_files",)


class WelcomeError(Exception):
    """Something the admin can fix; the message is shown to them as-is."""


# --- text --------------------------------------------------------------------


def validate_content(title: str | None, body: str | None) -> tuple[str | None, str | None]:
    """Clean a title + message. Both empty is allowed: the defaults are used."""
    clean_title = " ".join((title or "").split()) or None
    clean_body = (body or "").strip() or None
    if clean_title and len(clean_title) > MAX_TITLE_LENGTH:
        raise WelcomeError(f"The title is limited to {MAX_TITLE_LENGTH} characters.")
    if clean_body and len(clean_body) > MAX_BODY_LENGTH:
        raise WelcomeError(
            f"The message is {len(clean_body)} characters — the limit is {MAX_BODY_LENGTH}."
        )
    return clean_title, clean_body


def fill(text: str, member, *, in_title: bool = False) -> str:
    """Swap the placeholders for this member.

    Plain replace, not str.format, so any other braces an admin types are left
    alone. Mentions don't render in an embed title, so {user} becomes the name there.
    """
    guild = member.guild
    values = {
        "{user}": member.display_name if in_title else member.mention,
        "{name}": member.display_name,
        "{server}": guild.name,
        "{count}": str(guild.member_count or len(getattr(guild, "members", []) or [])),
    }
    for key, value in values.items():
        text = text.replace(key, value)
    return text


def content_of(config: dict | None) -> tuple[str, str]:
    """The (title, body) to post: the admin's, or the defaults when neither is set."""
    title = (config or {}).get("title")
    body = (config or {}).get("body")
    if not title and not body:
        return DEFAULT_TITLE, DEFAULT_BODY
    return title or "", body or ""


def build_welcome(
    member, config: dict | None, banner_filename: str | None = None, *, ping: bool = True
) -> tuple[str, disnake.Embed]:
    """(content, embed) for welcoming `member`.

    Content is just the ping, or their plain @name when `ping` is False (testing).
    """
    title, body = content_of(config)
    embed = disnake.Embed(
        title=fill(title, member, in_title=True)[:EMBED_TITLE_LIMIT] or None,
        description=fill(body, member)[:EMBED_DESCRIPTION_LIMIT] or None,
        colour=WELCOME_COLOUR,
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    if banner_filename:
        embed.set_image(url=f"attachment://{banner_filename}")
    return (member.mention if ping else f"@{member.display_name}"), embed


# --- banner on disk ----------------------------------------------------------


def _guild_dir(guild_id: int) -> Path:
    return WELCOME_IMAGE_DIR / str(int(guild_id))


def check_image(attachment: disnake.Attachment | None) -> None:
    """The checks that need no download, so they can run before the modal opens."""
    if attachment is None:
        return
    content_type = (attachment.content_type or "").lower()
    if not content_type.startswith("image/") or extension_of(attachment.filename) is None:
        allowed = ", ".join(ext.lstrip(".") for ext in ALLOWED_EXTENSIONS)
        raise WelcomeError(f"`{attachment.filename}` isn't a supported image. Use: {allowed}.")
    if attachment.size > MAX_IMAGE_BYTES:
        raise WelcomeError(
            f"That image is too big — the limit is {MAX_IMAGE_BYTES // (1024 * 1024)} MB."
        )


def _write(guild_id: int, filename: str, data: bytes) -> None:
    folder = _guild_dir(guild_id)
    folder.mkdir(parents=True, exist_ok=True)
    # Clear an old banner with a different extension so only one is ever kept.
    for old in folder.glob(f"{BANNER_STEM}.*"):
        if old.name != filename:
            old.unlink(missing_ok=True)
    (folder / filename).write_bytes(data)


def _read(guild_id: int, filename: str) -> bytes | None:
    try:
        return (_guild_dir(guild_id) / Path(filename).name).read_bytes()
    except FileNotFoundError:
        return None


def _remove(guild_id: int, filename: str) -> None:
    (_guild_dir(guild_id) / Path(filename).name).unlink(missing_ok=True)


async def apply_banner(
    guild_id: int, current: str | None, attachment: disnake.Attachment | None, remove: bool
) -> str | None:
    """Save a new banner, remove the old one, or keep it. Returns the filename to store."""
    if attachment is not None:
        check_image(attachment)
        try:
            data = await attachment.read()
        except disnake.HTTPException as exc:
            raise WelcomeError(f"I couldn't download the image: {exc}") from exc
        filename = f"{BANNER_STEM}{extension_of(attachment.filename)}"
        await asyncio.to_thread(_write, guild_id, filename, data)
        return filename
    if remove and current:
        try:
            await asyncio.to_thread(_remove, guild_id, current)
        except OSError:
            logger.exception("Couldn't delete welcome banner for guild=%s", guild_id)
        return None
    return None if remove else current


async def load_banner(guild_id: int, filename: str | None) -> disnake.File | None:
    """The banner as a File ready to attach, or None if there isn't one."""
    if not filename:
        return None
    try:
        data = await asyncio.to_thread(_read, guild_id, filename)
    except OSError:
        logger.exception("Couldn't read welcome banner for guild=%s", guild_id)
        return None
    if data is None:
        return None
    return disnake.File(io.BytesIO(data), filename=filename)


# --- sending -----------------------------------------------------------------


def channel_problems(channel, *, with_banner: bool) -> list[str]:
    """Permissions the bot lacks to post the welcome in `channel` (empty if fine)."""
    perms = channel.permissions_for(channel.guild.me)
    needed = POSTING_PERMS + (BANNER_PERMS if with_banner else ())
    return [p.replace("_", " ").title() for p in needed if not getattr(perms, p)]


def mode_of(config: dict | None) -> str:
    """on / testing / off. A row without a mode falls back to its enabled flag."""
    config = config or {}
    if config.get("mode") in modes.MODES:
        return config["mode"]
    return modes.ON if config.get("enabled", True) else modes.OFF


def target_channel_id(config: dict | None, test_channel_id: int | None) -> int | None:
    """Where a welcome goes in the current mode: welcome channel, test channel, or nowhere."""
    return modes.target_channel_id(mode_of(config), (config or {}).get("channel_id"), test_channel_id)


def welcome_channel(guild, config: dict | None, test_channel_id: int | None = None):
    """The channel to post a welcome in right now, or None if it shouldn't post.

    guild.get_channel only resolves this server's channels, so a welcome can
    never land in another server.
    """
    channel_id = target_channel_id(config, test_channel_id)
    return guild.get_channel(channel_id) if channel_id else None


async def send_welcome(pool: asyncpg.Pool, member) -> disnake.Message | None:
    """Welcome a member who just joined. Returns the message, or None if nothing was posted."""
    if member.bot:
        return None
    guild = member.guild
    config = await storage.get_config(pool, guild.id)
    mode = mode_of(config)
    if not config or mode == modes.OFF:
        return None
    test_channel_id = None
    if mode == modes.TESTING:
        test_channel_id = (await guild_storage.get_guild_config(pool, guild.id)).get(
            modes.TEST_CHANNEL_COLUMN
        )
    channel_id = target_channel_id(config, test_channel_id)
    if not channel_id:
        return None
    channel = guild.get_channel(channel_id)
    if channel is None:
        logger.warning("Welcome channel %s (%s) is gone in guild=%s", channel_id, mode, guild.id)
        return None
    testing = mode == modes.TESTING
    banner = await load_banner(guild.id, config.get("image"))
    content, embed = build_welcome(
        member, config, banner.filename if banner else None, ping=not testing
    )
    kwargs = {"file": banner} if banner else {}
    mentions = (
        disnake.AllowedMentions.none()
        if testing
        else disnake.AllowedMentions(users=[member], roles=False, everyone=False)
    )
    try:
        message = await channel.send(
            content=content, embed=embed, allowed_mentions=mentions, **kwargs
        )
    except disnake.HTTPException:
        logger.exception("Couldn't post welcome for user=%s in guild=%s", member.id, guild.id)
        return None
    logger.info("Welcomed user=%s in guild=%s (%s)", member.id, guild.id, mode)
    return message
