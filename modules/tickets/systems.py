"""The ticket systems a server can run side by side: regular tickets and event tickets.

Both work identically — same commands, buttons, channels and transcripts — but
each has its own tables, its own setup (panel channel, category, log channel),
its own ticket types and staff roles, its own ticket numbers, its own image
folder and its own button custom_ids. Everything in modules/tickets takes a
`system` argument and defaults to TICKETS, the original system.

Table names are interpolated into SQL from these constants only — never from
input — so storage stays raw SQL with no injection surface.

Adding a third system: add a TicketSystem here, its DDL to database/models.py,
and a Cog module calling `ticket_commands.build_cog(<system>)`.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class TicketSystem:
    command: str  # the slash command group, e.g. "ticket" -> /ticket
    noun: str  # lowercase singular used in messages, e.g. "event ticket"
    custom_id_prefix: str  # first part of every button id; must be unique per system
    channel_prefix: str  # ticket channels are <prefix>-<3 letters>-<number>
    image_subdir: str  # under TICKET_IMAGE_DIR; "" = the original layout
    cog_name: str  # Cog class name (also /help's category key)
    config_table: str
    types_table: str
    staff_table: str
    tickets_table: str
    buttons_table: str  # info buttons on the panel (reply privately, open nothing)

    @property
    def plural(self) -> str:
        return f"{self.noun}s"

    @property
    def title(self) -> str:
        return self.noun[:1].upper() + self.noun[1:]

    @property
    def title_plural(self) -> str:
        return f"{self.title}s"

    def cmd(self, sub: str = "") -> str:
        """`/ticket setup` — a command reference for a message, in backticks."""
        return f"`/{self.command}{' ' + sub if sub else ''}`"


TICKETS = TicketSystem(
    command="ticket",
    noun="ticket",
    custom_id_prefix="ticket",
    channel_prefix="ticket",
    image_subdir="",
    cog_name="TicketCommands",
    config_table="ticket_config",
    types_table="ticket_types",
    staff_table="ticket_staff_roles",
    tickets_table="tickets",
    buttons_table="ticket_panel_buttons",
)

EVENT_TICKETS = TicketSystem(
    command="eventticket",
    noun="event ticket",
    custom_id_prefix="eventticket",
    channel_prefix="event",
    image_subdir="events",
    cog_name="EventTicketCommands",
    config_table="event_ticket_config",
    types_table="event_ticket_types",
    staff_table="event_ticket_staff_roles",
    tickets_table="event_tickets",
    buttons_table="event_ticket_panel_buttons",
)

ALL_SYSTEMS = (TICKETS, EVENT_TICKETS)
