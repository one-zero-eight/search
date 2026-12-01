"""What the user may change in an action waiting for their approval, and how a change becomes the action to run.

The site draws the form from `fields()`; the user's changed values come back as `edit()`, which returns the arguments
of the edited tool call after the same validation the model's own arguments passed. Anything else stays as the model sent it."""

import json
from typing import Any, Literal

from pydantic import ValidationError

from catix.agent.api_preflight import PreflightError, _validate, schema_field
from catix.agent.calendar_tools import AddToAiCalendarArgs, UpdateAiCalendarArgs
from catix.agent.feedback_tools import LeaveFeedbackArgs
from catix.agent.form_tools import FORM_TOOL, fill

Kind = Literal["text", "textarea", "date", "time", "number", "select"]
MISSING_FIELDS = "Fill in the required fields: {}."


class InvalidEdit(ValueError):
    """The user's change cannot be applied; the message is safe to show them."""


# tool -> (key, kind, max length, optional)
_CALENDAR = (("title", "text", 100, False), ("day", "date", None, False), ("start_time", "time", None, False),
             ("end_time", "time", None, True), ("room", "text", 200, True))
EDITABLE: dict[str, tuple[tuple[str, Kind, int | None, bool], ...]] = {
    "rooms_book_room": (("title", "text", 100, False), ("day", "date", None, False),
                        ("time_from", "time", None, False), ("time_to", "time", None, False)),
    "music_book_music_room": (("day", "date", None, False), ("time_from", "time", None, False), ("time_to", "time", None, False)),
    "events_create_draft": (("name", "text", None, False), ("description", "textarea", None, True),
                            ("starts_at", "text", None, True), ("location", "text", None, True),
                            ("duration_hours", "number", None, True)),
    "events_update_draft": (("name", "text", None, True), ("description", "textarea", None, True),
                            ("starts_at", "text", None, True), ("location", "text", None, True),
                            ("duration_hours", "number", None, True)),
    "when2meet_create_meeting": (("name", "text", None, False), ("description", "textarea", None, True)),
    "leave_feedback": (("subject", "text", 100, False), ("feedback", "textarea", 4000, False)),
    "add_to_ai_calendar": _CALENDAR,
    "update_ai_calendar": _CALENDAR,
}
_MODELS = {"add_to_ai_calendar": AddToAiCalendarArgs, "update_ai_calendar": UpdateAiCalendarArgs, "leave_feedback": LeaveFeedbackArgs}
_ALL_DAY_ONLY = {"title", "day", "room"}


def target_and_args(name: str, args: dict) -> tuple[str, dict]:
    """The operation and its business arguments: `call_api_tool` carries them one level down."""
    args = {key: value for key, value in (args or {}).items() if key != "runtime"}
    if name == "call_api_tool" and isinstance(args.get("name"), str) and isinstance(args.get("arguments"), dict):
        return args["name"], args["arguments"]
    return name, args


def fields(name: str, args: dict, prepared: dict | None = None) -> list[dict]:
    """The form of one action: only the fields it has (or may have), with their current values as text; a required
    argument the model left out (`prepared["missing"]`) is offered empty."""
    target, business = target_and_args(name, args)
    if target == FORM_TOOL:
        return [{"name": f["name"], "label": f.get("label"), "kind": f.get("kind") or "text", "value": f.get("value") or "",
                 "required": f.get("required", True),
                 "options": [{"value": o["value"], "label": o.get("label")} for o in f["options"]] if f.get("options") else None,
                 "max_length": {"text": 200, "textarea": 4000}.get(f.get("kind") or "text")}
                for f in business.get("fields") or []]
    missing = (prepared or {}).get("missing") or []
    schema = (prepared or {}).get("schema") or {}
    labels = (prepared or {}).get("labels") or {}
    result = []
    for key, kind, max_length, optional in EDITABLE.get(target, ()):
        if business.get("all_day") is True and key not in _ALL_DAY_ONLY and target.endswith("_ai_calendar"):
            continue
        if key not in business and not optional and key not in missing:
            continue
        value = business.get(key)
        result.append({"name": key, "kind": kind, "value": "" if value is None else str(value),
                       "required": not optional, "max_length": max_length, "options": None})
    for key in missing:
        if all(field["name"] != key for field in result) and (field := schema_field(schema, key)) is not None:
            if field["options"]:
                field["options"] = [{**option, "label": labels.get(key, {}).get(option["value"])} for option in field["options"]]
            result.append(field)
    for key in (prepared or {}).get("editable") or []:
        if all(field["name"] != key for field in result) and (field := schema_field(schema, key)) is not None:
            field["value"] = "" if business.get(key) is None else str(business[key])
            if field["options"]:
                field["options"] = [{**option, "label": labels.get(key, {}).get(option["value"])} for option in field["options"]]
            result.append(field)
    return result


