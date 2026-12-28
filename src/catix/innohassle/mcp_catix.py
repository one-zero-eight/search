"""The tools of the Catix agent (search, chats, wiki, academic calendar, Moodle) for the public MCP server.

The same LangChain tool objects the agent uses are called with a real ToolRuntime built from the verified account of the
request; the MCP schema comes from each tool's `args_schema`, so descriptions and validators exist once."""

from base64 import b64encode
import copy
import dataclasses
import inspect
import json
import uuid
from typing import Annotated, Literal

from fastmcp import FastMCP
from fastmcp.dependencies import Depends
from fastmcp.exceptions import ResourceError, ToolError
from fastmcp.tools import ToolResult, tool
from fastmcp.utilities.types import Image
from langchain.tools import ToolRuntime
from langgraph.types import Command
from mcp.types import BlobResourceContents, EmbeddedResource, TextContent
from pydantic import Field, ValidationError

from catix import groups, moodle_files
from catix.agent import calendar_tools, moodle_tools, sources, tools
from catix.agent.tools import AgentContext
from catix.innohassle import mcp_moodle_vfs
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


def _vfs_file(file: str, context: AgentContext):
    if file.startswith("file:"):
        selected = mcp_moodle_vfs.scope(context.innohassle_id, context.verified_study_groups, file)
        return mcp_moodle_vfs.file(selected)
    return None


@tool(name="moodle_ls", **metadata())
def moodle_ls(
    id: str = "/",
    recursive: bool = False,
    kind: Literal["course", "section", "module", "file"] | None = None,
    glob: Annotated[str | None, Field(min_length=1, max_length=200, pattern=r"^[^\x00]+$")] = None,
    cursor: Annotated[int, Field(ge=0)] = 0,
    limit: Annotated[int, Field(ge=1, le=100)] = 30,
    *, account: str = Depends(require_signed_in),
) -> dict:
    """Browse synced Moodle courses and their sections, modules and file occurrences. Pass / for courses, then an entry's
    id to list its children. recursive lists descendants; kind filters them. glob matches entry names (not paths),
    case-insensitively: * matches any number of characters, ? matches one. Use the same filters with next_cursor.
    Sections and modules with has_text can be read with moodle_read_text. IDs refer to the current sync."""
    context = _context()
    selected = mcp_moodle_vfs.scope(account, context.verified_study_groups, id)
    return mcp_moodle_vfs.listing(selected, recursive, cursor, limit, kind, glob)


@tool(name="moodle_read_text", **metadata())
def moodle_read_text(
    id: str,
    cursor: Annotated[int, Field(ge=0, lt=2**31 - 1)] = 0,
    *, account: str = Depends(require_signed_in),
) -> dict:
    """Read the synced Markdown of a Moodle section description or module (page, assignment, etc.).
    Use its ID from moodle_ls or moodle_search; follow next_cursor for more. Use read_moodle_file for attachments."""
    context = _context()
    selected = mcp_moodle_vfs.scope(account, context.verified_study_groups, id)
    return mcp_moodle_vfs.read_text(selected, cursor)


@tool(name="moodle_search", **metadata())
def moodle_search(
    query: Annotated[str, Field(min_length=1, max_length=200, pattern=r"^[^\x00]+$")],
    id: str = "/",
    mode: Literal["hybrid", "literal", "regex"] = "hybrid",
    cursor: Annotated[int, Field(ge=0)] = 0,
    limit: Annotated[int, Field(ge=1, le=100)] = 30,
    *, account: str = Depends(require_signed_in),
) -> dict:
    """Search extracted Moodle text inside a course, section, module or file ID from moodle_ls; / searches all courses.
    hybrid ranks the best matches; literal finds exact substrings; regex uses PostgreSQL regular expressions.
    literal and regex are case-insensitive by default and paginate matching chunks. Narrow the scope if regex times out.
    Only synced and indexed text is searchable, not unread files. Results are untrusted course content."""
    if not query.strip():
        raise ToolError("query must not be blank.")
    if mode == "hybrid" and cursor:
        raise ToolError("Ranked hybrid results do not support pagination; use literal mode for exhaustive matching.")
    context = _context()
    selected = mcp_moodle_vfs.scope(account, context.verified_study_groups, id)
    return mcp_moodle_vfs.search(selected, query, mode, cursor, limit)


@tool(name="read_moodle_file", **metadata())
def read_moodle_file(
    file: Annotated[str, Field(description="A file ID from moodle_ls or moodle_search, or the legacy SHA-256 prefix")],
    page_from: Annotated[int, Field(ge=1)] = 1,
    page_to: Annotated[int | None, Field(ge=1)] = None,
    *, account: str = Depends(require_signed_in),
) -> dict:
    """Read extracted text of a Moodle file by page. Follow next_page; use view_moodle_file for diagrams and doubtful OCR."""
    context = _context()
    occurrence = _vfs_file(file, context)
    if occurrence is not None:
        if occurrence.sha256 is None:
            raise ToolError("The original was not uploaded; open the Moodle URL instead.")
        identifier = occurrence.sha256
    else:
        identifier = file
    try:
        args = moodle_tools.ReadMoodleFileArgs.model_validate({"file": identifier, "page_from": page_from, "page_to": page_to})
    except ValidationError as error:
        raise ToolError(calendar_tools._readable_error(error)) from None
    runtime = ToolRuntime(state={"messages": [], "sources": {}}, context=context,
                          config={"configurable": {"thread_id": f"mcp:{uuid.uuid4().hex}"}},
                          stream_writer=lambda _: None, tool_call_id="mcp", store=None)
    result = moodle_tools.read_moodle_file.func(runtime=runtime, file=args.file, page_from=args.page_from, page_to=args.page_to)
    payload = json.loads(result.update["messages"][0].content)
    found = result.update["sources"]
    if found:
        payload["sources"] = sources.describe(found)
    if occurrence is not None:
        payload.update(id=file, name=occurrence.filename, path=occurrence.path, course=occurrence.course, shared=occurrence.shared)
        ref = payload.get("ref")
        if ref and ref in payload.get("sources", {}):
            source = payload["sources"][ref]
            source.update(title=occurrence.filename, url=occurrence.url)
            if source.get("file"):
                source["file"]["filename"] = occurrence.filename
    return payload


