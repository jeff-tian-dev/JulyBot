"""/ticket — per-server ticket system: setup, the panel, ticket types, staff roles.

**One Cog definition serves every ticket system.** `build_cog(system)` makes the
Cog class for one system (modules/tickets/systems.py): `/ticket` here, and
`/eventticket` in event_ticket_commands.py. Same commands and behaviour, but each
system has its own tables, setup, types, staff roles, numbers and button ids.
The module-level handlers below take `system` and default to regular tickets.

Thin Cog layer over modules/tickets: parse args, call the module, format the
reply. Admin-only through the parent group; the panel's buttons are for everyone.

**Buttons are handled by one stateless listener** (`on_button_click`), routed
by custom_id (`ticket:<action>:<id>`), exactly like /postbase. Nothing is
restored on startup, and a panel or Close button from any earlier process keeps
working. Do not also register a persistent View for these ids: both would
answer the same click and the second response would fail.

**Text is written in a modal**, because a slash-command option can't hold line
breaks and a ticket message needs them (bullet lists, headings). A modal must
be the FIRST response to an interaction, so the commands that open one do only
quick checks beforehand and leave the slow work (image download, publishing)
to the modal's callback, which defers first.
"""
from __future__ import annotations

import logging

import disnake
from disnake.ext import commands

from modules.announce.poster import is_image
from modules.tickets import images, render, service, storage
from modules.tickets.render import TicketError
from modules.tickets.systems import TICKETS, TicketSystem

logger = logging.getLogger(__name__)

ADMIN_PERMS = disnake.Permissions(administrator=True)
NO_PINGS = disnake.AllowedMentions.none()
# How long an admin has to finish writing in the popup before disnake forgets it.
MODAL_TIMEOUT_SECONDS = 1800
# Discord truncates modal titles past 45 characters.
MAX_MODAL_TITLE_LENGTH = 45
MAX_AUTOCOMPLETE_CHOICES = 25
FORMATTING_HINT = "**bold**  *italics*  - bullet point  # Heading  :custom_emoji:"


def next_steps(system: TicketSystem) -> str:
    return (
        f"Next: {system.cmd('role add')} for staff, {system.cmd('type add')} for each kind of "
        f"{system.noun}, then {system.cmd('panel')} to post the message with the buttons."
    )


NEXT_STEPS = next_steps(TICKETS)


def check_image(attachment: disnake.Attachment | None) -> None:
    """The checks that need no download, so they can run before the modal opens."""
    if attachment is None:
        return
    if not is_image(attachment) or images.extension_of(attachment.filename) is None:
        allowed = ", ".join(ext.lstrip(".") for ext in images.ALLOWED_EXTENSIONS)
        raise TicketError(f"`{attachment.filename}` isn't a supported image. Use: {allowed}.")
    if attachment.size > images.MAX_IMAGE_BYTES:
        limit_mb = images.MAX_IMAGE_BYTES // (1024 * 1024)
        raise TicketError(f"That image is too big — the limit is {limit_mb} MB.")


def usable_emojis(bot, guild) -> list:
    """Every custom emoji the bot can put on a button, this server's first.

    Bots can use custom emojis (animated too) from any server they're in, with
    no Nitro — which is what lets an admin without Nitro pick one by name.
    """
    local = list(guild.emojis)
    return local + [e for e in bot.emojis if e.guild_id != guild.id]


def clean_content(bot, guild, title: str | None, body: str | None) -> tuple[str | None, str | None]:
    """Validate a form's title and message after turning `:name:` into custom emojis.

    Expanded first, so the length limits apply to what is actually sent.
    """
    available = usable_emojis(bot, guild)
    return render.validate_content(
        render.expand_custom_emojis(title, available),
        render.expand_custom_emojis(body, available),
    )


async def apply_image(
    guild_id: int,
    stem: str,
    current: str | None,
    attachment: disnake.Attachment | None,
    remove: bool,
    *,
    system: TicketSystem = TICKETS,
) -> str | None:
    """Save a new banner, remove the old one, or keep it. Returns the filename to store."""
    if attachment is not None:
        check_image(attachment)
        try:
            data = await attachment.read()
        except disnake.HTTPException as exc:
            raise TicketError(f"I couldn't download the image: {exc}") from exc
        filename = await images.save(
            guild_id, stem, images.extension_of(attachment.filename), data, system=system
        )
        if current and current != filename:
            await images.delete(guild_id, current, system=system)
        return filename
    if remove:
        await images.delete(guild_id, current, system=system)
        return None
    return current


