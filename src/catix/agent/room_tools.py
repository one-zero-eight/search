"""book_room: one native tool for booking a room on the site. The model calls it with what it knows; the tool asks the user
for the missing details (a form card), checks the free rooms of the interval itself, shows the booking for approval with a
list of the free rooms, and books. The model never handles room ids or MCP argument names."""

from datetime import date, datetime, time
from typing import Any
from uuid import uuid4

from langchain.tools import ToolRuntime
from langchain_core.tools import StructuredTool
from langgraph.errors import GraphInterrupt
from langgraph.types import interrupt
from pydantic import BaseModel, ConfigDict, Field

from catix.agent import api_tools
from catix.agent.approval import DECLINED, WAITING_FOR_USER
from catix.agent.form_tools import FORM_TOOL, _site_user
from catix.common.dates import ClockTime, next_start
from catix.innohassle import mcp_client
from catix.settings import settings

ROOM_TOOL = "book_room"
BOOK = "rooms_book_room"
FREE = "rooms_get_free_rooms"
TIME_PATTERN = "^([01][0-9]|2[0-3]):[0-5][0-9]$"
NOT_SIGNED_IN = {"done": False, "error": "Rooms are booked here only by a user signed in on the site; nothing was booked."}
DECLINE = {"done": False, "declined": True, "note": DECLINED}
ROOM_APPROVAL = "approve_room_booking"
EXPIRED = {"done": False, "error": "This booking approval is no longer valid. Ask to book again; nothing was booked."}


class _Stop(Exception):
    """The tool ends with this result: a declined card, a refused request, a room that is not free."""

    def __init__(self, result: dict):
        self.result = result


class BookRoomArgs(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)  # no extra="forbid": the injected runtime is validated with it
    day: date | None = Field(None, description="Only a day the user named; omit otherwise (the next such interval).")
    time_from: ClockTime | None = Field(None, description="Local HH:MM the user gave.")
    time_to: ClockTime | None = Field(None, description="Local HH:MM the user gave; before time_from = the next day (19:00-01:00).")
    title: str | None = Field(None, max_length=100, description="What the booking is for, as the user said it.")
    room: str | None = Field(None, max_length=80, description="Only the room the user named: its number (3.1, 301) or title.")


def _clock(value: time | None) -> str:
    return "" if value is None else f"{value:%H:%M}"


def _details(day: date | None, time_from: time | None, time_to: time | None, title: str | None) -> dict:
    """The day, times and title of the booking; _Stop when the user declines the form."""
    values = {"day": day.isoformat() if day else "", "time_from": _clock(time_from), "time_to": _clock(time_to), "title": title or ""}
    if time_from and time_to and title:
        return values
    if not day:
        now = datetime.now(settings.tz)
        values["day"] = (next_start(time_from, now) if time_from else now.date()).isoformat()
    form = {"title": "", "fields": [
        {"name": "day", "kind": "date", "value": values["day"], "required": True},
        {"name": "time_from", "kind": "time", "value": values["time_from"], "required": True},
        {"name": "time_to", "kind": "time", "value": values["time_to"], "required": True},
        {"name": "title", "kind": "text", "value": values["title"], "required": True},
    ]}
    resume = interrupt({"action_requests": [{"name": FORM_TOOL, "args": form, "description": WAITING_FOR_USER}],
                        "review_configs": [{"action_name": FORM_TOOL, "allowed_decisions": ["approve", "edit", "reject"]}]})
    decision = resume["decisions"][0]
    if decision["type"] == "reject":
        raise _Stop(DECLINE)
    if decision["type"] == "edit":
        values = {f["name"]: f.get("value") or "" for f in decision["edited_action"]["args"]["fields"]}
    return values


def _set_day(values: dict) -> None:
    if not values["day"]:
        values["day"] = next_start(time.fromisoformat(values["time_from"]), datetime.now(settings.tz)).isoformat()


def _free_arguments(values: dict) -> dict:
    return {"name": FREE, "arguments": {key: values[key] for key in ("day", "time_from", "time_to")}}