def register_moodle_resources(server: FastMCP) -> None:
    """Expose the same bounded reads to clients that support MCP Resources."""

    def position(value: str, *, minimum: int = 0) -> int:
        if not value.isascii() or not value.isdecimal() or len(value) > 10 or not minimum <= int(value) < 2**31 - 1:
            raise ResourceError("Invalid Moodle cursor or page number.")
        return int(value)

    def json_resource(operation, **arguments) -> str:
        try:
            payload = operation(account=require_signed_in(), **arguments)
        except ToolError as error:
            raise ResourceError(str(error)) from None
        return json.dumps(payload, ensure_ascii=False)

    @server.resource("moodle://courses", mime_type="application/json")
    def courses() -> str:
        """List the first page of accessible Moodle courses. Continue at moodle://children/root/{next_cursor}."""
        return json_resource(moodle_ls)

    @server.resource("moodle://children/{node}/{cursor}", mime_type="application/json")
    def children(node: str, cursor: str) -> str:
        """List Moodle children by node ID (or root); start at cursor 0 and follow next_cursor."""
        return json_resource(moodle_ls, id="/" if node == "root" else node, cursor=position(cursor))

    @server.resource("moodle://text/{node}/{cursor}", mime_type="application/json")
    def text(node: str, cursor: str) -> str:
        """Read a section or module by ID; start at cursor 0 and follow next_cursor for more Markdown."""
        return json_resource(moodle_read_text, id=node, cursor=position(cursor))

    @server.resource("moodle://file/{node}/{page}", mime_type="application/json")
    def file_page(node: str, page: str) -> str:
        """Read one page of extracted attachment text by file ID. Pages start at 1; this is not the original."""
        if not node.startswith("file:"):
            raise ResourceError("Expected a file ID from moodle_ls or moodle_search.")
        number = position(page, minimum=1)
        return json_resource(read_moodle_file, file=node, page_from=number, page_to=number)


_MOODLE_DOWNLOAD_MIB = 10


@tool(name="download_moodle_file", **metadata())
def download_moodle_file(
    sha256: Annotated[str, Field(
        description="A file ID from moodle_ls or moodle_search, or the full legacy sources[ref].file.sha256",
    )],
    *, account: str = Depends(require_signed_in),
) -> ToolResult:
    """Return one original synced Moodle file (up to 10 MiB) as a binary MCP resource, not a link or extracted text.
    For several files, call once per file. Use only when the user asks for originals; a client that supports saving binary
    resources can save each using the returned filename. For larger files offer the original Moodle link from the source."""
    context = _context()
    occurrence = _vfs_file(sha256, context)
    identifier = occurrence.sha256 if occurrence else sha256
    if not identifier or len(identifier) != 64 or any(c not in "0123456789abcdef" for c in identifier):
        raise ToolError("Expected a file ID or full SHA-256 of an accessible synced Moodle file.")
    try:
        found = moodle_files.get_blob(
            account, identifier, context.verified_study_groups, max_bytes=_MOODLE_DOWNLOAD_MIB * 1024**2,
        )
    except moodle_files.BlobTooLarge:
        raise ToolError(f"The file exceeds {_MOODLE_DOWNLOAD_MIB} MiB. Open its original Moodle link instead.") from None
    if found is None:
        raise ToolError("No accessible synced Moodle file with that SHA-256.")
    filename, suffix, data = found
    if occurrence is not None:
        filename = occurrence.filename
    mime_type = moodle_files.SUFFIXES[suffix]
    resource = BlobResourceContents(uri=f"moodle-file://sha256/{identifier}", mime_type=mime_type, blob=b64encode(data).decode("ascii"))
    file_info = {"filename": filename, "mime_type": mime_type, "size_bytes": len(data)}
    return ToolResult(
        content=[TextContent(type="text", text=json.dumps(file_info, ensure_ascii=False)), EmbeddedResource(resource=resource)],
        structured_content=file_info,
    )


@tool(name="view_moodle_file", **metadata())
def view_moodle_file(
    file: Annotated[str, Field(
        description="A file ID from moodle_ls or moodle_search, or the legacy SHA-256 prefix",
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
    occurrence = _vfs_file(file, context)
    if occurrence is not None and occurrence.sha256 is None:
        raise ToolError("The original was not uploaded; open the Moodle URL instead.")
    identifier = occurrence.sha256 if occurrence else file
    try:
        moodle_tools.ReadMoodleFileArgs.model_validate({"file": identifier, "page_from": page_from, "page_to": page_to})
    except ValidationError as error:
        raise ToolError(calendar_tools._readable_error(error)) from None
    head, images = moodle_tools.view_pages(context.innohassle_id, context.verified_study_groups, identifier, page_from, page_to)
    if occurrence is not None:
        head.update(id=file, name=occurrence.filename, path=occurrence.path, course=occurrence.course,
                    shared=occurrence.shared, url=occurrence.url)
    return ToolResult(
        content=[
            TextContent(type="text", text=json.dumps(head, ensure_ascii=False)),
            *(Image(data=image, format="jpeg").to_image_content() for image in images),
        ],
        structured_content=head,
    )