class ContentModal(disnake.ui.Modal):
    """Title + message popup. `on_submit(inter, title, body)` does the saving.

    Not persistent: the instance holds the callback, and disnake hands the
    submit back to this same instance. A bot restart while the form is open
    loses what was typed.
    """

    def __init__(self, *, heading: str, title_value: str | None, body_value: str | None, on_submit, custom_id: str) -> None:
        super().__init__(
            title=heading[:MAX_MODAL_TITLE_LENGTH],
            custom_id=custom_id,
            timeout=MODAL_TIMEOUT_SECONDS,
            components=[
                disnake.ui.TextInput(
                    label="Title",
                    custom_id="title",
                    value=title_value or None,
                    required=False,
                    max_length=render.MAX_TITLE_LENGTH,
                    style=disnake.TextInputStyle.short,
                ),
                disnake.ui.TextInput(
                    label="Message",
                    custom_id="body",
                    value=body_value or None,
                    placeholder=FORMATTING_HINT,
                    required=False,
                    max_length=render.MAX_BODY_LENGTH,
                    style=disnake.TextInputStyle.paragraph,
                ),
            ],
        )
        self._on_submit = on_submit

    async def callback(self, inter: disnake.ModalInteraction) -> None:
        # Downloading an image and publishing can outlast the 3s deadline.
        await inter.response.defer(ephemeral=True)
        values = inter.text_values
        try:
            await self._on_submit(inter, values.get("title"), values.get("body"))
        except TicketError as exc:
            await inter.edit_original_response(content=f"⚠️ {exc}")
        except disnake.HTTPException as exc:
            logger.exception("Ticket modal failed on a Discord call")
            await inter.edit_original_response(content=f"⚠️ Discord refused that: {exc.text or exc}")
        except Exception:  # noqa: BLE001 — surface it instead of a silent timeout
            logger.exception("Ticket modal failed")
            await inter.edit_original_response(content="⚠️ Something went wrong — it's in the log.")


async def _send_preview(inter: disnake.Interaction, record: dict, *, system: TicketSystem = TICKETS) -> None:
    """Show the admin what a ticket of this type will open with."""
    banner = await service.load_media(inter.guild.id, record.get("image"), system=system)
    thumbnail = await service.load_media(inter.guild.id, record.get("thumbnail"), system=system)
    files = service.media_files(banner, thumbnail)
    kwargs = {"files": files} if files else {}
    try:
        await inter.followup.send(
            components=render.build_ticket_components(
                record,
                ticket_id=0,
                opener_id=None,
                staff_role_ids=[],
                image_filename=banner[0],
                thumbnail_filename=thumbnail[0],
                preview=True,
                system=system,
            ),
            ephemeral=True,
            allowed_mentions=NO_PINGS,
            **kwargs,
        )
    except disnake.HTTPException:
        logger.exception("Couldn't send the ticket type preview")


async def _send_info_preview(inter: disnake.Interaction, record: dict) -> None:
    """Show the admin what an info button replies with."""
    try:
        await inter.followup.send(
            components=render.build_info_components(record),
            ephemeral=True,
            allowed_mentions=NO_PINGS,
        )
    except disnake.HTTPException:
        logger.exception("Couldn't send the info button preview")


async def _type_autocomplete(
    inter: disnake.ApplicationCommandInteraction, string: str, *, system: TicketSystem = TICKETS
) -> list[str]:
    types = await storage.list_types(inter.bot.pool, inter.guild.id, system=system)
    needle = (string or "").lower()
    return [t["name"] for t in types if needle in t["name"].lower()][:MAX_AUTOCOMPLETE_CHOICES]


async def _button_autocomplete(
    inter: disnake.ApplicationCommandInteraction, string: str, *, system: TicketSystem = TICKETS
) -> list[str]:
    buttons = await storage.list_buttons(inter.bot.pool, inter.guild.id, system=system)
    needle = (string or "").lower()
    return [b["label"] for b in buttons if needle in b["label"].lower()][:MAX_AUTOCOMPLETE_CHOICES]


async def panel_button_count(pool, guild_id: int, *, system: TicketSystem = TICKETS) -> int:
    """Ticket types + info buttons: both are buttons on the one panel message."""
    types = await storage.list_types(pool, guild_id, system=system)
    buttons = await storage.list_buttons(pool, guild_id, system=system)
    return len(types) + len(buttons)


# --- buttons ------------------------------------------------------------------

async def on_open(inter: disnake.MessageInteraction, type_id: int, *, system: TicketSystem = TICKETS) -> None:
    """A member pressed a ticket type on the panel."""
    # Creating the channel can outlast the 3s deadline.
    await inter.response.defer(with_message=True, ephemeral=True)
    try:
        result = await service.open_ticket(
            inter.bot.pool, inter.guild, inter.author, type_id, system=system
        )
    except TicketError as exc:
        await inter.edit_original_response(content=f"⚠️ {exc}")
        return
    if result.created:
        await inter.edit_original_response(content=f"Your ticket is open: {result.channel.mention}")
    else:
        await inter.edit_original_response(
            content=f"You already have this ticket open: {result.channel.mention}"
        )


