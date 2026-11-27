"""Event tickets (/eventticket): a second ticket system that works exactly like
/ticket but keeps everything separate — tables, setup, numbers, images, button ids.

The shared behaviour is covered by test_tickets.py / test_ticket_commands.py;
these tests pin the separation.
"""
from __future__ import annotations

import inspect
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from database import models
from discord_bot.commands import event_ticket_commands as etc
from discord_bot.commands import help_commands, setup_commands
from discord_bot.commands import ticket_commands as tc
from modules.tickets import images, render, service, storage
from modules.tickets.render import TicketError
from modules.tickets.systems import ALL_SYSTEMS, EVENT_TICKETS, TICKETS

GUILD_ID = 7
REGULAR_TABLES = (
    "ticket_config", "ticket_types", "ticket_staff_roles", "tickets", "ticket_panel_buttons"
)
# A regular ticket table name not preceded by "event_".
_REGULAR_TABLE_RE = re.compile(r"(?<!event_)\b(?:%s)\b" % "|".join(REGULAR_TABLES))


# --- the systems themselves ---------------------------------------------------


@pytest.mark.parametrize(
    "field",
    ["command", "custom_id_prefix", "channel_prefix", "image_subdir", "cog_name",
     "config_table", "types_table", "staff_table", "tickets_table", "buttons_table"],
)
def test_every_system_has_its_own(field) -> None:
    values = [getattr(s, field) for s in ALL_SYSTEMS]
    assert len(set(values)) == len(values)


def test_command_references_name_the_right_command() -> None:
    assert TICKETS.cmd("setup") == "`/ticket setup`"
    assert EVENT_TICKETS.cmd("type add") == "`/eventticket type add`"
    assert EVENT_TICKETS.title_plural == "Event tickets"


# --- button ids and channel names --------------------------------------------


def test_event_button_ids_never_reach_the_other_system() -> None:
    event_id = render.custom_id(render.ACTION_OPEN, 3, system=EVENT_TICKETS)
    ticket_id = render.custom_id(render.ACTION_OPEN, 3, system=TICKETS)
    assert event_id == "eventticket:open:3"
    assert render.parse_custom_id(event_id, system=EVENT_TICKETS) == ("open", 3)
    assert render.parse_custom_id(event_id, system=TICKETS) is None
    assert render.parse_custom_id(ticket_id, system=EVENT_TICKETS) is None


def test_event_components_carry_event_ids() -> None:
    panel = render.build_panel_components(
        {"panel_title": "Events"}, [{"id": 3, "name": "Signup"}],
        image_filename=None, system=EVENT_TICKETS,
    )
    top = render.build_ticket_components(
        {"title": "Hi"}, ticket_id=11, opener_id=1, staff_role_ids=[],
        image_filename=None, system=EVENT_TICKETS,
    )
    ids = [c.custom_id for c in panel[0].children[-1].children]
    ids += [c.custom_id for c in top[0].children[-1].children]
    ids.append(render.confirm_close_row(11, system=EVENT_TICKETS).children[0].custom_id)
    assert ids == ["eventticket:open:3", "eventticket:close:11", "eventticket:confirm:11"]


def test_event_channels_are_named_event() -> None:
    assert render.channel_name("Signup", 1000, system=EVENT_TICKETS) == "event-sig-1000"
    assert render.channel_name("Signup", 1000) == "ticket-sig-1000"


def test_event_transcripts_and_logs_say_event_ticket() -> None:
    ticket = {"id": 4, "number": 1000, "type_name": "Signup", "opener_id": 1, "opened_at": None}
    text = render.format_transcript(ticket, [], closed_by="x", system=EVENT_TICKETS)
    assert text.startswith("Event ticket #1000 — Signup")
    embed = render.log_embed(ticket, closed_by_id=2, message_count=0, system=EVENT_TICKETS)
    assert embed.title == "Event ticket closed — Signup"
    assert embed.footer.text == "Event ticket #1000"


# --- storage only touches the event tables ------------------------------------


class _Conn:
    def __init__(self) -> None:
        self.sql: list[str] = []

    async def fetchrow(self, sql, *args):
        self.sql.append(sql)
        return {"id": 1}

    async def fetch(self, sql, *args):
        self.sql.append(sql)
        return []

    async def fetchval(self, sql, *args):
        self.sql.append(sql)
        return 0

    async def execute(self, sql, *args):
        self.sql.append(sql)
        return "UPDATE 0"

    def transaction(self):
        conn = self

        class _Tx:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *exc):
                return False

        return _Tx()


class _Pool:
    def __init__(self) -> None:
        self.conn = _Conn()

    def acquire(self):
        conn = self.conn

        class _Ctx:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *exc):
                return False

        return _Ctx()


