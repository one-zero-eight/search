"""Validate discovered write schemas before entering host approval."""

import asyncio
import json
import logging
from copy import deepcopy
from types import SimpleNamespace
from typing import Any

from jsonschema import FormatChecker
from jsonschema.validators import validator_for
from langchain.agents.middleware import AgentMiddleware, AgentState
from langchain.agents.middleware.types import hook_config
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.errors import GraphBubbleUp
from referencing import Registry
from typing_extensions import NotRequired

from catix.agent.api_tools import _needs_approval, _reviewed_args, _token
from catix.innohassle import mcp_client

log = logging.getLogger("catix.agent")


class PreflightError(ValueError):
    """Safe argument feedback, never transport exception diagnostics."""

    def __init__(self, message, *, requires_user_input=False, missing=()):
        super().__init__(message)
        self.requires_user_input = requires_user_input
        self.missing = tuple(missing)


def schema_field(schema: dict, key: str) -> dict | None:
    """The approval form's field for a required argument the model left out, empty for the user to fill; None when a
    form cannot take it (a list, an object, a union): then the model asks for it."""
    prop = ((schema or {}).get("properties") or {}).get(key)
    if not isinstance(prop, dict):
        return None
    field = {"name": key, "value": "", "required": True, "max_length": None, "options": None}
    enum = prop.get("enum")
    if isinstance(enum, list) and enum and all(isinstance(value, str) for value in enum):
        return {**field, "kind": "select", "options": [{"value": value, "label": None} for value in enum]}
    kind = prop.get("type")
    if kind == "boolean":
        return {**field, "kind": "select", "options": [{"value": "true", "label": None}, {"value": "false", "label": None}]}
    if kind in ("integer", "number"):
        return {**field, "kind": "number"}
    if kind == "string":
        length = prop.get("maxLength")
        return {**field, "kind": {"date": "date", "time": "time"}.get(prop.get("format"), "text"),
                "max_length": length if isinstance(length, int) else None}
    return None


def requires_user_input(messages):
    """Trusted, matched preflight/helper artifacts since the actual user's turn."""
    calls = {}
    pending = False
    for message in messages:
        if isinstance(message, HumanMessage):
            calls, pending = {}, False
        elif isinstance(message, AIMessage):
            calls.update((call["id"], call["name"]) for call in message.tool_calls)
        elif (isinstance(message, ToolMessage) and calls.get(message.tool_call_id) == message.name
              and isinstance(message.artifact, dict) and message.artifact.get("requires_user_input") is True):
            pending = True
    return pending


def _schema(result, target):
    if isinstance(result, dict) and "error" not in result:
        for item in result.get("tools", []):
            if isinstance(item, dict) and item.get("name") == target:
                schema = item.get("inputSchema")
                if isinstance(schema, dict):
                    return schema
    raise PreflightError("The operation's inputSchema is unavailable; no action was executed.")


def _validate(schema, arguments, *, form: bool = False) -> tuple[str, ...]:
    """The required arguments still missing when the approval form can take them (`form`); raises otherwise."""
    validator = validator_for(schema)
    validator.check_schema(schema)
    # An empty Registry refuses remote retrieval, while local $defs still resolve.
    errors = list(validator(schema, format_checker=FormatChecker(), registry=Registry()).iter_errors(arguments))
    if not errors:
        return ()
    unknown = sorted({key for error in errors if error.validator == "additionalProperties" and not error.path
                      and isinstance(error.instance, dict)
                      for key in error.instance if key not in ((error.schema or {}).get("properties") or {})})
    if unknown:
        raise PreflightError(
            "Unknown arguments: " + ", ".join(unknown) + ". The operation takes: "
            + ", ".join((schema.get("properties") or {}).keys()) + ". "
            "Call it again with these names and the same values. No action was executed.")
    missing = sorted({field for error in errors if error.validator == "required"
                      and isinstance(error.validator_value, list) and isinstance(error.instance, dict)
                      for field in error.validator_value if field not in error.instance})
    if (form and missing and all(error.validator == "required" and not error.path for error in errors)
            and all(schema_field(schema, key) is not None for key in missing)):
        return tuple(missing)
    if missing:
        raise PreflightError(
            "Missing required arguments: " + ", ".join(missing) + ". "
            "Use values explicitly provided by the user or established by tool results. "
            "Otherwise ask the user before retrying; do not invent defaults or placeholders. "
            "No action was executed.", requires_user_input=True, missing=missing,
        )
    raise PreflightError("Arguments do not satisfy inputSchema. No action was executed.")