async def on_close(inter: disnake.MessageInteraction, ticket_id: int, *, system: TicketSystem = TICKETS) -> None:
    """Ask before closing: it deletes the channel."""
    pool = inter.bot.pool
    ticket = await storage.get_ticket(pool, ticket_id, system=system)
    if ticket is None or ticket["guild_id"] != inter.guild.id or ticket["closed_at"] is not None:
        await inter.response.send_message("This ticket is already closed.", ephemeral=True)
        return
    if not await service.can_close(pool, inter.author, system=system):
        await inter.response.send_message(
            "Only staff can close a ticket. Let them know when you're done.", ephemeral=True
        )
        return
    await inter.response.send_message(
        f"Close this ticket? The conversation is saved to the {system.noun} log, then this "
        "channel is deleted.",
        components=[render.confirm_close_row(ticket_id, system=system)],
        ephemeral=True,
    )


async def on_confirm(inter: disnake.MessageInteraction, ticket_id: int, *, system: TicketSystem = TICKETS) -> None:
    pool = inter.bot.pool
    # Checked again: the confirmation could have been open while a role changed.
    if not await service.can_close(pool, inter.author, system=system):
        await inter.response.send_message("Only staff can close a ticket.", ephemeral=True)
        return
    await inter.response.edit_message(content="Saving the transcript…", components=[])
    try:
        await service.close_ticket(pool, inter.guild, ticket_id, inter.author, system=system)
    except TicketError as exc:
        await inter.edit_original_response(content=f"⚠️ {exc}")
    # On success the channel (and this reply with it) is gone; nothing to say.


async def on_info(inter: disnake.MessageInteraction, button_id: int, *, system: TicketSystem = TICKETS) -> None:
    """A member pressed an info button: show its message to them alone."""
    button = await storage.get_button(inter.bot.pool, button_id, system=system)
    if button is None or button["guild_id"] != inter.guild.id:
        await inter.response.send_message("This button was removed.", ephemeral=True)
        return
    await inter.response.send_message(
        components=render.build_info_components(button),
        ephemeral=True,
        allowed_mentions=NO_PINGS,
    )


BUTTON_HANDLERS = {
    render.ACTION_OPEN: on_open,
    render.ACTION_INFO: on_info,
    render.ACTION_CLOSE: on_close,
    render.ACTION_CONFIRM: on_confirm,
}


async def _report_failure(inter: disnake.MessageInteraction) -> None:
    message = "⚠️ Something went wrong — please try again, or tell an admin."
    try:
        if inter.response.is_done():
            await inter.followup.send(message, ephemeral=True)
        else:
            await inter.response.send_message(message, ephemeral=True)
    except disnake.HTTPException:
        logger.exception("Also failed to report a ticket button failure")