_STORAGE_CALLS = {
    "get_config": lambda: (GUILD_ID,),
    "set_locations": lambda: (GUILD_ID,),
    "set_panel_content": lambda: (GUILD_ID,),
    "set_panel_message": lambda: (GUILD_ID, 1),
    "list_types": lambda: (GUILD_ID,),
    "get_type": lambda: (3,),
    "get_type_by_name": lambda: (GUILD_ID, "x"),
    "create_type": lambda: (GUILD_ID,),
    "update_type": lambda: (3,),
    "remove_type": lambda: (GUILD_ID, 3),
    "add_staff_role": lambda: (GUILD_ID, 9, 1),
    "remove_staff_role": lambda: (GUILD_ID, 9),
    "list_staff_roles": lambda: (GUILD_ID,),
    "create_ticket": lambda: (GUILD_ID,),
    "get_open_ticket": lambda: (GUILD_ID, 1, 3),
    "get_ticket": lambda: (11,),
    "attach_channel": lambda: (11, 5000),
    "delete_ticket": lambda: (11,),
    "claim_close": lambda: (11, None),
    "reopen": lambda: (11,),
    "close_by_channel": lambda: (5000,),
    "count_open": lambda: (GUILD_ID,),
    "list_buttons": lambda: (GUILD_ID,),
    "get_button": lambda: (5,),
    "get_button_by_label": lambda: (GUILD_ID, "x"),
    "create_button": lambda: (GUILD_ID,),
    "update_button": lambda: (5,),
    "remove_button": lambda: (GUILD_ID, 5),
}
_KWARGS = {
    "set_locations": dict(panel_channel_id=1, category_id=2, log_channel_id=3),
    "set_panel_content": dict(title="t", body=None, image=None, thumbnail=None),
    "create_type": dict(name="x", emoji=None, title="t", body=None, created_by=1),
    "update_type": dict(name="x", emoji=None, title="t", body=None, image=None, thumbnail=None),
    "create_ticket": dict(type_id=3, type_name="x", opener_id=1),
    "create_button": dict(label="x", emoji=None, title="t", body=None, created_by=1),
    "update_button": dict(label="x", emoji=None, title="t", body=None),
}


def test_the_sweep_covers_every_storage_function() -> None:
    public = {
        name for name, fn in inspect.getmembers(storage, inspect.iscoroutinefunction)
        if fn.__module__ == storage.__name__
    }
    assert public == set(_STORAGE_CALLS)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(_STORAGE_CALLS))
async def test_event_storage_never_touches_the_regular_ticket_tables(name) -> None:
    pool = _Pool()
    fn = getattr(storage, name)
    await fn(pool, *_STORAGE_CALLS[name](), system=EVENT_TICKETS, **_KWARGS.get(name, {}))
    assert pool.conn.sql
    for sql in pool.conn.sql:
        assert "event_ticket" in sql
        assert not _REGULAR_TABLE_RE.search(sql), sql


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(_STORAGE_CALLS))
async def test_regular_storage_still_uses_the_regular_tables(name) -> None:
    pool = _Pool()
    await getattr(storage, name)(pool, *_STORAGE_CALLS[name](), **_KWARGS.get(name, {}))
    for sql in pool.conn.sql:
        assert "event_" not in sql
        assert _REGULAR_TABLE_RE.search(sql), sql


# --- schema -------------------------------------------------------------------


def _columns(ddl: str, table: str) -> set[str]:
    body = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \((.*?)\n\);", ddl, re.S).group(1)
    cols = set()
    for line in body.split("\n"):
        word = line.strip().split(" ", 1)[0]
        if word and word.upper() != "PRIMARY":
            cols.add(word)
    return cols


@pytest.mark.parametrize(
    "regular_ddl, regular, event_ddl, event",
    [
        (models.CREATE_TICKET_CONFIG, "ticket_config", models.CREATE_EVENT_TICKET_CONFIG,
         "event_ticket_config"),
        (models.CREATE_TICKET_TYPES, "ticket_types", models.CREATE_EVENT_TICKET_TYPES,
         "event_ticket_types"),
        (models.CREATE_TICKET_STAFF_ROLES, "ticket_staff_roles",
         models.CREATE_EVENT_TICKET_STAFF_ROLES, "event_ticket_staff_roles"),
        (models.CREATE_TICKETS, "tickets", models.CREATE_EVENT_TICKETS, "event_tickets"),
        (models.CREATE_TICKET_PANEL_BUTTONS, "ticket_panel_buttons",
         models.CREATE_EVENT_TICKET_PANEL_BUTTONS, "event_ticket_panel_buttons"),
    ],
)
def test_event_tables_have_the_same_columns_as_ticket_tables(
    regular_ddl, regular, event_ddl, event
) -> None:
    # The shared storage code reads and writes the same columns on both. If this
    # fails, a column was added to one ticket table and not its event twin.
    assert _columns(event_ddl, event) == _columns(regular_ddl, regular)


