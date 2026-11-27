"""/eventticket — a second, separate ticket system for events.

Works exactly like /ticket (same subcommands, buttons, channels, transcripts),
but has its own setup, panel, ticket types, staff roles, ticket numbers and
images, stored in the event_ticket_* tables. The Cog is built from the same
definition as /ticket — see `ticket_commands.build_cog`.
"""
from __future__ import annotations

from disnake.ext import commands

from discord_bot.commands.ticket_commands import build_cog
from modules.tickets.systems import EVENT_TICKETS

EventTicketCommands = build_cog(EVENT_TICKETS)


def setup(bot: commands.InteractionBot) -> None:
    bot.add_cog(EventTicketCommands(bot))
