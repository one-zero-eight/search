"""The tools of the Catix agent (search, chats, wiki, academic calendar, Moodle, AI Calendar, feedback) for the public MCP server.

The same LangChain tool objects the agent uses are called with a real ToolRuntime built from the verified account of the
request; the MCP schema comes from each tool's `args_schema`, so descriptions and validators exist once."""

import copy
import dataclasses
import inspect
import json
import uuid
from typing import Annotated

from fastmcp.dependencies import Depends
from fastmcp.exceptions import ToolError
from fastmcp.tools import tool
from langchain.tools import ToolRuntime
from langgraph.types import Command
from pydantic import SecretStr, ValidationError

from catix import groups
from catix.agent import calendar_tools, feedback_tools, moodle_tools, sources, tools
from catix.agent.tools import AgentContext
from catix.innohassle.mcp_declarations import invalid_arguments, metadata, require_innohassle


def _context() -> AgentContext:
    """The asker's context, as api/ask.py builds it for the site: the chats of the account's verified groups only."""
    from catix.innohassle.mcp_server import _identity

    identity = _identity.get()
    assert identity is not None and identity.token  # the request boundary set it
    verified = groups.website_groups(identity.token)
    return AgentContext(
        allowed_chat_ids=frozenset(groups.website_chat_ids(verified)), user_telegram_id=identity.telegram_id,
        study_group=verified[0] if len(verified) == 1 else None, verified_study_groups=tuple(verified),
        innohassle_token=SecretStr(identity.token), innohassle_id=identity.uid, innohassle_email=identity.email,
        sport_token=SecretStr(identity.sport_token) if identity.sport_token else None,
    )


def _expose(agent_tool, *, write: bool = False, prepare=None, description: str | None = None, fields: dict[str, str] | None = None):
    schema = agent_tool.args_schema

    def run(**arguments) -> dict:
        arguments.pop("token")  # the dependency's value: the credential was checked by the request boundary
        try:
            values = schema.model_validate(arguments)
        except ValidationError as error:
            message = calendar_tools._readable_error(error)
            if write:
                return invalid_arguments(message)
            raise ToolError(message) from None
        kwargs = {name: getattr(values, name) for name in schema.model_fields}
        context = _context()
        if prepare:
            context, kwargs = prepare(context, kwargs)
        runtime = ToolRuntime(
            state={"messages": [], "sources": {}}, context=context,
            config={"configurable": {"thread_id": f"mcp:{uuid.uuid4().hex}"}},
            stream_writer=lambda _: None, tool_call_id="mcp", store=None,
        )
        result = agent_tool.func(runtime=runtime, **kwargs)
        if not isinstance(result, Command):
            return result
        payload = json.loads(result.update["messages"][0].content)
        found = result.update["sources"]
        return {**payload, "sources": sources.describe(found)} if found else payload

    fields = fields or {}
    parameters = []
    for name, field in schema.model_fields.items():
        if name in fields:
            field = copy.copy(field)
            field.description = fields[name]
        parameters.append(inspect.Parameter(
            name, inspect.Parameter.KEYWORD_ONLY, annotation=Annotated[field.annotation, field],
            default=inspect.Parameter.empty if field.is_required() else field.default,
        ))
    parameters.append(inspect.Parameter("token", inspect.Parameter.KEYWORD_ONLY, annotation=str, default=Depends(require_innohassle)))
    setattr(run, "__signature__", inspect.Signature(parameters, return_annotation=dict))
    run.__annotations__ = {p.name: p.annotation for p in parameters} | {"return": dict}
    run.__name__ = run.__qualname__ = agent_tool.name
    return tool(name=agent_tool.name, description=description or agent_tool.description, **metadata(write=write))(run)


def _named_group(context: AgentContext, kwargs: dict) -> tuple[AgentContext, dict]:
    """A group named in the call is the caller's own choice (the agent's check needs the question's text): the data is public."""
    group = kwargs["group"]
    if not group:
        return context, kwargs
    return dataclasses.replace(context, verified_study_groups=(group,), study_group=group), {**kwargs, "group": None}


search = _expose(tools.search)
read_chats = _expose(tools.read_chats)
read_wiki = _expose(tools.read_wiki)
get_academic_calendar = _expose(tools.get_academic_calendar, prepare=_named_group)
get_my_moodle = _expose(moodle_tools.get_my_moodle)
find_moodle_files = _expose(moodle_tools.find_moodle_files)
read_moodle_file = _expose(moodle_tools.read_moodle_file)
CONFIRM = "Acts at once, without any confirmation by the server: show the user exactly what will be done and get their yes first."
add_to_ai_calendar = _expose(calendar_tools.add_to_ai_calendar, write=True, description=(
    "Add one personal event to the user's AI Calendar, not a booking or enrollment. If no end is known, leave end_time unset; "
    "proposed_duration_minutes=90 sets a 90-minute end as an explicit proposal. Never invent end_time. Without start_time the "
    "event is all-day. No recurrence or notifications. A repeated title and start keeps the existing details. " + CONFIRM),
    fields={"proposed_duration_minutes": "Use 90 to give a new timed event whose end is unknown a 90-minute end, when the user "
            "agrees to it. Cannot combine with end_time/end_day/all_day."})
update_ai_calendar = _expose(calendar_tools.update_ai_calendar, write=True, description=(
    "Replace one owned AI Calendar event. Read it first (account_get_my_schedule) and pass every unchanged field too: omitted "
    "room and end_time are cleared. Without start_time the event is all-day. A material edit clears its old source "
    "attribution. No booking, recurrence or notifications. " + CONFIRM),
    fields={"proposed_duration_minutes": "Use 90 to give the event a 90-minute end, when the user agrees to it. Cannot combine "
            "with end_time/end_day/all_day."})
remove_from_ai_calendar = _expose(calendar_tools.remove_from_ai_calendar, write=True, description=(
    "Remove one event from the user's AI Calendar, by its calendar_event_id from account_get_my_schedule. " + CONFIRM))
leave_feedback = _expose(feedback_tools.leave_feedback, write=True, description=(
    "Send the user's feedback to the InNoHassle team (one-zero-eight): a bug, a wish, an idea, or a chat they want added to "
    "the search, in the user's words; the form's contact field gets their Innopolis email. Only when the user asks for it; "
    "send it once. " + CONFIRM))