def test_event_tables_have_their_own_indexes_and_references() -> None:
    ddl = models.CREATE_EVENT_TICKET_TYPES + models.CREATE_EVENT_TICKETS
    assert "REFERENCES event_ticket_types(id)" in ddl
    assert "idx_event_ticket_types_guild_name" in ddl
    assert "idx_event_tickets_one_open" in ddl
    assert "idx_event_tickets_guild_number" in ddl
    assert not _REGULAR_TABLE_RE.search(ddl)


def test_event_tables_are_dropped_before_their_parents() -> None:
    order = list(models.ALL_TABLES)
    assert order.index("event_tickets") < order.index("event_ticket_types")
    for table in ("event_tickets", "event_ticket_staff_roles", "event_ticket_types", "event_ticket_config"):
        assert table in order


# --- images -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_same_image_name_in_both_systems_never_collides(tmp_path) -> None:
    with patch.object(images, "settings", SimpleNamespace(TICKET_IMAGE_DIR=str(tmp_path))):
        await images.save(GUILD_ID, images.type_stem(3), ".png", b"regular")
        await images.save(GUILD_ID, images.type_stem(3), ".png", b"event", system=EVENT_TICKETS)
        assert await images.load(GUILD_ID, "type-3.png") == b"regular"
        assert await images.load(GUILD_ID, "type-3.png", system=EVENT_TICKETS) == b"event"
        await images.delete(GUILD_ID, "type-3.png", system=EVENT_TICKETS)
        assert await images.load(GUILD_ID, "type-3.png") == b"regular"
    # Regular tickets keep their old folder, so existing banners are still found.
    assert (tmp_path / str(GUILD_ID) / "type-3.png").exists()


# --- service ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_event_setup_errors_point_at_eventticket() -> None:
    guild = MagicMock()
    guild.id = GUILD_ID
    with patch.object(storage, "get_config", AsyncMock(return_value=None)) as get_config:
        with pytest.raises(TicketError, match="/eventticket setup"):
            await service.publish_panel("pool", guild, system=EVENT_TICKETS)
    assert get_config.await_args.kwargs == {"system": EVENT_TICKETS}


@pytest.mark.asyncio
async def test_event_close_permission_reads_event_staff_roles() -> None:
    member = MagicMock()
    member.guild.id = GUILD_ID
    member.guild_permissions.administrator = False
    member.roles = [SimpleNamespace(id=9)]
    with patch.object(storage, "list_staff_roles", AsyncMock(return_value=[9])) as roles:
        assert await service.can_close("pool", member, system=EVENT_TICKETS) is True
    assert roles.await_args.kwargs == {"system": EVENT_TICKETS}


# --- the Cog ------------------------------------------------------------------


def _interaction(custom_id: str | None = None) -> MagicMock:
    inter = MagicMock()
    inter.id = 1
    inter.guild.id = GUILD_ID
    inter.author.id = 555
    inter.data.custom_id = custom_id
    inter.response.send_message = AsyncMock()
    inter.response.is_done = MagicMock(return_value=False)
    return inter


def _cog(cls):
    cog = cls(MagicMock())
    cog.bot.pool = "pool"
    return cog


def _tree(cog) -> dict:
    (cmd,) = cog.get_slash_commands()

    def walk(options) -> dict:
        return {o["name"]: walk(o.get("options") or []) for o in options if o["type"] in (1, 2)}

    return {cmd.name: walk(cmd.body.to_dict().get("options") or [])}


def test_eventticket_has_exactly_the_same_commands_as_ticket() -> None:
    ticket = _tree(_cog(tc.TicketCommands))
    event = _tree(_cog(etc.EventTicketCommands))
    assert list(ticket) == ["ticket"] and list(event) == ["eventticket"]
    assert event["eventticket"] == ticket["ticket"]
    assert set(event["eventticket"]) == {"setup", "panel", "type", "role", "button"}


def test_every_eventticket_description_fits_discords_limit() -> None:
    (cmd,) = _cog(etc.EventTicketCommands).get_slash_commands()

    def descriptions(node):
        yield node["description"]
        for option in node.get("options") or []:
            yield from descriptions(option)

    for text in descriptions(cmd.body.to_dict()):
        assert 1 <= len(text) <= 100, text
        assert "a event" not in text


def test_the_two_cogs_are_separate_classes_with_their_own_names() -> None:
    assert tc.TicketCommands is not etc.EventTicketCommands
    assert tc.TicketCommands.__name__ == "TicketCommands"
    assert etc.EventTicketCommands.__name__ == "EventTicketCommands"
    assert etc.EventTicketCommands.system is EVENT_TICKETS
    assert help_commands.CATEGORIES["EventTicketCommands"] == "Event tickets"


