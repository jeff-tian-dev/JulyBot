"""/managesub — the Stripe customer portal link, for subscribers to cancel or change their card.

Open to everyone and usable in a DM with the bot: it only shows a link, reads
no server data, and the reply is ephemeral. The portal is hosted by Stripe; a
buyer signs in with the email they paid with, so the bot never needs to know
which subscription is theirs.
"""
from __future__ import annotations

import disnake
from disnake.ext import commands

from config.settings import settings

PERSONAL_CONTEXTS = disnake.InteractionContextTypes(guild=True, bot_dm=True)
EMBED_COLOUR = 0xEC4899


def build_managesub_reply() -> dict:
    """send_message kwargs: the portal link, or a note that it isn't set up."""
    if not settings.STRIPE_PORTAL_URL:
        return {
            "content": "Subscription management isn't set up yet — ask a staff member.",
            "ephemeral": True,
        }
    embed = disnake.Embed(
        title="Manage your subscription",
        description=(
            "Cancel, or update the card you pay with, on Stripe's secure page. "
            "Sign in with the **email you used at checkout**.\n\n"
            "Cancelling stops the next charge; you keep access until the end of the "
            "period you've already paid for."
        ),
        colour=EMBED_COLOUR,
    )
    view = disnake.ui.View()
    view.add_item(
        disnake.ui.Button(
            style=disnake.ButtonStyle.link, label="Manage subscription", url=settings.STRIPE_PORTAL_URL
        )
    )
    return {"embed": embed, "view": view, "ephemeral": True}


class ManageSubCommands(commands.Cog):
    def __init__(self, bot: commands.InteractionBot) -> None:
        self.bot = bot

    @commands.slash_command(
        name="managesub",
        description="Cancel your subscription or update your card.",
        contexts=PERSONAL_CONTEXTS,
    )
    async def managesub(self, inter: disnake.ApplicationCommandInteraction) -> None:
        await inter.response.send_message(**build_managesub_reply())


def setup(bot: commands.InteractionBot) -> None:
    bot.add_cog(ManageSubCommands(bot))
