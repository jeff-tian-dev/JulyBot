"""Render purchase-agreement content.

Pool-free and Discord-send-free, so it's unit-testable without a bot or
database. Persistence lives in storage.py.

Everything here must handle THREE row shapes in the agreements table, and the
dual/triple support is the thing most likely to regress:
  1. Historical moderator-driven rows: payer_name / payment_method /
     payment_contact populated for a PayPal/Venmo/Wise payment.
  2. Rows from the in-Discord agreement step: signed_at and agreement_text set.
  3. Current /subscribe rows: terms accepted in Stripe Checkout, so signed_at
     is NULL and agreement_text is empty.
Shapes 1 and 2 are historical but carry real dispute evidence, so none of these
renderers may assume a field is present.

Shape 3 has a variant: `product_name` is set once the purchase is known — at
confirmation, from the Stripe Payment Link the chosen payment came through
(see modules/subscriptions/payment_links.py), or at creation on historical
`/product sell` rows. A pending purchase made with `/subscribe` has none yet,
because the buyer picks what to buy on the website. `product_name` is read with
`.get` because rows and test fixtures predating the column don't carry it. See
the table comment in database/models.py.
"""
from __future__ import annotations

from datetime import datetime, timezone

import disnake

from modules.agreements.document import AGREEMENT_SUMMARY


# Load-bearing: a dispute cites what the buyer was shown, and both an unexpected
# renewal and an unexpected lapse produce chargebacks. Legends subscriptions renew
# every 4 weeks (modules/subscriptions/legends.py); everything else is one-time.
# If either billing model changes, change this in the same commit.
BILLING_DISCLOSURE = (
    "**Legends subscriptions renew automatically every 4 weeks** until you cancel "
    "(cancel anytime with `/managesub`). **Everything else is a one-time payment** "
    "and is not charged again. Checkout shows which one you're buying."
)

AGREEMENT_EMBED_COLOUR = 0x2ECC71
VOIDED_EMBED_COLOUR = 0x95A5A6


def _relative_timestamp(dt: datetime) -> str:
    """A Discord `<t:…:R>` token, which renders as e.g. '3 hours ago'.

    `signed_at`/`voided_at` are naive TIMESTAMPs written by NOW(), so they're
    read as UTC (Supabase runs UTC).
    """
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return f"<t:{int(dt.timestamp())}:R>"