@pytest.mark.asyncio
async def test_each_cog_only_answers_its_own_buttons() -> None:
    handler = AsyncMock()
    with patch.dict(tc.BUTTON_HANDLERS, {"open": handler}):
        await _cog(etc.EventTicketCommands).on_button_click(_interaction("ticket:open:3"))
        await _cog(tc.TicketCommands).on_button_click(_interaction("eventticket:open:3"))
        handler.assert_not_awaited()

        inter = _interaction("eventticket:open:3")
        await _cog(etc.EventTicketCommands).on_button_click(inter)
    handler.assert_awaited_once_with(inter, 3, system=EVENT_TICKETS)


@pytest.mark.asyncio
async def test_a_deleted_channel_is_closed_in_each_systems_own_table() -> None:
    with patch.object(storage, "close_by_channel", AsyncMock(return_value=None)) as close:
        await _cog(etc.EventTicketCommands).on_guild_channel_delete(SimpleNamespace(id=5000))
    close.assert_awaited_once_with("pool", 5000, system=EVENT_TICKETS)


@pytest.mark.asyncio
async def test_event_setup_saves_to_the_event_system() -> None:
    cog = _cog(etc.EventTicketCommands)
    inter = _interaction()
    places = [MagicMock(id=i, mention=f"<#{i}>") for i in (10, 20, 30)]
    places[1].name = "Events"
    with patch.object(service, "setup_problems", MagicMock(return_value=[])), patch.object(
        storage, "get_config", AsyncMock(return_value=None)
    ), patch.object(storage, "set_locations", AsyncMock()) as save:
        await cog.setup_cmd.callback(cog, inter, *places)
    assert save.await_args.kwargs["system"] is EVENT_TICKETS
    text = inter.response.send_message.await_args.args[0]
    assert text.startswith("Event tickets are set up")
    assert "/eventticket role add" in text and "/ticket " not in text


@pytest.mark.asyncio
async def test_event_role_add_is_event_ticket_staff() -> None:
    cog = _cog(etc.EventTicketCommands)
    inter = _interaction()
    role = MagicMock(id=900, mention="<@&900>", mentionable=True)
    role.is_default = MagicMock(return_value=False)
    with patch.object(storage, "list_staff_roles", AsyncMock(return_value=[])), patch.object(
        storage, "add_staff_role", AsyncMock(return_value=True)
    ) as add:
        await cog.role_add.callback(cog, inter, role=role)
    add.assert_awaited_once_with("pool", GUILD_ID, 900, 555, system=EVENT_TICKETS)
    assert "event ticket staff" in inter.response.send_message.await_args.args[0]


@pytest.mark.asyncio
async def test_event_type_autocomplete_lists_event_types() -> None:
    cog = _cog(etc.EventTicketCommands)
    autocomplete = cog.type_edit.autocompleters["name"]
    inter = _interaction()
    inter.bot.pool = "pool"
    with patch.object(
        storage, "list_types", AsyncMock(return_value=[{"name": "Signup"}, {"name": "Prize"}])
    ) as list_types:
        assert await autocomplete(inter, "sig") == ["Signup"]
    assert list_types.await_args.kwargs == {"system": EVENT_TICKETS}


# --- /setup status ------------------------------------------------------------


def test_status_has_a_separate_event_tickets_field() -> None:
    guild = MagicMock()
    guild.name = "Server"
    guild.get_channel = MagicMock(return_value=None)
    guild.get_role = MagicMock(return_value=None)
    line = setup_commands.tickets_line(guild, None, EVENT_TICKETS)
    assert line == "Not set up — `/eventticket setup`"
    with patch.object(setup_commands, "_channel_line", MagicMock(return_value="x")), patch.object(
        setup_commands, "_mode_line", MagicMock(return_value="x")
    ), patch.object(setup_commands, "_role_line", MagicMock(return_value="x")):
        embed = setup_commands.build_status_embed(guild, {}, [], 0, None, None)
    names = [f.name for f in embed.fields]
    assert "Tickets" in names and "Event tickets" in names
    event_field = embed.fields[names.index("Event tickets")]
    assert "/eventticket setup" in event_field.value


@pytest.mark.asyncio
async def test_status_reads_each_system_separately() -> None:
    calls = []

    def fake(name, value):
        async def fn(pool, guild_id, *, system):
            calls.append((name, system))
            return value
        return fn

    with patch.object(storage, "get_config", fake("config", None)), patch.object(
        storage, "list_staff_roles", fake("roles", [])
    ), patch.object(storage, "list_types", fake("types", [])), patch.object(
        storage, "count_open", fake("open", 0)
    ):
        await setup_commands.ticket_status("pool", GUILD_ID, EVENT_TICKETS)
    assert calls and all(system is EVENT_TICKETS for _, system in calls)