def _discovered_schema(messages, target):
    """Only successful tool results paired to actual catalogue calls are metadata."""
    calls, found = {}, None
    for message in messages:
        if isinstance(message, AIMessage):
            calls.update((call["id"], call) for call in message.tool_calls)
        if (not isinstance(message, ToolMessage) or message.name != "search_api_tools"
                or not isinstance(message.content, str)
                or message.status != "success"
                or calls.get(message.tool_call_id, {}).get("name") != "search_api_tools"):
            continue
        try:
            found = _schema(json.loads(message.content), target)
        except (ValueError, TypeError):
            continue
    return found


def _room_choices(schema: dict, runtime) -> tuple[dict, dict]:
    """rooms_book_room without a room: the schema narrowed to the asker's bookable rooms (an enum, so the form shows a list
    and the user's pick is validated) and their titles; unchanged when the inventory cannot be read."""
    token = _token(runtime)
    if not token:
        return schema, {}
    from catix.innohassle import client as innohassle
    try:
        rooms = innohassle.bookable_rooms(token)
    except Exception:  # noqa: BLE001 - no list then: the user types the room id
        log.warning("room inventory unavailable for the approval form", exc_info=True)
        return schema, {}
    if not rooms:
        return schema, {}
    narrowed = deepcopy(schema)
    narrowed["properties"]["room_id"] = {**narrowed["properties"]["room_id"], "enum": [room["id"] for room in rooms]}
    return narrowed, {"room_id": {room["id"]: room["title"] for room in rooms
                                  if isinstance(room.get("title"), str) and room["title"].strip()}}


def _booking_query(arguments: dict) -> dict:
    return {"name": "account_get_booking", "arguments": {
        "service": arguments["service"], "booking_id": arguments["booking_id"]}}


def _booking_details(result: dict) -> dict:
    """Show the asker's booking instead of an opaque ID; no card for an unknown booking."""
    booking = result.get("booking") if isinstance(result, dict) else None
    keys = ("title", "starts_at", "ends_at", "place")
    if not isinstance(booking, dict) or not all(isinstance(booking.get(key), str) and booking[key] for key in keys):
        raise PreflightError("The booking could not be read: take its service and booking_id from account_get_my_schedule "
                             "again. No action was executed.")
    return {key: booking[key] for key in keys}


def _prepared(call, args, state, schema, runtime):
    # The site shows the arguments themselves; `schema` validates the user's edit of them.
    displayed = {key: deepcopy(field["default"]) for key, field in schema.get("properties", {}).items()
                 if isinstance(field, dict) and "default" in field}
    displayed.update(deepcopy(args.arguments))
    missing = _validate(schema, displayed, form=True)
    labels = {}
    if args.name == "rooms_book_room" and "room_id" in missing:
        schema, labels = _room_choices(schema, runtime)
    return {"call_id": call["id"], "target": args.name, "arguments": deepcopy(args.arguments),
            "schema": deepcopy(schema), **({"missing": list(missing)} if missing else {}),
            **({"labels": labels} if labels else {})}


class ApiPreflightState(AgentState):
    api_prepared: NotRequired[list[dict]]


