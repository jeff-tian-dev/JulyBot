"""Info buttons on a ticket panel (/ticket button add|edit|remove|list): pressing
one shows its message only to the person who pressed it, and opens nothing."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from discord_bot.commands import event_ticket_commands as etc
from discord_bot.commands import ticket_commands as tc
from modules.tickets import render, service, storage
from modules.tickets.systems import EVENT_TICKETS, TICKETS

GUILD_ID = 7


def _button(**overrides) -> dict:
    row = {"id": 5, "guild_id": GUILD_ID, "label": "Rules", "emoji": "📜",
           "title": "Server rules", "body": "Be nice."}
    row.update(overrides)
    return row


def _type(**overrides) -> dict:
    row = {"id": 3, "guild_id": GUILD_ID, "name": "Support", "emoji": None}
    row.update(overrides)
    return row


def _interaction(custom_id: str | None = None) -> MagicMock:
    inter = MagicMock()
    inter.id = 1
    inter.guild.id = GUILD_ID
    inter.guild.emojis = []
    inter.author.id = 555
    inter.data.custom_id = custom_id
    inter.bot.pool = "pool"
    inter.response.send_message = AsyncMock()
    inter.response.send_modal = AsyncMock()
    inter.response.defer = AsyncMock()
    inter.response.is_done = MagicMock(return_value=False)
    inter.edit_original_response = AsyncMock()
    inter.followup.send = AsyncMock()
    return inter


def _cog(cls=tc.TicketCommands):
    cog = cls(MagicMock())
    cog.bot.pool = "pool"
    cog.bot.emojis = []
    return cog


def _sent_text(inter) -> str:
    call = inter.response.send_message.await_args
    return call.args[0] if call.args else call.kwargs.get("content", "")


def _ids(components) -> list[str]:
    rows = [c for c in components[0].children if hasattr(c, "children") and c.children
            and hasattr(c.children[0], "custom_id")]
    return [b.custom_id for row in rows for b in row.children]


# --- rendering ----------------------------------------------------------------


def test_panel_shows_ticket_types_then_info_buttons() -> None:
    components = render.build_panel_components(
        {"panel_title": "Help"}, [_type()], image_filename=None, info_buttons=[_button()]
    )
    assert _ids(components) == ["ticket:open:3", "ticket:info:5"]


def test_event_panels_give_info_buttons_event_ids() -> None:
    components = render.build_panel_components(
        {"panel_title": "Help"}, [], image_filename=None, info_buttons=[_button()],
        system=EVENT_TICKETS,
    )
    assert _ids(components) == ["eventticket:info:5"]


def test_the_panel_never_carries_more_than_discords_25_buttons() -> None:
    types = [_type(id=i, name=f"T{i}") for i in range(20)]
    buttons = [_button(id=100 + i, label=f"B{i}") for i in range(10)]
    components = render.build_panel_components(
        {"panel_title": "x"}, types, image_filename=None, info_buttons=buttons
    )
    assert len(_ids(components)) == render.MAX_PANEL_BUTTONS == 25


def test_info_reply_is_the_buttons_title_and_message() -> None:
    (container,) = render.build_info_components(_button())
    texts = [c.content for c in container.children if hasattr(c, "content")]
    assert texts == ["## Server rules", "Be nice."]


# --- clicking -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_listener_routes_info_clicks() -> None:
    inter = _interaction("ticket:info:5")
    handler = AsyncMock()
    with patch.dict(tc.BUTTON_HANDLERS, {"info": handler}):
        await _cog().on_button_click(inter)
    handler.assert_awaited_once_with(inter, 5, system=TICKETS)


@pytest.mark.asyncio
async def test_pressing_an_info_button_replies_to_that_person_only() -> None:
    inter = _interaction()
    with patch.object(storage, "get_button", AsyncMock(return_value=_button())) as get:
        await tc.on_info(inter, 5, system=EVENT_TICKETS)
    get.assert_awaited_once_with("pool", 5, system=EVENT_TICKETS)
    kwargs = inter.response.send_message.await_args.kwargs
    assert kwargs["ephemeral"] is True
    assert kwargs["components"][0].children[0].content == "## Server rules"


@pytest.mark.asyncio
@pytest.mark.parametrize("record", [None, _button(guild_id=999)])
async def test_a_removed_or_foreign_button_says_so(record) -> None:
    inter = _interaction()
    with patch.object(storage, "get_button", AsyncMock(return_value=record)):
        await tc.on_info(inter, 5)
    assert _sent_text(inter) == "This button was removed."
    assert inter.response.send_message.await_args.kwargs["ephemeral"] is True


# --- /ticket button add -------------------------------------------------------


def _patch_counts(types=0, buttons=0):
    return (
        patch.object(storage, "list_types", AsyncMock(return_value=[_type(id=i) for i in range(types)])),
        patch.object(storage, "list_buttons", AsyncMock(return_value=[_button(id=i) for i in range(buttons)])),
    )


@pytest.mark.asyncio
async def test_button_add_refuses_when_the_panel_is_full() -> None:
    cog, inter = _cog(), _interaction()
    a, b = _patch_counts(types=20, buttons=5)
    with a, b:
        await cog.button_add.callback(cog, inter, label="Rules", emoji=None)
    assert "25 buttons" in _sent_text(inter)
    inter.response.send_modal.assert_not_awaited()


@pytest.mark.asyncio
async def test_type_add_counts_info_buttons_against_the_limit() -> None:
    cog, inter = _cog(), _interaction()
    a, b = _patch_counts(types=24, buttons=1)
    with a, b:
        await cog.type_add.callback(cog, inter, name="New", emoji=None, image=None, thumbnail=None)
    assert "25 buttons" in _sent_text(inter)
    inter.response.send_modal.assert_not_awaited()


@pytest.mark.asyncio
async def test_button_add_refuses_a_taken_label() -> None:
    cog, inter = _cog(), _interaction()
    a, b = _patch_counts()
    with a, b, patch.object(storage, "get_button_by_label", AsyncMock(return_value=_button())):
        await cog.button_add.callback(cog, inter, label="rules", emoji=None)
    assert "already a button called **rules**" in _sent_text(inter)


@pytest.mark.asyncio
async def test_button_add_saves_from_the_form_updates_the_panel_and_previews() -> None:
    cog, inter = _cog(), _interaction()
    a, b = _patch_counts()
    with a, b, patch.object(storage, "get_button_by_label", AsyncMock(return_value=None)):
        await cog.button_add.callback(cog, inter, label="  Rules ", emoji="📜")
    modal = inter.response.send_modal.await_args.args[0]

    submit = _interaction()
    submit.text_values = {"title": "Server rules", "body": "Be nice."}
    with patch.object(storage, "create_button", AsyncMock(return_value=_button())) as create, \
            patch.object(service, "refresh_panel", AsyncMock(return_value=None)) as refresh:
        await modal.callback(submit)
    assert create.await_args.kwargs == {
        "label": "Rules", "emoji": "📜", "title": "Server rules", "body": "Be nice.",
        "created_by": 555, "system": TICKETS,
    }
    refresh.assert_awaited_once_with("pool", submit.guild, system=TICKETS)
    assert "Added **Rules**" in submit.edit_original_response.await_args.kwargs["content"]
    preview = submit.followup.send.await_args.kwargs
    assert preview["ephemeral"] is True and preview["components"]


@pytest.mark.asyncio
async def test_event_button_add_saves_to_event_tickets() -> None:
    cog, inter = _cog(etc.EventTicketCommands), _interaction()
    a, b = _patch_counts()
    with a, b, patch.object(storage, "get_button_by_label", AsyncMock(return_value=None)):
        await cog.button_add.callback(cog, inter, label="Prizes", emoji=None)
    modal = inter.response.send_modal.await_args.args[0]
    assert modal.custom_id.startswith("eventticket:buttonmodal:")
    submit = _interaction()
    submit.text_values = {"title": "Prizes", "body": ""}
    with patch.object(storage, "create_button", AsyncMock(return_value=_button())) as create, \
            patch.object(service, "refresh_panel", AsyncMock(return_value=None)):
        await modal.callback(submit)
    assert create.await_args.kwargs["system"] is EVENT_TICKETS


@pytest.mark.asyncio
async def test_a_form_with_no_text_is_refused() -> None:
    cog, inter = _cog(), _interaction()
    a, b = _patch_counts()
    with a, b, patch.object(storage, "get_button_by_label", AsyncMock(return_value=None)):
        await cog.button_add.callback(cog, inter, label="Rules", emoji=None)
    modal = inter.response.send_modal.await_args.args[0]
    submit = _interaction()
    submit.text_values = {"title": "", "body": "  "}
    with patch.object(storage, "create_button", AsyncMock()) as create:
        await modal.callback(submit)
    create.assert_not_awaited()
    assert "can't be empty" in submit.edit_original_response.await_args.kwargs["content"]


# --- edit / remove / list -----------------------------------------------------


@pytest.mark.asyncio
async def test_button_edit_keeps_what_was_not_changed() -> None:
    cog, inter = _cog(), _interaction()
    with patch.object(storage, "get_button_by_label", AsyncMock(return_value=_button())):
        await cog.button_edit.callback(
            cog, inter, label="Rules", new_label=None, emoji=None, remove_emoji=False
        )
    modal = inter.response.send_modal.await_args.args[0]

    submit = _interaction()
    submit.text_values = {"title": "Server rules", "body": "Be very nice."}
    with patch.object(storage, "update_button", AsyncMock(return_value=_button())) as update, \
            patch.object(service, "refresh_panel", AsyncMock(return_value=None)):
        await modal.callback(submit)
    assert update.await_args.kwargs == {
        "label": "Rules", "emoji": "📜", "title": "Server rules", "body": "Be very nice.",
        "system": TICKETS,
    }


@pytest.mark.asyncio
async def test_button_edit_can_rename_and_strip_the_emoji() -> None:
    cog, inter = _cog(), _interaction()
    with patch.object(storage, "get_button_by_label", AsyncMock(return_value=_button())):
        await cog.button_edit.callback(
            cog, inter, label="Rules", new_label="FAQ", emoji=None, remove_emoji=True
        )
    modal = inter.response.send_modal.await_args.args[0]
    submit = _interaction()
    submit.text_values = {"title": "FAQ", "body": ""}
    with patch.object(storage, "update_button", AsyncMock(return_value=_button())) as update, \
            patch.object(service, "refresh_panel", AsyncMock(return_value=None)):
        await modal.callback(submit)
    assert update.await_args.kwargs["label"] == "FAQ"
    assert update.await_args.kwargs["emoji"] is None


@pytest.mark.asyncio
async def test_button_edit_of_an_unknown_label() -> None:
    cog, inter = _cog(), _interaction()
    with patch.object(storage, "get_button_by_label", AsyncMock(return_value=None)):
        await cog.button_edit.callback(
            cog, inter, label="Nope", new_label=None, emoji=None, remove_emoji=False
        )
    assert "/ticket button list" in _sent_text(inter)
    inter.response.send_modal.assert_not_awaited()


@pytest.mark.asyncio
async def test_button_remove_takes_it_off_the_panel() -> None:
    cog, inter = _cog(), _interaction()
    with patch.object(storage, "get_button_by_label", AsyncMock(return_value=_button())), \
            patch.object(storage, "remove_button", AsyncMock(return_value=True)) as remove, \
            patch.object(service, "refresh_panel", AsyncMock(return_value=None)) as refresh:
        await cog.button_remove.callback(cog, inter, label="Rules")
    remove.assert_awaited_once_with("pool", GUILD_ID, 5, system=TICKETS)
    refresh.assert_awaited_once()
    assert "Removed **Rules**" in inter.edit_original_response.await_args.kwargs["content"]


@pytest.mark.asyncio
async def test_button_list() -> None:
    cog, inter = _cog(), _interaction()
    with patch.object(storage, "list_buttons", AsyncMock(return_value=[_button()])):
        await cog.button_list.callback(cog, inter)
    assert _sent_text(inter) == "- 📜 **Rules** — Server rules"

    inter = _interaction()
    with patch.object(storage, "list_buttons", AsyncMock(return_value=[])):
        await cog.button_list.callback(cog, inter)
    assert "/ticket button add" in _sent_text(inter)


@pytest.mark.asyncio
async def test_button_autocomplete_offers_this_systems_buttons() -> None:
    cog = _cog(etc.EventTicketCommands)
    autocomplete = cog.button_edit.autocompleters["label"]
    inter = _interaction()
    with patch.object(
        storage, "list_buttons", AsyncMock(return_value=[_button(), _button(id=6, label="Prizes")])
    ) as list_buttons:
        assert await autocomplete(inter, "pri") == ["Prizes"]
    assert list_buttons.await_args.kwargs == {"system": EVENT_TICKETS}


# --- publishing ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_published_panel_includes_the_info_buttons() -> None:
    guild = MagicMock()
    guild.id = GUILD_ID
    channel = MagicMock()
    channel.send = AsyncMock(return_value=MagicMock(id=777))
    guild.get_channel = MagicMock(return_value=channel)
    config = {"panel_channel_id": 10, "panel_title": "Help", "panel_message_id": None}
    with patch.object(storage, "get_config", AsyncMock(return_value=config)), \
            patch.object(storage, "list_types", AsyncMock(return_value=[_type()])), \
            patch.object(storage, "list_buttons", AsyncMock(return_value=[_button()])), \
            patch.object(storage, "set_panel_message", AsyncMock()), \
            patch("modules.tickets.images.load", AsyncMock(return_value=None)):
        await service.publish_panel("pool", guild)
    components = channel.send.await_args.kwargs["components"]
    assert _ids(components) == ["ticket:open:3", "ticket:info:5"]