def _choose(found: Any, values: dict, room: str | None) -> tuple[dict, dict]:
    """The booking and what its approval card needs; _Stop with the result when no room can be booked."""
    if not isinstance(found, dict) or "error" in found or not isinstance(found.get("free"), list):
        error = found.get("error") if isinstance(found, dict) else None
        raise _Stop({"done": False, "error": error or "Free rooms could not be checked; nothing was booked."})
    asked = f"{values['time_from']}-{values['time_to']}"
    if found.get("range") != asked:
        raise _Stop({"done": False, "error": f"Free rooms were checked for {found.get('range')}, not {asked}: its start has passed; nothing was booked."})
    free = [r for r in found["free"] if isinstance(r, dict) and isinstance(r.get("room_id"), str)
            and r.get("whole_range") is True]
    ids = [r["room_id"] for r in free]
    if room:
        wanted = room.casefold()
        named = next((r["room_id"] for r in free
                       if r["room_id"].casefold() == wanted
                       or (isinstance(r.get("title"), str) and r["title"].casefold() == wanted)), None)
        if named is None:
            result: dict = {"done": False, "error": f"Room {room} is not free for the whole interval; nothing was booked.", "free": ids}
            for reason, listed in (found.get("not_bookable") or {}).items():
                if isinstance(listed, list) and any(isinstance(i, str) and i.casefold() == wanted for i in listed):
                    result["reason"] = reason
            partial = next((r for r in found["free"] if isinstance(r, dict) and isinstance(r.get("room_id"), str)
                            and r["room_id"].casefold() == wanted), None)
            if partial:
                result["windows"] = partial.get("windows")
            raise _Stop(result)
        chosen = named
    elif ids:
        chosen = ids[0]
    else:
        raise _Stop({"done": False, "error": "No room is free for this interval; nothing was booked."})
    booking = {"room_id": chosen, **values}
    schema = {
        "type": "object", "additionalProperties": False,
        "required": ["room_id", "day", "time_from", "time_to", "title"],
        "properties": {
            "room_id": {"type": "string", "enum": ids},
            "day": {"type": "string", "format": "date"},
            "time_from": {"type": "string", "pattern": TIME_PATTERN},
            "time_to": {"type": "string", "pattern": TIME_PATTERN},
            "title": {"type": "string", "minLength": 1, "maxLength": 100},
        },
    }
    labels = {"room_id": {r["room_id"]: r["title"] for r in free if isinstance(r.get("title"), str)}}
    return booking, {"schema": schema, "labels": labels, "editable": ["room_id"], "room_approval_id": uuid4().hex}


def _approved_booking() -> dict:
    """Only the host can supply a booking bound to the displayed card; plain legacy decisions cannot book."""
    # Prepare the card only if this is a new interrupt. On resume interrupt() ignores its value, so do not read the
    # room list or resolve an implicit date again. _show_card fills the new interrupt before it leaves the tool.
    decision = interrupt(None)["decisions"][0]
    if decision["type"] == "reject":
        raise _Stop(DECLINE)
    if decision["type"] != ROOM_APPROVAL:
        raise _Stop(EXPIRED)
    return decision["arguments"]


def _show_card(pause: GraphInterrupt, found: Any, values: dict, room: str | None) -> None:
    booking, prepared = _choose(found, values, room)
    pause.args[0][0].value = {
        "action_requests": [{"name": "call_api_tool", "args": {"name": BOOK, "arguments": booking},
                             "description": WAITING_FOR_USER, "prepared": prepared}],
        "review_configs": [{"action_name": "call_api_tool", "allowed_decisions": ["approve", "edit", "reject"]}]}


def _book_room(day=None, time_from=None, time_to=None, title=None, room=None, *, runtime: ToolRuntime) -> dict:
    if not _site_user(runtime):
        return NOT_SIGNED_IN
    token = api_tools._token(runtime)
    try:
        values = _details(day, time_from, time_to, title)
        try:
            booking = _approved_booking()
        except GraphInterrupt as pause:
            _set_day(values)
            _show_card(pause, mcp_client.request_sync("call_tool", _free_arguments(values), token), values, room)
            raise
    except _Stop as stop:
        return stop.result
    # The write endpoint rechecks permissions, exact room/interval availability, and start time.
    return mcp_client.request_sync("call_tool", {"name": BOOK, "arguments": booking}, token)


async def _abook_room(day=None, time_from=None, time_to=None, title=None, room=None, *, runtime: ToolRuntime) -> dict:
    if not _site_user(runtime):
        return NOT_SIGNED_IN
    token = api_tools._token(runtime)
    try:
        values = _details(day, time_from, time_to, title)
        try:
            booking = _approved_booking()
        except GraphInterrupt as pause:
            _set_day(values)
            _show_card(pause, await mcp_client.request("call_tool", _free_arguments(values), token), values, room)
            raise
    except _Stop as stop:
        return stop.result
    return await mcp_client.request("call_tool", {"name": BOOK, "arguments": booking}, token)


book_room = StructuredTool.from_function(
    func=_book_room, coroutine=_abook_room, name=ROOM_TOOL, args_schema=BookRoomArgs,
    description="Book a classroom or meeting room for the signed-in asker. Call it at once for every booking request with only "
                "what the user gave, even nothing: the site asks them for the missing times and title, checks which rooms are "
                "free and shows them to confirm. Never ask in text, never use request_details or call_api_tool for a booking. "
                "The result says what was booked; never call it again for the same request.",
)

ROOM_TOOLS = [book_room]
