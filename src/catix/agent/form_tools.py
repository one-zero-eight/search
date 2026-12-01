"""request_details: a form for the details a request lacks (a day, times, a title, a choice). The site shows it as a card
(native HumanInTheLoop interrupt, FORM_APPROVAL); the user fills it in, and the tool's result gives the agent their values.
Only for the site's signed-in user: elsewhere there is no card to show."""

import re
from datetime import date
from typing import Literal

from langchain.tools import ToolRuntime
from langchain_core.tools import tool
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from catix.agent.approval import WAITING_FOR_USER
from catix.agent.calendar_approval import _calendar_business_args
from catix.agent.calendar_tools import _mutation_key

FORM_TOOL = "request_details"
TIME = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")


class FormOption(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    value: str = Field(min_length=1, max_length=100)
    label: str | None = Field(None, max_length=100)


class FormField(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,39}$", description="A key for the value: day, time_from, title, ...")
    label: str = Field(min_length=1, max_length=80, description="What the user sees, in their language: 'Дата', 'С', 'Название'.")
    kind: Literal["text", "textarea", "date", "time", "number", "select"] = "text"
    value: str = Field("", max_length=4000, description="What is already known; empty when not.")
    required: bool = True
    options: list[FormOption] | None = Field(None, max_length=50, description="Only for select: its choices.")

    @model_validator(mode="after")
    def _options(self):
        if self.kind == "select" and not self.options:
            raise ValueError("A select field needs options.")
        if self.kind != "select" and self.options:
            raise ValueError("Only a select field has options.")
        return self


class RequestDetailsArgs(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)  # no extra="forbid": the injected `runtime` is validated with it
    title: str = Field(min_length=1, max_length=120,
                       description="What the details are for, in the user's language: 'Бронирование переговорки'.")
    fields: list[FormField] = Field(min_length=1, max_length=12)

    @model_validator(mode="after")
    def _unique(self):
        names = [f.name for f in self.fields]
        if len(set(names)) != len(names):
            raise ValueError("Field names must be unique.")
        return self


def _site_user(runtime) -> bool:
    return _mutation_key(runtime)[0] is not None


def _problem(field: dict, text: str) -> str | None:
    """Why one filled value does not fit its field; an empty value is fine here (required is checked apart)."""
    if text == "":
        return None
    kind = field.get("kind") or "text"
    ok = True
    if kind == "date":
        try:
            date.fromisoformat(text)
        except ValueError:
            ok = False
    elif kind == "time":
        ok = TIME.fullmatch(text) is not None
    elif kind == "number":
        try:
            float(text)
        except ValueError:
            ok = False
    elif kind == "select":
        ok = text in {o["value"] for o in field.get("options") or []}
    elif kind == "text":
        ok = len(text) <= 200
    elif kind == "textarea":
        ok = len(text) <= 4000
    return None if ok else f"{field['label']}: the value does not fit."


def fill(args: dict, values: dict[str, str]) -> dict:
    """The form's arguments with the user's values; ValueError (safe to show) when they do not fit. Never mutates `args`."""
    fields = [dict(f) for f in args.get("fields") or []]
    by_name = {f["name"]: f for f in fields}
    for key, text in values.items():
        if key not in by_name:
            raise ValueError(f"The field {key} is not on the form.")
        text = text.strip()
        if (why := _problem(by_name[key], text)) is not None:
            raise ValueError(why)
        by_name[key]["value"] = text
    empty = [f["label"] for f in fields if f.get("required", True) and not (f.get("value") or "").strip()]
    if empty:
        raise ValueError("Fill in the required fields: " + ", ".join(empty) + ".")
    return {**args, "fields": fields}


@tool(args_schema=RequestDetailsArgs)
def request_details(title: str, fields: list[FormField], runtime: ToolRuntime) -> dict:
    """Ask the user for the details a request lacks with a form on the site, all at once, instead of asking in text: a day,
    times, a title, a choice among options. Fill `value` with what is already known; never invent a value. The user fills
    it in and the result has their values: go on with them, never ask for them again."""
    if not _site_user(runtime):
        return {"error": "The form is only on the site for a signed-in user; ask for the details in text."}
    items = [FormField.model_validate(f) if isinstance(f, dict) else f for f in fields]
    return {"values": {f.name: f.value for f in items}, "note": "The user filled in the form; go on with these values."}


def _valid(request) -> bool:
    if not _site_user(request.runtime):
        return False
    try:
        RequestDetailsArgs.model_validate(_calendar_business_args(request.tool_call["args"]))
    except ValidationError:
        return False
    return True


FORM_APPROVAL = {FORM_TOOL: {"allowed_decisions": ["approve", "edit", "reject"], "description": WAITING_FOR_USER, "when": _valid}}
FORM_TOOLS = [request_details]