def build_cog(_system: TicketSystem) -> type:
    """The Cog class for one ticket system: `/<system.command>` and its buttons.

    Defined in a function because the slash command's name and descriptions are
    fixed when the class is created. Each call makes a separate class, named
    `system.cog_name` (which is also /help's category key).
    """
    # "a event ticket" reads wrong; every other noun here starts with a consonant.
    _an = "n" if _system.noun[:1] in "aeiou" else ""

    async def _autocomplete(inter: disnake.ApplicationCommandInteraction, string: str) -> list[str]:
        return await _type_autocomplete(inter, string, system=_system)

    async def _button_autocomplete_here(
        inter: disnake.ApplicationCommandInteraction, string: str
    ) -> list[str]:
        return await _button_autocomplete(inter, string, system=_system)

    class _TicketCog(commands.Cog, name=_system.cog_name):
        system = _system

        def __init__(self, bot: commands.InteractionBot) -> None:
            self.bot = bot

        # --- listeners ------------------------------------------------------------

        @commands.Cog.listener("on_button_click")
        async def on_button_click(self, inter: disnake.MessageInteraction) -> None:
            parsed = render.parse_custom_id(
                inter.data.custom_id if inter.data else None, system=_system
            )
            if parsed is None:
                return  # not one of ours
            action, target_id = parsed
            handler = BUTTON_HANDLERS.get(action)
            if handler is None or inter.guild is None:
                return
            try:
                await handler(inter, target_id, system=_system)
            except Exception:  # noqa: BLE001 — a click must never fail silently
                logger.exception("%s button %s:%s failed", _system.title, action, target_id)
                await _report_failure(inter)

        @commands.Cog.listener()
        async def on_guild_channel_delete(self, channel: disnake.abc.GuildChannel) -> None:
            """A ticket channel deleted by hand closes its ticket.

            Otherwise the row would stay open and the member could never open that
            ticket type again. A no-op for the bot's own deletions (already closed)
            and for every non-ticket channel.
            """
            ticket = await storage.close_by_channel(self.bot.pool, channel.id, system=_system)
            if ticket is not None:
                logger.info(
                    "%s id=%s closed because its channel was deleted", _system.title, ticket["id"]
                )

        # --- /<system.command> ----------------------------------------------------

        @commands.slash_command(
            name=_system.command,
            description=f"Admin: set up and manage {_system.plural} for this server.",
            default_member_permissions=ADMIN_PERMS,
        )
        async def ticket(self, inter: disnake.ApplicationCommandInteraction) -> None:
            """Parent group; disnake never invokes this directly."""

        @ticket.sub_command(
            name="setup",
            description=f"Set the button channel, the {_system.plural} category and the log channel."
        )
        async def setup_cmd(
            self,
            inter: disnake.ApplicationCommandInteraction,
            channel: disnake.TextChannel = commands.Param(
                description=f"Where the message with the {_system.noun} buttons sits."
            ),
            category: disnake.CategoryChannel = commands.Param(
                description=f"The category new {_system.noun} channels are created under."
            ),
            log_channel: disnake.TextChannel = commands.Param(
                description="Where closed tickets' transcripts are saved (keep it staff-only)."
            ),
        ) -> None:
            problems = service.setup_problems(inter.guild, channel, category, log_channel)
            if problems:
                await inter.response.send_message(
                    f"I can't run {_system.plural} with that yet:\n" + "\n".join(f"- {p}" for p in problems),
                    ephemeral=True,
                )
                return
            before = await storage.get_config(self.bot.pool, inter.guild.id, system=_system)
            await storage.set_locations(
                self.bot.pool,
                inter.guild.id,
                panel_channel_id=channel.id,
                category_id=category.id,
                log_channel_id=log_channel.id,
                system=_system,
            )
            lines = [
                f"{_system.title_plural} are set up: buttons in {channel.mention}, "
                f"{_system.noun} channels under "
                f"**{category.name}**, transcripts to {log_channel.mention}."
            ]
            if log_channel.permissions_for(inter.guild.default_role).view_channel:
                lines.append(
                    f"⚠️ Everyone can see {log_channel.mention}, so everyone could read the "
                    "transcripts. Make it staff-only."
                )
            moved = (
                before is not None
                and before.get("panel_message_id")
                and before.get("panel_channel_id") != channel.id
            )
            if moved:
                lines.append(
                    f"The old panel in <#{before['panel_channel_id']}> still works — delete it, "
                    f"then run {_system.cmd('panel')} to post it in the new channel."
                )
            else:
                lines.append(next_steps(_system))
            await inter.response.send_message("\n".join(lines), ephemeral=True)

        @ticket.sub_command(
            name="panel",
            description=f"Write the message with the {_system.noun} buttons and post or update it.",
        )
        async def panel(
            self,
            inter: disnake.ApplicationCommandInteraction,
            image: disnake.Attachment = commands.Param(
                default=None, description="A banner shown full width under the text."
            ),
            remove_image: bool = commands.Param(default=False, description="Take the current banner off."),
            thumbnail: disnake.Attachment = commands.Param(
                default=None, description="A small picture top-right, beside the text."
            ),
            remove_thumbnail: bool = commands.Param(
                default=False, description="Take the current thumbnail off."
            ),
        ) -> None:
            config = await storage.get_config(self.bot.pool, inter.guild.id, system=_system)
            if config is None:
                await inter.response.send_message(f"Run {_system.cmd('setup')} first.", ephemeral=True)
                return
            try:
                check_image(image)
                check_image(thumbnail)
            except TicketError as exc:
                await inter.response.send_message(f"⚠️ {exc}", ephemeral=True)
                return

            async def submit(modal_inter: disnake.ModalInteraction, title, body) -> None:
                guild = modal_inter.guild
                title, body = clean_content(self.bot, guild, title, body)
                filename = await apply_image(
                    guild.id,
                    images.PANEL_STEM,
                    config.get("panel_image"),
                    image,
                    remove_image,
                    system=_system,
                )
                thumb = await apply_image(
                    guild.id,
                    images.PANEL_THUMBNAIL_STEM,
                    config.get("panel_thumbnail"),
                    thumbnail,
                    remove_thumbnail,
                    system=_system,
                )
                await storage.set_panel_content(
                    self.bot.pool,
                    guild.id,
                    title=title,
                    body=body,
                    image=filename,
                    thumbnail=thumb,
                    system=_system,
                )
                message = await service.publish_panel(self.bot.pool, guild, system=_system)
                await modal_inter.edit_original_response(content=f"The panel is up: {message.jump_url}")

            await inter.response.send_modal(
                ContentModal(
                    heading=f"{_system.title} panel",
                    title_value=config.get("panel_title"),
                    body_value=config.get("panel_body"),
                    on_submit=submit,
                    custom_id=f"{_system.custom_id_prefix}:panelmodal:{inter.id}",
                )
            )

        # --- /<command> type -----------------------------------------------------

        @ticket.sub_command_group(name="type")
        async def type_group(self, inter: disnake.ApplicationCommandInteraction) -> None:
            """Subcommand group; disnake never invokes this directly."""

        @type_group.sub_command(
            name="add",
            description=f"Add a kind of {_system.noun}: a button on the panel and its opening message.",
        )
        async def type_add(
            self,
            inter: disnake.ApplicationCommandInteraction,
            name: str = commands.Param(
                max_length=render.MAX_NAME_LENGTH, description="The button's label, e.g. Support."
            ),
            emoji: str = commands.Param(
                default=None,
                description="An emoji for the button. Custom/animated: type its name, e.g. :spin:",
            ),
            image: disnake.Attachment = commands.Param(
                default=None, description=f"A banner shown at the top of every {_system.noun} of this type."
            ),
            thumbnail: disnake.Attachment = commands.Param(
                default=None, description=f"A small picture top-right, beside the {_system.noun}'s text."
            ),
        ) -> None:
            pool = self.bot.pool
            try:
                name = render.validate_name(name)
                emoji = render.resolve_emoji(emoji, usable_emojis(self.bot, inter.guild))
                check_image(image)
                check_image(thumbnail)
                types = await storage.list_types(pool, inter.guild.id, system=_system)
                if await panel_button_count(pool, inter.guild.id, system=_system) >= render.MAX_PANEL_BUTTONS:
                    raise TicketError(
                        f"The panel already has {render.MAX_PANEL_BUTTONS} buttons ({_system.noun} "
                        "types and info buttons together), the most that fit on one message. "
                        "Remove one first."
                    )
                if any(t["name"].lower() == name.lower() for t in types):
                    raise TicketError(f"There's already a{_an} {_system.noun} type called **{name}**.")
            except TicketError as exc:
                await inter.response.send_message(f"⚠️ {exc}", ephemeral=True)
                return

            async def submit(modal_inter: disnake.ModalInteraction, title, body) -> None:
                guild = modal_inter.guild
                title, body = clean_content(self.bot, guild, title, body)
                try:
                    record = await storage.create_type(
                        pool,
                        guild.id,
                        name=name,
                        emoji=emoji,
                        title=title,
                        body=body,
                        created_by=modal_inter.author.id,
                        system=_system,
                    )
                except storage.DuplicateTypeError as exc:
                    raise TicketError(
                        f"There's already a{_an} {_system.noun} type called **{name}**."
                    ) from exc

                notes: list[str] = []
                if image is not None or thumbnail is not None:
                    # Files are named after the type's id, so they're saved second.
                    filename = thumb = None
                    try:
                        filename = await apply_image(
                            guild.id, images.type_stem(record["id"]), None, image, False, system=_system
                        )
                    except TicketError as exc:
                        notes.append(f"⚠️ Saved without the banner: {exc}")
                    try:
                        thumb = await apply_image(
                            guild.id,
                            images.type_thumbnail_stem(record["id"]),
                            None,
                            thumbnail,
                            False,
                            system=_system,
                        )
                    except TicketError as exc:
                        notes.append(f"⚠️ Saved without the thumbnail: {exc}")
                    if filename or thumb:
                        record = await storage.update_type(
                            pool,
                            record["id"],
                            name=name,
                            emoji=emoji,
                            title=title,
                            body=body,
                            image=filename,
                            thumbnail=thumb,
                            system=_system,
                        ) or record
                note = await service.refresh_panel(pool, guild, system=_system)
                if note:
                    notes.append(note)
                await modal_inter.edit_original_response(
                    content="\n".join([f"Added **{name}**. This is what its tickets open with:"] + notes)
                )
                await _send_preview(modal_inter, record, system=_system)

            await inter.response.send_modal(
                ContentModal(
                    heading=f"New {_system.noun} type: {name}",
                    title_value=None,
                    body_value=None,
                    on_submit=submit,
                    custom_id=f"{_system.custom_id_prefix}:typemodal:{inter.id}",
                )
            )

        @type_group.sub_command(
            name="edit",
            description=f"Change a{_an} {_system.noun} type's name, emoji, pictures or opening message.",
        )
        async def type_edit(
            self,
            inter: disnake.ApplicationCommandInteraction,
            name: str = commands.Param(
                autocomplete=_autocomplete, description=f"The {_system.noun} type."
            ),
            new_name: str = commands.Param(
                default=None, max_length=render.MAX_NAME_LENGTH, description="Rename the button."
            ),
            emoji: str = commands.Param(
                default=None,
                description="A new emoji for the button. Custom/animated: type its name, e.g. :spin:",
            ),
            remove_emoji: bool = commands.Param(default=False, description="Take the emoji off the button."),
            image: disnake.Attachment = commands.Param(default=None, description="A new banner."),
            remove_image: bool = commands.Param(default=False, description="Take the current banner off."),
            thumbnail: disnake.Attachment = commands.Param(
                default=None, description="A new small picture top-right, beside the text."
            ),
            remove_thumbnail: bool = commands.Param(
                default=False, description="Take the current thumbnail off."
            ),
        ) -> None:
            pool = self.bot.pool
            record = await storage.get_type_by_name(pool, inter.guild.id, name, system=_system)
            if record is None:
                await inter.response.send_message(
                    f"There's no {_system.noun} type with that name. See {_system.cmd('type list')}.",
                    ephemeral=True,
                )
                return
            try:
                final_name = render.validate_name(new_name) if new_name else record["name"]
                new_emoji = render.resolve_emoji(emoji, usable_emojis(self.bot, inter.guild))
                check_image(image)
                check_image(thumbnail)
            except TicketError as exc:
                await inter.response.send_message(f"⚠️ {exc}", ephemeral=True)
                return
            final_emoji = None if remove_emoji else (new_emoji or record.get("emoji"))

            async def submit(modal_inter: disnake.ModalInteraction, title, body) -> None:
                guild = modal_inter.guild
                title, body = clean_content(self.bot, guild, title, body)
                filename = await apply_image(
                    guild.id,
                    images.type_stem(record["id"]),
                    record.get("image"),
                    image,
                    remove_image,
                    system=_system,
                )
                thumb = await apply_image(
                    guild.id,
                    images.type_thumbnail_stem(record["id"]),
                    record.get("thumbnail"),
                    thumbnail,
                    remove_thumbnail,
                    system=_system,
                )
                try:
                    updated = await storage.update_type(
                        pool,
                        record["id"],
                        name=final_name,
                        emoji=final_emoji,
                        title=title,
                        body=body,
                        image=filename,
                        thumbnail=thumb,
                        system=_system,
                    )
                except storage.DuplicateTypeError as exc:
                    raise TicketError(
                        f"There's already a{_an} {_system.noun} type called **{final_name}**."
                    ) from exc
                if updated is None:
                    raise TicketError(f"That {_system.noun} type was removed while you were editing it.")
                lines = [
                    f"Updated **{final_name}**. New {_system.plural} open with this; {_system.plural} "
                    "already open keep the message they have."
                ]
                note = await service.refresh_panel(pool, guild, system=_system)
                if note:
                    lines.append(note)
                await modal_inter.edit_original_response(content="\n".join(lines))
                await _send_preview(modal_inter, updated, system=_system)

            await inter.response.send_modal(
                ContentModal(
                    heading=f"Edit {_system.noun} type: {record['name']}",
                    title_value=record.get("title"),
                    body_value=record.get("body"),
                    on_submit=submit,
                    custom_id=f"{_system.custom_id_prefix}:typemodal:{inter.id}",
                )
            )

        @type_group.sub_command(
            name="remove", description=f"Remove a{_an} {_system.noun} type and its button."
        )
        async def type_remove(
            self,
            inter: disnake.ApplicationCommandInteraction,
            name: str = commands.Param(
                autocomplete=_autocomplete, description=f"The {_system.noun} type."
            ),
        ) -> None:
            await inter.response.defer(ephemeral=True)
            pool = self.bot.pool
            record = await storage.get_type_by_name(pool, inter.guild.id, name, system=_system)
            if record is None or not await storage.remove_type(
                pool, inter.guild.id, record["id"], system=_system
            ):
                await inter.edit_original_response(
                    content=(
                        f"There's no {_system.noun} type with that name. "
                        f"See {_system.cmd('type list')}."
                    )
                )
                return
            await images.delete(inter.guild.id, record.get("image"), system=_system)
            await images.delete(inter.guild.id, record.get("thumbnail"), system=_system)
            lines = [
                f"Removed **{record['name']}**. {_system.title_plural} of that type that are already "
                "open stay open and can still be closed."
            ]
            note = await service.refresh_panel(pool, inter.guild, system=_system)
            if note:
                lines.append(note)
            await inter.edit_original_response(content="\n".join(lines))

        @type_group.sub_command(name="list", description=f"List this server's {_system.noun} types.")
        async def type_list(self, inter: disnake.ApplicationCommandInteraction) -> None:
            types = await storage.list_types(self.bot.pool, inter.guild.id, system=_system)
            if not types:
                await inter.response.send_message(
                    f"No {_system.noun} types yet — add one with {_system.cmd('type add')}.",
                    ephemeral=True,
                )
                return
            lines = []
            for t in types:
                label = f"{t['emoji']} " if t.get("emoji") else ""
                extras = [t["title"]] if t.get("title") else []
                if t.get("image"):
                    extras.append("has a banner")
                if t.get("thumbnail"):
                    extras.append("has a thumbnail")
                lines.append(f"- {label}**{t['name']}**" + (f" — {', '.join(extras)}" if extras else ""))
            await inter.response.send_message("\n".join(lines), ephemeral=True, allowed_mentions=NO_PINGS)

        # --- /<command> button ---------------------------------------------------
        # Info buttons: sit on the panel next to the ticket types, but pressing
        # one only shows its message to the person who pressed it.

        @ticket.sub_command_group(name="button")
        async def button_group(self, inter: disnake.ApplicationCommandInteraction) -> None:
            """Subcommand group; disnake never invokes this directly."""

        @button_group.sub_command(
            name="add",
            description="Add a panel button that shows a message only the person who clicks sees.",
        )
        async def button_add(
            self,
            inter: disnake.ApplicationCommandInteraction,
            label: str = commands.Param(
                max_length=render.MAX_NAME_LENGTH, description="The button's label, e.g. Rules."
            ),
            emoji: str = commands.Param(
                default=None,
                description="An emoji for the button. Custom/animated: type its name, e.g. :spin:",
            ),
        ) -> None:
            pool = self.bot.pool
            try:
                label = render.validate_name(label, "The button's label")
                emoji = render.resolve_emoji(emoji, usable_emojis(self.bot, inter.guild))
                if await panel_button_count(pool, inter.guild.id, system=_system) >= render.MAX_PANEL_BUTTONS:
                    raise TicketError(
                        f"The panel already has {render.MAX_PANEL_BUTTONS} buttons, the most that "
                        "fit on one message. Remove one first."
                    )
                if await storage.get_button_by_label(pool, inter.guild.id, label, system=_system):
                    raise TicketError(f"There's already a button called **{label}**.")
            except TicketError as exc:
                await inter.response.send_message(f"⚠️ {exc}", ephemeral=True)
                return

            async def submit(modal_inter: disnake.ModalInteraction, title, body) -> None:
                guild = modal_inter.guild
                title, body = clean_content(self.bot, guild, title, body)
                try:
                    record = await storage.create_button(
                        pool,
                        guild.id,
                        label=label,
                        emoji=emoji,
                        title=title,
                        body=body,
                        created_by=modal_inter.author.id,
                        system=_system,
                    )
                except storage.DuplicateButtonError as exc:
                    raise TicketError(f"There's already a button called **{label}**.") from exc
                lines = [f"Added **{label}**. Pressing it shows this, to that person only:"]
                note = await service.refresh_panel(pool, guild, system=_system)
                if note:
                    lines.append(note)
                await modal_inter.edit_original_response(content="\n".join(lines))
                await _send_info_preview(modal_inter, record)

            await inter.response.send_modal(
                ContentModal(
                    heading=f"New button: {label}",
                    title_value=None,
                    body_value=None,
                    on_submit=submit,
                    custom_id=f"{_system.custom_id_prefix}:buttonmodal:{inter.id}",
                )
            )

        @button_group.sub_command(name="edit", description="Change an info button's label, emoji or message.")
        async def button_edit(
            self,
            inter: disnake.ApplicationCommandInteraction,
            label: str = commands.Param(
                autocomplete=_button_autocomplete_here, description="The button."
            ),
            new_label: str = commands.Param(
                default=None, max_length=render.MAX_NAME_LENGTH, description="Rename the button."
            ),
            emoji: str = commands.Param(
                default=None,
                description="A new emoji for the button. Custom/animated: type its name, e.g. :spin:",
            ),
            remove_emoji: bool = commands.Param(default=False, description="Take the emoji off the button."),
        ) -> None:
            pool = self.bot.pool
            record = await storage.get_button_by_label(pool, inter.guild.id, label, system=_system)
            if record is None:
                await inter.response.send_message(
                    f"There's no button with that label. See {_system.cmd('button list')}.",
                    ephemeral=True,
                )
                return
            try:
                final_label = (
                    render.validate_name(new_label, "The button's label") if new_label else record["label"]
                )
                new_emoji = render.resolve_emoji(emoji, usable_emojis(self.bot, inter.guild))
            except TicketError as exc:
                await inter.response.send_message(f"⚠️ {exc}", ephemeral=True)
                return
            final_emoji = None if remove_emoji else (new_emoji or record.get("emoji"))

            async def submit(modal_inter: disnake.ModalInteraction, title, body) -> None:
                guild = modal_inter.guild
                title, body = clean_content(self.bot, guild, title, body)
                try:
                    updated = await storage.update_button(
                        pool,
                        record["id"],
                        label=final_label,
                        emoji=final_emoji,
                        title=title,
                        body=body,
                        system=_system,
                    )
                except storage.DuplicateButtonError as exc:
                    raise TicketError(f"There's already a button called **{final_label}**.") from exc
                if updated is None:
                    raise TicketError("That button was removed while you were editing it.")
                lines = [f"Updated **{final_label}**. Pressing it now shows:"]
                note = await service.refresh_panel(pool, guild, system=_system)
                if note:
                    lines.append(note)
                await modal_inter.edit_original_response(content="\n".join(lines))
                await _send_info_preview(modal_inter, updated)

            await inter.response.send_modal(
                ContentModal(
                    heading=f"Edit button: {record['label']}",
                    title_value=record.get("title"),
                    body_value=record.get("body"),
                    on_submit=submit,
                    custom_id=f"{_system.custom_id_prefix}:buttonmodal:{inter.id}",
                )
            )

        @button_group.sub_command(name="remove", description="Remove an info button from the panel.")
        async def button_remove(
            self,
            inter: disnake.ApplicationCommandInteraction,
            label: str = commands.Param(
                autocomplete=_button_autocomplete_here, description="The button."
            ),
        ) -> None:
            await inter.response.defer(ephemeral=True)
            pool = self.bot.pool
            record = await storage.get_button_by_label(pool, inter.guild.id, label, system=_system)
            if record is None or not await storage.remove_button(
                pool, inter.guild.id, record["id"], system=_system
            ):
                await inter.edit_original_response(
                    content=f"There's no button with that label. See {_system.cmd('button list')}."
                )
                return
            lines = [f"Removed **{record['label']}** from the panel."]
            note = await service.refresh_panel(pool, inter.guild, system=_system)
            if note:
                lines.append(note)
            await inter.edit_original_response(content="\n".join(lines))

        @button_group.sub_command(name="list", description="List this panel's info buttons.")
        async def button_list(self, inter: disnake.ApplicationCommandInteraction) -> None:
            buttons = await storage.list_buttons(self.bot.pool, inter.guild.id, system=_system)
            if not buttons:
                await inter.response.send_message(
                    f"No info buttons yet — add one with {_system.cmd('button add')}.", ephemeral=True
                )
                return
            lines = []
            for b in buttons:
                label = f"{b['emoji']} " if b.get("emoji") else ""
                lines.append(f"- {label}**{b['label']}**" + (f" — {b['title']}" if b.get("title") else ""))
            await inter.response.send_message("\n".join(lines), ephemeral=True, allowed_mentions=NO_PINGS)

        # --- /<command> role -----------------------------------------------------

        @ticket.sub_command_group(name="role")
        async def role_group(self, inter: disnake.ApplicationCommandInteraction) -> None:
            """Subcommand group; disnake never invokes this directly."""

        @role_group.sub_command(
            name="add", description=f"Let a role see every {_system.noun} and close them."
        )
        async def role_add(
            self,
            inter: disnake.ApplicationCommandInteraction,
            role: disnake.Role = commands.Param(description="The staff role."),
        ) -> None:
            pool = self.bot.pool
            if role.is_default():
                await inter.response.send_message(
                    f"@everyone can't be {_system.noun} staff — {_system.plural} would stop being "
                    "private.",
                    ephemeral=True,
                )
                return
            current = await storage.list_staff_roles(pool, inter.guild.id, system=_system)
            if role.id not in current and len(current) >= render.MAX_STAFF_ROLES:
                await inter.response.send_message(
                    f"This server already has {render.MAX_STAFF_ROLES} {_system.noun} staff roles. "
                    "Remove one first.",
                    ephemeral=True,
                )
                return
            added = await storage.add_staff_role(
                pool, inter.guild.id, role.id, inter.author.id, system=_system
            )
            if not added:
                await inter.response.send_message(
                    f"{role.mention} is already {_system.noun} staff.",
                    ephemeral=True,
                    allowed_mentions=NO_PINGS,
                )
                return
            lines = [
                f"{role.mention} is now {_system.noun} staff: it can close {_system.plural} right "
                f"away, and it will see and be pinged in every {_system.noun} opened from now on. "
                f"{_system.title_plural} already open aren't changed."
            ]
            if not role.mentionable and not inter.guild.me.guild_permissions.mention_everyone:
                lines.append(
                    "⚠️ That role isn't mentionable and I don't have Mention Everyone, so new "
                    f"{_system.plural} won't notify it until one of those changes."
                )
            await inter.response.send_message("\n".join(lines), ephemeral=True, allowed_mentions=NO_PINGS)

        @role_group.sub_command(
            name="remove", description=f"Stop a role from seeing and closing {_system.plural}."
        )
        async def role_remove(
            self,
            inter: disnake.ApplicationCommandInteraction,
            role: disnake.Role = commands.Param(description="The staff role."),
        ) -> None:
            removed = await storage.remove_staff_role(
                self.bot.pool, inter.guild.id, role.id, system=_system
            )
            if not removed:
                await inter.response.send_message(
                    f"{role.mention} isn't {_system.noun} staff. See {_system.cmd('role list')}.",
                    ephemeral=True,
                    allowed_mentions=NO_PINGS,
                )
                return
            await inter.response.send_message(
                f"{role.mention} is no longer {_system.noun} staff: it can't close {_system.plural}, "
                f"and won't be added to new ones. It can still see {_system.plural} that are already "
                "open.",
                ephemeral=True,
                allowed_mentions=NO_PINGS,
            )

        @role_group.sub_command(
            name="list", description=f"List the roles that can see and close {_system.plural}."
        )
        async def role_list(self, inter: disnake.ApplicationCommandInteraction) -> None:
            role_ids = await storage.list_staff_roles(self.bot.pool, inter.guild.id, system=_system)
            if not role_ids:
                await inter.response.send_message(
                    f"No {_system.noun} staff roles — only admins can see and close {_system.plural}. "
                    f"Add one with {_system.cmd('role add')}.",
                    ephemeral=True,
                )
                return
            await inter.response.send_message(
                f"{_system.title} staff: " + ", ".join(f"<@&{rid}>" for rid in role_ids),
                ephemeral=True,
                allowed_mentions=NO_PINGS,
            )


    _TicketCog.__name__ = _TicketCog.__qualname__ = _system.cog_name
    return _TicketCog


TicketCommands = build_cog(TICKETS)


def setup(bot: commands.InteractionBot) -> None:
    bot.add_cog(TicketCommands(bot))