class ApiPreflightMiddleware(AgentMiddleware[ApiPreflightState, Any]):
    """Listed after HITL: after_model hooks run in reverse order.

    This separate node commits descriptions before HITL interrupts. Resuming only
    replays HITL's pure lookup, not schema I/O or formatting. Each new model batch replaces
    the prepared list; failures return paired results for the entire unexecuted batch.
    """

    state_schema = ApiPreflightState

    @staticmethod
    def _clarify(request):
        # Inspect checkpoint state, not request-only HumanMessage reminders.
        if not requires_user_input(request.state["messages"]):
            return request
        return request.override(tool_choice="none", messages=[*request.messages, HumanMessage(
            "Required action arguments are missing. Ask the user for the missing values now. "
            "Do not invent values, retry the action, or call other tools before the user replies."
        )])

    def wrap_model_call(self, request, handler):
        return handler(self._clarify(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._clarify(request))

    @staticmethod
    def _candidates(state, runtime):
        last = state["messages"][-1]
        return [call for call in last.tool_calls if call["name"] == "call_api_tool"
                and _needs_approval(SimpleNamespace(tool_call=call, runtime=runtime))] if isinstance(last, AIMessage) else []

    @staticmethod
    def _finish(state, prepared, errors):
        if errors:
            return {"api_prepared": [], "messages": [ToolMessage(
                content=json.dumps({"error": str(errors.get(call["id"], "Not executed: another call in this batch failed preflight."))}),
                name=call["name"], tool_call_id=call["id"], status="error",
                artifact={"requires_user_input": True} if getattr(errors.get(call["id"]), "requires_user_input", False) else None,
            ) for call in state["messages"][-1].tool_calls], "jump_to": "model"}
        return {"api_prepared": prepared}

    def _blocked(self, state):
        # Fail closed even if a provider ignores tool_choice="none". Do not
        # allow an invented repair, read, or helper delegation to reach tools.
        last = state["messages"][-1]
        if isinstance(last, AIMessage) and last.tool_calls and requires_user_input(state["messages"]):
            error = PreflightError("Ask the user for the missing arguments before calling tools.", requires_user_input=True)
            return self._finish(state, [], {call["id"]: error for call in last.tool_calls})
        return None

    @hook_config(can_jump_to=["model"])
    def after_model(self, state, runtime):
        if blocked := self._blocked(state):
            return blocked
        errors, prepared = {}, []
        for call in self._candidates(state, runtime):
            args = _reviewed_args(call)
            try:
                schema = _discovered_schema(state["messages"], args.name)
                if schema is None:
                    schema = _schema(mcp_client.request_sync("search_tools", {"query": args.name}), args.name)
                _validate(schema, args.arguments, form=True)
                item = _prepared(call, args, state, schema, runtime)
                if args.name == "account_cancel_booking" and not item.get("missing"):
                    result = mcp_client.request_sync("call_tool", _booking_query(args.arguments), _token(runtime))
                    item["details"] = _booking_details(result)
                prepared.append(item)
            except GraphBubbleUp:
                raise
            except PreflightError as error:
                errors[call["id"]] = error
                if error.requires_user_input:
                    break
            except Exception:
                errors[call["id"]] = "Preflight is unavailable. No action was executed."
        return self._finish(state, prepared, errors)

    @hook_config(can_jump_to=["model"])
    async def aafter_model(self, state, runtime):
        if blocked := self._blocked(state):
            return blocked
        errors, prepared = {}, []
        for call in self._candidates(state, runtime):
            args = _reviewed_args(call)
            try:
                schema = _discovered_schema(state["messages"], args.name)
                if schema is None:
                    schema = _schema(await mcp_client.request("search_tools", {"query": args.name}), args.name)
                _validate(schema, args.arguments, form=True)
                item = await asyncio.to_thread(_prepared, call, args, state, schema, runtime)
                if args.name == "account_cancel_booking" and not item.get("missing"):
                    result = await mcp_client.request("call_tool", _booking_query(args.arguments), _token(runtime))
                    item["details"] = _booking_details(result)
                prepared.append(item)
            except GraphBubbleUp:
                raise
            except PreflightError as error:
                errors[call["id"]] = error
                if error.requires_user_input:
                    break
            except Exception:
                errors[call["id"]] = "Preflight is unavailable. No action was executed."
        return self._finish(state, prepared, errors)
