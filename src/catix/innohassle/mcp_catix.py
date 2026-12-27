"""The tools of the Catix agent (search, chats, wiki, academic calendar, Moodle) for the public MCP server.

The same LangChain tool objects the agent uses are called with a real ToolRuntime built from the verified account of the
request; the MCP schema comes from each tool's `args_schema`, so descriptions and validators exist once."""

from base64 import b64encode
import copy
import dataclasses
import inspect
import json
import uuid
from typing import Annotated

from fastmcp.dependencies import Depends
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult, tool
from fastmcp.utilities.types import Image
from langchain.tools import ToolRuntime
from langgraph.types import Command
from mcp.types import BlobResourceContents, EmbeddedResource, TextContent
from pydantic import Field, ValidationError

from catix import groups, moodle_files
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

_MOODLE_DOWNLOAD_MIB = 10


@tool(name="download_moodle_file", **metadata())
def download_moodle_file(
    sha256: Annotated[str, Field(
        pattern=r"^[0-9a-f]{64}$",
        description="The full `sources[ref].file.sha256` of a Moodle file result, not the short `file` used to read pages",
    )],
    *, account: str = Depends(require_signed_in),
) -> ToolResult:
    """Return one original synced Moodle file (up to 10 MiB) as a binary MCP resource, not a link or extracted text.
    For several files, call once per file. Use only when the user asks for originals; a client that supports saving binary
    resources can save each using the returned filename. For larger files offer the original Moodle link from the source."""
    context = _context()
    try:
        found = moodle_files.get_blob(
            account, sha256, context.verified_study_groups, max_bytes=_MOODLE_DOWNLOAD_MIB * 1024**2,
        )
    except moodle_files.BlobTooLarge:
        raise ToolError(f"The file exceeds {_MOODLE_DOWNLOAD_MIB} MiB. Open its original Moodle link instead.") from None
    if found is None:
        raise ToolError("No accessible synced Moodle file with that SHA-256.")
    filename, suffix, data = found
    mime_type = moodle_files.SUFFIXES[suffix]
    resource = BlobResourceContents(uri=f"moodle-file://sha256/{sha256}", mime_type=mime_type, blob=b64encode(data).decode("ascii"))
    file_info = {"filename": filename, "mime_type": mime_type, "size_bytes": len(data)}
    return ToolResult(
        content=[TextContent(type="text", text=json.dumps(file_info, ensure_ascii=False)), EmbeddedResource(resource=resource)],
        structured_content=file_info,
    )


@tool(name="view_moodle_file", **metadata())
def view_moodle_file(
    file: Annotated[str, Field(
        pattern=r"^[0-9a-f]{12,64}$",
        description="The `file` of a find_moodle_files or read_moodle_file result or of a moodle piece of search",
    )],
    page_from: Annotated[int, Field(ge=1, description="The first page (slide) to show, as read_moodle_file numbers them")] = 1,
    page_to: Annotated[int | None, Field(
        ge=1, description="The last page to show (inclusive), at most 5 pages a call; omit for page_from alone",
    )] = None,
    *, account: str = Depends(require_signed_in),
) -> ToolResult:
    """Look at pages of one of your Moodle files as images (JPEG), at most 5 a call: when the text read_moodle_file gives is
    doubtful (it has `ocr`: a scan read by OCR) or garbled (formulas, tables, diagrams, pictures). PDF, Office files and
    pictures; a text file has no images."""
    context = _context()
    head, images = moodle_tools.view_pages(context.innohassle_id, context.verified_study_groups, file, page_from, page_to)
    return ToolResult(
        content=[
            TextContent(type="text", text=json.dumps(head, ensure_ascii=False)),
            *(Image(data=image, format="jpeg").to_image_content() for image in images),
        ],
        structured_content=head,
    )
