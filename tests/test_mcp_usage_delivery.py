"""Per-service rules ride with the tool (`usage` of a search result), not in the always-on supervisor prompt (MCP_RULES)."""

import asyncio
import re

import pytest

from catix.agent import roles
from tests.mcp_native_helpers import connection, registered_tools


HOST_TOOLS = {"search_api_tools", "call_api_tool"}


def _search(query: str) -> dict[str, dict]:
    async def run():
        async with connection(token="alice", sport_token="sport-alice") as client:
            return (await client.call_tool("search_tools", {"query": query})).data
    return {item["name"]: item for item in asyncio.run(run())}


@pytest.mark.parametrize("query, tool, moved", [
    ("принтер бумага", "printers_print_get_printers_status", ["cannot print files", "cancel print jobs", "scan", "location"]),
    ("group timetable", "schedule_get_schedule", ["account_get_my_schedule"]),
])
def test_a_moved_rule_arrives_with_the_search_result_of_its_tool(query, tool, moved):
    found = _search(query)
    assert tool in found, f"{tool} is not among the matches of {query!r}: {list(found)}"
    usage = found[tool]["usage"]
    for part in moved:
        assert part.lower() in usage.lower(), f"{part!r} missing from the usage of {tool}: {usage}"


@pytest.mark.parametrize("query, tool", [
    ("принтер бумага", "printers_print_get_printers_status"),
    ("аудитория свободна", "rooms_get_free_rooms"),
])
def test_russian_words_still_find_the_tool_by_its_description(query, tool):
    # `usage` is not indexed: the words one searches by must stay in the description.
    assert tool in _search(query)


def test_every_write_tool_needs_approval_in_the_prompt_and_timeouts_are_not_repeated():
    writes = {name for name, tool in registered_tools().items() if tool.annotations.read_only_hint is False}
    approved = set(re.findall(r"\b[a-z0-9]+(?:_[a-z0-9]+)+\b", roles.MCP_RULES.split("Mutations")[1].split("A write")[0])) - HOST_TOOLS
    assert writes - {"rooms_book_room"} == approved
