"""Explicit local tools that change the asker's AI Calendar (personal_calendar.py); reading it is MCP
account_get_my_schedule with services ["ai"]. Adding, replacing and removing an event require the signed-in site user and
the orchestrator's native approval flow; mutations never use service authentication. The "➕ В мой календарь" answer
buttons remain available on the site.
"""

import logging
from datetime import date, datetime, timedelta
from typing import Literal

from langchain.tools import ToolRuntime
from langchain_core.tools import tool
from psycopg import Error as DatabaseError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from catix import personal_calendar
from catix.innohassle.agenda import calendar_item
from catix.common.dates import ClockTime
from catix.settings import settings

log = logging.getLogger("catix.calendar.tools")


def _unknown_calendar_outcome() -> dict:
    # A lost connection can follow a commit; RuntimeError also covers a missing committed readback.
    # Never log the exception/traceback: database diagnostics may contain credentials or private data.
    log.warning("AI Calendar mutation outcome could not be confirmed")
    return {
        "done": None, "outcome": "unknown",
        "error": "The AI Calendar action could not be confirmed; changes may have been applied. "
                 "Check the calendar (read back its events) before deciding what to do. Do not retry automatically.",
    }


def _mutation_key(runtime: ToolRuntime) -> tuple[str | None, str | None]:
    """Only the site's authenticated user can mutate; never resolve a bot account through service auth."""
    context = getattr(runtime, "context", None)
    account = getattr(context, "innohassle_id", None)
    token = getattr(context, "innohassle_token", None)
    if not isinstance(account, str) or not account.strip() or not token or not token.get_secret_value().strip():
        return None, "AI Calendar actions require signing in on innohassle.ru; nothing was done here."
    return personal_calendar.account_key(account), None



class RemoveFromAiCalendarArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    calendar_event_id: int = Field(gt=0, description="The `calendar_event_id` from account_get_my_schedule.")

    @model_validator(mode="before")
    @classmethod
    def without_injected_runtime(cls, values):
        if isinstance(values, dict) and isinstance(values.get("runtime"), ToolRuntime):
            return {key: value for key, value in values.items() if key != "runtime"}
        return values


def _readable_error(error: ValidationError) -> str:
    """What was wrong with the arguments, for the model: the fields and reasons, not pydantic's dump of the input."""
    problems = []
    for item in error.errors(include_url=False, include_context=False, include_input=False):
        field = ".".join(str(part) for part in item["loc"])
        message = item["msg"].removeprefix("Value error, ").rstrip(".")
        problems.append(f"{field}: {message}" if field else message)
    return "Invalid arguments, nothing was done: " + "; ".join(problems) + ". Fix them, or ask the user for what is missing."


@tool(args_schema=RemoveFromAiCalendarArgs)
def remove_from_ai_calendar(calendar_event_id: int, runtime: ToolRuntime) -> dict:
    """Remove one event from the asker's AI Calendar. The asker approves or declines it before it is done: call it as soon as
    they asked; never ask them yourself."""
    try:
        calendar_event_id = RemoveFromAiCalendarArgs(calendar_event_id=calendar_event_id).calendar_event_id
    except ValidationError as e:
        return {"done": False, "error": _readable_error(e)}
    key, why = _mutation_key(runtime)
    if key is None:
        return {"done": False, "error": why}
    try:
        removed = personal_calendar.delete_event(key, calendar_event_id)
    except (DatabaseError, RuntimeError):
        return _unknown_calendar_outcome()
    if not removed:
        return {"done": False, "error": "No such event in the asker's AI Calendar: take its `calendar_event_id` from account_get_my_schedule."}
    return {"done": True, "removed": calendar_event_id, "note": "Removed: tell the asker."}