def _property_type(schema: dict | None, key: str) -> str | None:
    field = ((schema or {}).get("properties") or {}).get(key)
    kind = field.get("type") if isinstance(field, dict) else None
    return kind if isinstance(kind, str) else None


def _number(text: str, kind: str | None):
    try:
        return int(text) if kind == "integer" else float(text)
    except ValueError:
        raise InvalidEdit("A number is expected.") from None


def edit(name: str, args: dict, values: dict[str, str], schema: dict | None = None, missing=(), editable=()) -> dict:
    """The arguments of the tool call `name` with the user's `values`, validated; InvalidEdit when they do not hold."""
    target, business = target_and_args(name, args)
    if target == FORM_TOOL:
        try:
            return fill(business, values)
        except ValueError as error:
            raise InvalidEdit(str(error)) from None
    allowed = {key: kind for key, kind, _, _ in EDITABLE.get(target, ())}
    for key in [*missing, *editable]:
        if key not in allowed and (field := schema_field(schema or {}, key)) is not None:
            allowed[key] = field["kind"]
    for key in values:
        if key not in allowed:
            raise InvalidEdit(f"The field {key} cannot be changed.")
    changed = dict(business)
    for key, text in values.items():
        text = text.strip()
        if text == "":
            if target in _MODELS:
                changed[key] = None
            elif isinstance(business.get(key), str):
                changed[key] = ""  # an empty text is a value of its own (clearing a description)
            else:
                changed.pop(key, None)
        elif allowed[key] == "number":
            changed[key] = _number(text, _property_type(schema, key))
        elif allowed[key] == "select" and _property_type(schema, key) == "boolean":
            changed[key] = text == "true"
        else:
            changed[key] = text
    if target in _MODELS:
        if changed.get("end_time"):
            changed.pop("proposed_duration_minutes", None)  # the user gave the end themselves
        try:
            _MODELS[target].model_validate(changed)
        except ValidationError as error:
            raise InvalidEdit("; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors())) from None
        return changed
    if schema is None:
        raise InvalidEdit("The action cannot be changed.")
    try:
        _validate(schema, changed)
    except PreflightError as error:
        raise InvalidEdit(MISSING_FIELDS.format(", ".join(error.missing)) if error.missing
                          else "The values do not fit the operation.") from None
    return {"name": target, "arguments": changed}


def prepared_item(prepared: list[dict], name: str, args: dict) -> dict | None:
    """What the preflight kept for this exact call: its input schema (to validate an edit) and its missing arguments."""
    target, business = target_and_args(name, args)
    wanted = json.dumps(business, sort_keys=True, default=str)
    for item in prepared or ():
        if item.get("target") == target and json.dumps(item.get("arguments"), sort_keys=True, default=str) == wanted:
            return item
    return None


def decision(name: str, args: dict, values: dict[str, str], schema: dict | None, missing=(), editable=()) -> dict[str, Any]:
    """The `edit` decision of one action."""
    new = edit(name, args, values, schema, missing, editable)
    return {"type": "edit", "edited_action": {"name": name, "args": new}}
