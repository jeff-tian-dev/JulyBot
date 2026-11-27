"""Banner and thumbnail images for the ticket panel and ticket types, kept on local disk.

A type's banner is re-uploaded into every new ticket, and the panel's on every
re-render, so the bytes have to live somewhere the bot can read them again.
Discord's own attachment URLs are signed and expire, so they can't be that
place. Files sit under `settings.TICKET_IMAGE_DIR/<guild_id>/` for regular
tickets and `TICKET_IMAGE_DIR/<system.image_subdir>/<guild_id>/` for other
systems (event tickets: `events/`), since each system numbers its types from 1
and `type-3.png` would otherwise clash. data/ is gitignored; the database
stores only the filename.

Losing this directory loses the pictures, not the tickets: everything renders
without an image when its file is missing.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from config.settings import settings
from modules.tickets.systems import TICKETS, TicketSystem

logger = logging.getLogger(__name__)

# Formats Discord renders inline in a media gallery.
ALLOWED_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp")
# Discord's upload limit for a bot on an unboosted server is 10 MB; stay under it.
MAX_IMAGE_BYTES = 8 * 1024 * 1024
PANEL_STEM = "panel"
PANEL_THUMBNAIL_STEM = "panel-thumb"

_REPO_ROOT = Path(__file__).resolve().parents[2]


def type_stem(type_id: int) -> str:
    return f"type-{type_id}"


def type_thumbnail_stem(type_id: int) -> str:
    return f"type-{type_id}-thumb"


def extension_of(filename: str | None) -> str | None:
    """The lowercased extension if it's an allowed image type, else None."""
    suffix = Path(filename or "").suffix.lower()
    return suffix if suffix in ALLOWED_EXTENSIONS else None


def _guild_dir(guild_id: int, system: TicketSystem) -> Path:
    root = Path(settings.TICKET_IMAGE_DIR)
    if not root.is_absolute():
        # launchd doesn't promise a working directory, so anchor on the repo.
        root = _REPO_ROOT / root
    if system.image_subdir:
        root = root / system.image_subdir
    return root / str(int(guild_id))


def _path(guild_id: int, filename: str, system: TicketSystem) -> Path:
    # Filenames are generated here (panel.png, type-3.png), never user input —
    # but refuse anything with a directory part anyway.
    if Path(filename).name != filename:
        raise ValueError(f"Bad ticket image filename {filename!r}")
    return _guild_dir(guild_id, system) / filename


def _save(guild_id: int, filename: str, data: bytes, system: TicketSystem) -> None:
    path = _path(guild_id, filename, system)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _load(guild_id: int, filename: str, system: TicketSystem) -> bytes | None:
    try:
        return _path(guild_id, filename, system).read_bytes()
    except FileNotFoundError:
        return None


def _delete(guild_id: int, filename: str, system: TicketSystem) -> None:
    try:
        _path(guild_id, filename, system).unlink()
    except FileNotFoundError:
        pass


async def save(
    guild_id: int, stem: str, extension: str, data: bytes, *, system: TicketSystem = TICKETS
) -> str:
    """Write an image and return its filename (`<stem><extension>`)."""
    filename = f"{stem}{extension}"
    await asyncio.to_thread(_save, guild_id, filename, data, system)
    return filename


async def load(
    guild_id: int, filename: str | None, *, system: TicketSystem = TICKETS
) -> bytes | None:
    """The image's bytes, or None if there is no image or its file is gone."""
    if not filename:
        return None
    try:
        return await asyncio.to_thread(_load, guild_id, filename, system)
    except (OSError, ValueError):
        logger.exception("Couldn't read ticket image %s for guild=%s", filename, guild_id)
        return None


async def delete(guild_id: int, filename: str | None, *, system: TicketSystem = TICKETS) -> None:
    if not filename:
        return
    try:
        await asyncio.to_thread(_delete, guild_id, filename, system)
    except (OSError, ValueError):
        logger.exception("Couldn't delete ticket image %s for guild=%s", filename, guild_id)