class AddToAiCalendarArgs(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    title: str = Field(min_length=1, max_length=personal_calendar.MAX_TITLE_LENGTH)
    day: date = Field(description="YYYY-MM-DD in the local timezone.")
    all_day: bool = Field(False, description="True for an all-day event; also implied when no start_time is given.")
    start_time: ClockTime | None = Field(None, description="Local HH:MM. Omit when no time is known: the event is then all-day.")
    end_time: ClockTime | None = Field(None, description="Known local HH:MM on end_day (default day), after the start. Never invent it. Use proposed_duration_minutes=90 to offer a duration when the end is unknown.")
    end_day: date | None = Field(None, description="Optional explicit end date for an overnight timed event, YYYY-MM-DD; requires end_time. Omit for same-day events.")
    proposed_duration_minutes: Literal[90] | None = Field(None, description="Explicit proposal, not a source fact: use 90 for a new timed event whose end is unknown, unless the user wants to leave it unknown. Approval shows the proposed interval; rejection saves nothing. Cannot combine with end_time/end_day/all_day.")
    room: str | None = Field(None, description="Optional place; not a room booking.")

    @model_validator(mode="before")
    @classmethod
    def without_injected_runtime(cls, values):
        # LangChain validates its injected ToolRuntime before restoring it from the original input.
        # Exclude that trusted object, not arbitrary extra model arguments or a model-supplied runtime dict.
        if isinstance(values, dict) and isinstance(values.get("runtime"), ToolRuntime):
            return {key: value for key, value in values.items() if key != "runtime"}
        return values

    @model_validator(mode="after")
    def valid_time_span(self):
        if self.proposed_duration_minutes is not None and (self.all_day or self.end_time is not None or self.end_day is not None):
            raise ValueError("A duration proposal requires a timed event without an explicit end.")
        for clock in (self.start_time, self.end_time):
            if clock is not None and clock.tzinfo is not None:
                raise ValueError("Use local clock times without a timezone offset.")
        if self.all_day:
            if self.start_time is not None or self.end_time is not None or self.end_day is not None:
                raise ValueError("An all-day event must not specify start_time, end_time or end_day.")
        elif self.start_time is None and self.end_time is None and self.end_day is None and self.proposed_duration_minutes is None:
            self.all_day = True  # no time given: an all-day event
        elif self.start_time is None:
            raise ValueError("end_time or end_day needs a start_time.")
        elif self.end_day is not None and self.end_time is None:
            raise ValueError("end_day requires an explicit end_time.")
        elif self.end_time is not None and datetime.combine(self.end_day or self.day, self.end_time) <= datetime.combine(self.day, self.start_time):
            raise ValueError("The end date and time must be after the start.")
        return self

    @property
    def end_suggested(self) -> bool:
        return self.proposed_duration_minutes is not None

    def event_values(self) -> dict:
        start = self.start_time or settings.changes_default_time
        starts_at = datetime.combine(self.day, start, settings.tz)
        ends_at = datetime.combine(self.end_day or self.day, self.end_time, settings.tz) if self.end_time else None
        if self.proposed_duration_minutes is not None:
            ends_at = starts_at + timedelta(minutes=self.proposed_duration_minutes)
        return {
            "title": self.title, "starts_at": starts_at, "all_day": self.all_day,
            "ends_at": ends_at, "room": self.room,
        }


@tool(args_schema=AddToAiCalendarArgs)
def add_to_ai_calendar(
    title: str, day: date, runtime: ToolRuntime, all_day: bool = False,
    start_time: ClockTime | None = None, end_time: ClockTime | None = None, room: str | None = None,
    end_day: date | None = None,
    proposed_duration_minutes: Literal[90] | None = None,
) -> dict:
    """Add one personal event to the asker's AI Calendar, not a booking or enrollment. The asker approves it before it runs.
    If no end is known, leave end_time unset and use proposed_duration_minutes=90 to offer a duration explicitly.
    Only approval saves that end; omitting the proposal leaves it unknown, including for old pending actions.
    Never invent end_time yourself. If the asker gave no time, omit start_time: the event is then all-day. No recurrence or notifications.
    A repeated title and start keeps the existing details."""
    try:
        args = AddToAiCalendarArgs(title=title, day=day, all_day=all_day, start_time=start_time, end_time=end_time, room=room,
                                   end_day=end_day, proposed_duration_minutes=proposed_duration_minutes)
    except ValidationError as e:
        return {"done": False, "error": _readable_error(e)}
    key, why = _mutation_key(runtime)
    if key is None:
        return {"done": False, "error": why}
    try:
        event = personal_calendar.add_event(key, **args.event_values())
    except (DatabaseError, RuntimeError):
        return _unknown_calendar_outcome()
    except ValueError as e:
        return {"done": False, "error": str(e)}
    return {"done": True, "event": calendar_item(event), "note": "Saved in AI Calendar; if already present, its existing details were kept."}


class UpdateAiCalendarArgs(AddToAiCalendarArgs):
    calendar_event_id: int = Field(gt=0, description="The owned event id from account_get_my_schedule.")
    end_time: ClockTime | None = Field(None, description="Known local HH:MM on end_day (default day), after the start. Omitted/null clears the end; updating never silently proposes a default duration.")


@tool(args_schema=UpdateAiCalendarArgs)
def update_ai_calendar(
    calendar_event_id: int, title: str, day: date, runtime: ToolRuntime, all_day: bool = False,
    start_time: ClockTime | None = None, end_time: ClockTime | None = None, room: str | None = None,
    end_day: date | None = None,
    proposed_duration_minutes: Literal[90] | None = None,
) -> dict:
    """Replace one owned AI Calendar event after approval. Read it first and pass every unchanged field too: omitted room
    and end_time are cleared. Without start_time the event is all-day. A material edit clears its old source
    attribution. No booking, recurrence or notifications."""
    try:
        args = UpdateAiCalendarArgs(calendar_event_id=calendar_event_id, title=title, day=day, all_day=all_day,
                                    start_time=start_time, end_time=end_time, room=room, end_day=end_day,
                                    proposed_duration_minutes=proposed_duration_minutes)
    except ValidationError as e:
        return {"done": False, "error": _readable_error(e)}
    key, why = _mutation_key(runtime)
    if key is None:
        return {"done": False, "error": why}
    try:
        event = personal_calendar.update_event(key, args.calendar_event_id, **args.event_values())
    except (DatabaseError, RuntimeError):
        return _unknown_calendar_outcome()
    except ValueError as e:
        return {"done": False, "error": str(e)}
    if event is None:
        return {"done": False, "error": "No such event in the asker's AI Calendar: read it with account_get_my_schedule (services [\"ai\"]) first."}
    return {"done": True, "event": calendar_item(event), "note": "Saved the event's requested details in AI Calendar."}


CALENDAR_TOOLS = [remove_from_ai_calendar, add_to_ai_calendar, update_ai_calendar]
for _tool in CALENDAR_TOOLS:
    _tool.handle_validation_error = _readable_error

