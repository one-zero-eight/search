"""The tools of the Catix agent (search, chats, wiki, academic calendar, Moodle) for the public MCP server.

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
from pydantic import ValidationError

from catix import groups
from catix.agent import calendar_tools, moodle_tools, sources, tools
from catix.agent.tools import AgentContext
from catix.innohassle.mcp_declarations import metadata, require_signed_in


def _context() -> AgentContext:
    """The asker's context, as api/ask.py builds it for the site: the chats of the account's verified groups only."""
    from catix.innohassle.mcp_server import _identity

    identity = _identity.get()
    assert identity is not None and identity.uid  # the request boundary set it
    verified = groups.integration_groups(identity.email)
    return AgentContext(
        allowed_chat_ids=frozenset(groups.website_chat_ids(verified)),
        study_group=verified[0] if len(verified) == 1 else None, verified_study_groups=tuple(verified),
        innohassle_id=identity.uid, innohassle_email=identity.email,
    )


def _expose(agent_tool, *, prepare=None, description: str | None = None, fields: dict[str, str] | None = None):
    schema = agent_tool.args_schema

    def run(**arguments) -> dict:
        arguments.pop("account")  # the dependency's value: the sign-in was checked by the request boundary
        try:
            values = schema.model_validate(arguments)
        except ValidationError as error:
            message = calendar_tools._readable_error(error)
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
    parameters.append(inspect.Parameter("account", inspect.Parameter.KEYWORD_ONLY, annotation=str, default=Depends(require_signed_in)))
    setattr(run, "__signature__", inspect.Signature(parameters, return_annotation=dict))
    run.__annotations__ = {p.name: p.annotation for p in parameters} | {"return": dict}
    run.__name__ = run.__qualname__ = agent_tool.name
    return tool(name=agent_tool.name, description=description or agent_tool.description, **metadata())(run)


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