def _absolute_utc(dt: datetime) -> str:
    """A plain UTC timestamp string for a receipt document (no Discord markup —
    a downloaded file won't render <t:…> tokens)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M:%S UTC")


def status_embed(record) -> disnake.Embed:
    """The purchase status message, rendered for whichever stage the row is in.

    One embed edited in place as the purchase progresses, so the ticket shows a
    single running record rather than a pile of messages: pending -> signed ->
    confirmed, or voided from any of them.
    """
    buyer = f"<@{record['buyer_id']}>"

    if record["voided_at"]:
        embed = disnake.Embed(
            title="Purchase Cancelled",
            description=f"This purchase for {buyer} was cancelled.",
            colour=VOIDED_EMBED_COLOUR,
        )
        embed.add_field(
            name="Cancelled",
            value=f"{_relative_timestamp(record['voided_at'])} — {record['void_reason']}",
            inline=False,
        )
        return embed

    product = record.get("product_name")

    if record["confirmed_at"]:
        if product:
            embed = disnake.Embed(
                title=f"Purchase Confirmed — {product}",
                description=(
                    f"{buyer}'s payment for **{product}** has been matched to a "
                    "Stripe payment."
                ),
                colour=AGREEMENT_EMBED_COLOUR,
            )
        else:
            how = (
                f"has been confirmed ({record['payment_method']})"
                if record["payment_method"]
                else "has been matched to a Stripe subscription"
            )
            embed = disnake.Embed(
                title="Purchase Confirmed",
                description=f"{buyer}'s payment {how}. Access can now be set up.",
                colour=AGREEMENT_EMBED_COLOUR,
            )
        if record["payer_name"]:
            embed.add_field(name="Paid by", value=record["payer_name"], inline=False)
        if record["signed_at"]:
            embed.add_field(
                name="Agreed",
                value=_relative_timestamp(record["signed_at"]),
                inline=True,
            )
        embed.add_field(
            name="Confirmed",
            value=(
                f"{_relative_timestamp(record['confirmed_at'])}"
                f" by <@{record['confirmed_by']}>"
            ),
            inline=True,
        )
        return embed

    if record["signed_at"]:
        if record["payment_method"]:
            nxt = (
                f"**Next:** a moderator will confirm the {record['payment_method']} "
                "payment here."
            )
        else:
            nxt = (
                "**Next:** buy your tier on our website below and pay through Stripe there. Once the payment "
                "shows up in Stripe, a moderator will confirm it here."
            )
        embed = disnake.Embed(
            title="Purchase Agreement — Signed",
            description=f"{buyer} has accepted the Terms and Conditions.\n\n{nxt}",
            colour=AGREEMENT_EMBED_COLOUR,
        )
        embed.add_field(
            name="Agreed", value=_relative_timestamp(record["signed_at"]), inline=False
        )
        return embed

    if record["payment_method"]:
        # A purchase paid outside Stripe: the buyer never sees Stripe's
        # checkout, so signing here is the only consent record there will be.
        amount = record["amount_cents"]
        paid = f" of **${amount / 100:.2f}**" if amount else ""
        embed = disnake.Embed(
            title="Purchase — Agreement Required",
            description=(
                f"**{buyer}:** a payment{paid} by **{record['payment_method']}** has "
                "been recorded for you.\n\n"
                f"{AGREEMENT_SUMMARY}\n\n"
                "A moderator will then confirm the payment."
            ),
            colour=AGREEMENT_EMBED_COLOUR,
        )
        if record["payer_name"]:
            embed.add_field(name="Paid by", value=record["payer_name"], inline=True)
        embed.add_field(name="Method", value=record["payment_method"], inline=True)
        return embed

    if product:
        embed = disnake.Embed(
            title=f"Purchase — {product}",
            description=(
                f"**{buyer}:** pay for **{product}** with the button below through "
                "Stripe. You'll accept the Terms and Conditions as part of Stripe's "
                "checkout.\n\n"
                f"{BILLING_DISCLOSURE}"
            ),
            colour=AGREEMENT_EMBED_COLOUR,
        )
        embed.add_field(
            name="Waiting on",
            value=(
                "the payment to go through. A moderator will confirm it here once it "
                "shows up in Stripe."
            ),
            inline=False,
        )
        return embed

    # What's for sale, prices and how long access lasts are on the website (its
    # Terms define them), so this copy only states what stays true however the
    # site changes: which purchases renew, and how to stop that.
    embed = disnake.Embed(
        title="Purchase",
        description=(
            f"**{buyer}:** pick what you're buying with a button below and pay "
            "through Stripe on our website. You'll accept the Terms and Conditions "
            "at checkout.\n\n"
            f"{BILLING_DISCLOSURE}"
        ),
        colour=AGREEMENT_EMBED_COLOUR,
    )
    embed.add_field(
        name="Waiting on",
        value=(
            "the payment to go through. A moderator will confirm it here once it "
            "shows up in Stripe."
        ),
        inline=False,
    )
    return embed


def receipt_text(
    record,
    *,
    buyer_label: str,
    sender_label: str | None = None,
    voided_by_label: str | None = None,
    confirmed_by_label: str | None = None,
) -> str:
    """Plain-text purchase record, for forwarding to a payment processor.

    Not tied to Discord's embed limits. Historical rows carry the exact
    agreement text the buyer signed, so it is reproduced verbatim rather than
    pointed at a possibly-since-edited template. Purchases made since terms
    moved into Stripe Checkout have no such transcript — the consent record
    lives in Stripe, and the document says so rather than printing a blank.

    Payment and sender lines are omitted entirely when NULL rather than
    printed as "None".
    """
    lines = [
        "PURCHASE AGREEMENT RECEIPT",
        "=" * 27,
        f"Agreement ID: #{record['id']}",
        f"Buyer: {buyer_label} (discord id {record['buyer_id']})",
    ]

    if record.get("product_name"):
        lines.append(f"Product: {record['product_name']}")
    if record["payer_name"]:
        lines.append(f"Payer Name: {record['payer_name']}")
    if record["payment_method"]:
        lines.append(f"Payment Method: {record['payment_method']}")
    if record["payment_contact"]:
        lines.append(f"Payment Contact: {record['payment_contact']}")
    if record["order_ref"]:
        lines.append(f"Order Ref: {record['order_ref']}")
    if record["amount_cents"]:
        lines.append(f"Amount Paid: ${record['amount_cents'] / 100:.2f} USD")

    if record["signed_at"]:
        lines.append(f"Signed At: {_absolute_utc(record['signed_at'])}")
        lines.append("Status: SIGNED")
    elif not record["confirmed_at"]:
        # Purchases made since terms moved into Stripe Checkout have no
        # in-Discord signature, so "not yet signed" would be misleading on a
        # confirmed one; only an unconfirmed purchase is genuinely incomplete.
        lines.append("Status: AWAITING PAYMENT")

    if record["confirmed_at"]:
        lines.append(f"Payment Confirmed At: {_absolute_utc(record['confirmed_at'])}")
        lines.append(
            f"Payment Confirmed By: {confirmed_by_label or record['confirmed_by']} "
            f"(discord id {record['confirmed_by']})"
        )
        if record["payment_method"]:
            lines.append(
                f"  (Payment received by {record['payment_method']} and confirmed by"
            )
            lines.append("   the moderator named above.)")
        elif record.get("product_name"):
            lines.append("  (Matched to a successful Stripe payment at confirmation time by")
            lines.append("   the moderator named above.)")
        else:
            lines.append(
                "  (Matched to a live Stripe subscription at confirmation time by"
            )
            lines.append("   the moderator named above.)")
        if not record["signed_at"]:
            lines.append(
                "  (Terms and Conditions were accepted by the buyer during Stripe"
            )
            lines.append("   Checkout; that consent record is held by Stripe.)")

    if record["sent_by"]:
        lines.append(f"Sent By: {sender_label or record['sent_by']} (discord id {record['sent_by']})")

    if record["voided_at"]:
        lines.append("")
        lines.append(f"VOIDED: {_absolute_utc(record['voided_at'])}")
        lines.append(f"Voided By: {voided_by_label or record['voided_by']}")
        lines.append(f"Void Reason: {record['void_reason']}")

    if record["agreement_text"]:
        lines.append("")
        lines.append("--- AGREEMENT TEXT AS SIGNED ---")
        lines.append(record["agreement_text"])
    else:
        # No in-Discord signature on this purchase: terms were accepted in
        # Stripe Checkout, so there is no transcript to reproduce here. Printing
        # an empty section would read as data loss.
        lines.append("")
        lines.append("--- TERMS AND CONDITIONS ---")
        lines.append(
            "Accepted by the buyer during Stripe Checkout. The consent record, "
            "including the terms shown and when they were accepted, is held by "
            "Stripe and available from the Stripe Dashboard."
        )

    return "\n".join(lines)


def lookup_embed(buyer_id: int, rows) -> disnake.Embed:
    """The /agreement lookup panel: every agreement signed by a buyer."""
    if not rows:
        return disnake.Embed(
            title="Agreements",
            description=f"No agreements found for <@{buyer_id}>.",
            colour=AGREEMENT_EMBED_COLOUR,
        )

    lines = []
    for row in rows:
        if row["voided_at"]:
            status = f"⚠️ VOIDED — {row['void_reason']}"
        elif row["confirmed_at"]:
            status = f"💳 Paid — confirmed {_relative_timestamp(row['confirmed_at'])}"
        elif row["signed_at"]:
            status = f"✅ Signed {_relative_timestamp(row['signed_at'])} — payment unconfirmed"
        else:
            status = "⌛ Pending"
        order = f" ({row['order_ref']})" if row["order_ref"] else ""
        product = f" · {row['product_name']}" if row.get("product_name") else ""
        line = f"**#{row['id']}**{order}{product} — {status}"
        # Only historical moderator-flow rows carry payment details.
        if row["payment_method"] and row["payer_name"]:
            line += f"\n{row['payment_method']}: {row['payer_name']}"
            if row["payment_contact"]:
                line += f" ({row['payment_contact']})"
        lines.append(line)

    embed = disnake.Embed(
        title="Agreements",
        description="\n\n".join(lines),
        colour=AGREEMENT_EMBED_COLOUR,
    )
    embed.set_footer(text=f"{len(rows)} agreement(s) for this buyer")
    return embed


__all__ = [
    "AGREEMENT_EMBED_COLOUR",
    "VOIDED_EMBED_COLOUR",
    "lookup_embed",
    "receipt_text",
    "status_embed",
]
