"""Real graph/protocol checks: required arguments the model left out are filled on the approval form."""
import asyncio
import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langgraph.types import Command
from pydantic import SecretStr

from catix.agent import core
from catix.agent.approval_edit import InvalidEdit
from catix.agent.tools import AgentContext
from catix.api import ask
from catix.api.schemas import ActionEdit
from catix.innohassle import client, mcp_client, token
from tests.test_roles import ScriptedModel


MISSING_TITLE = {
    "name": "rooms_book_room",
    "arguments": {"day": "2099-01-01", "room_id": "su-office", "time_from": "10:00", "time_to": "12:00"},
}
QUESTION = "Забронируй su-office 1 января 2099 года с 10:00 до 12:00."


def tool_call(name, args, ident):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": ident}])


@pytest.mark.parametrize("asynchronous", [False, True])
def test_missing_title_reaches_the_approval_form_without_a_write(mcp_http_protocol, monkeypatch, asynchronous):
    calls, writes = [], []
    async_request = mcp_client.request
    monkeypatch.setattr(core.store, "visible_chats", lambda *a: [])
    monkeypatch.setattr(token, "claims", lambda value: {"uid": "test-user"} if value == "synthetic-user" else None)
    monkeypatch.setattr(client, "book_room", lambda *a: writes.append(a) or {"outlook_booking_id": "test-booking"})
    monkeypatch.setattr(client, "bookable_rooms", lambda *a: pytest.fail("No detail lookup for invalid arguments"))

    async def record_async(method, arguments, access=None, **kwargs):
        # Both request_sync and native async callers reach this boundary once.
        calls.append((method, access, kwargs))
        return await async_request(method, arguments, access, **kwargs)

    monkeypatch.setattr(mcp_client, "request", record_async)
    script: list[BaseMessage] = [
        tool_call("search_api_tools", {"query": "rooms_book_room"}, "discover"),
        tool_call("call_api_tool", MISSING_TITLE, "incomplete"),
        *[AIMessage(content="Готово.") for _ in range(2)],
    ]
    agent = core.build_agent(ScriptedModel(responses=script), guardrail=False)
    config = {"configurable": {"thread_id": f"missing-title-{asynchronous}"}}
    context = AgentContext(innohassle_token=SecretStr("synthetic-user"))
    inputs = {"messages": [HumanMessage(QUESTION)]}
    (asyncio.run(agent.ainvoke(inputs, config, context=context)) if asynchronous
     else agent.invoke(inputs, config, context=context))
    state = agent.get_state(config)
    assert len(state.interrupts) == 1
    assert writes == []
    assert calls == [("search_tools", None, {})], calls
    assert state.values["api_prepared"][0]["missing"] == ["title"]
    form = ask._approval(state.interrupts, "cp", state.values["api_prepared"]).actions[0].fields
    title = next(field for field in form if field.name == "title")
    assert title.value == "" and title.required is True


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_the_title_filled_on_the_form_is_booked_after_consent(mcp_http_protocol, monkeypatch, decision):
    requests, writes = [], []
    original = mcp_client.request
    monkeypatch.setattr(token, "claims", lambda value: {"uid": "test-user"} if value == "synthetic-user" else None)
    monkeypatch.setattr(core.store, "visible_chats", lambda *a: [])
    monkeypatch.setattr(client, "bookable_rooms", lambda *a: pytest.fail("Confirmation must not fetch display details"))
    monkeypatch.setattr(client, "can_book_room", lambda *a: (True, None))
    occupancy = []
    monkeypatch.setattr(client, "room_bookings", lambda *a, **kw: occupancy.append((a, kw)) or [])
    monkeypatch.setattr(client, "book_room", lambda *a: writes.append(a) or {"outlook_booking_id": "test-booking"})

    async def record(method, arguments, access=None, **kwargs):
        requests.append(method)
        return await original(method, arguments, access, **kwargs)

    monkeypatch.setattr(mcp_client, "request", record)
    script: list[BaseMessage] = [
        tool_call("search_api_tools", {"query": "rooms_book_room"}, "discover"),
        tool_call("call_api_tool", MISSING_TITLE, "incomplete"),
        AIMessage(content="Бронирование подтверждено сервисом." if decision == "approve" else "Бронирование не выполнялось."),
    ]
    agent = core.build_agent(ScriptedModel(responses=script), guardrail=False)
    config = {"configurable": {"thread_id": f"form-{decision}"}}
    context = AgentContext(innohassle_token=SecretStr("synthetic-user"))
    agent.invoke({"messages": [HumanMessage(QUESTION)]}, config, context=context)
    pending = agent.get_state(config).interrupts
    assert len(pending) == 1 and writes == [] and occupancy == []
    assert requests == ["search_tools"]
    found = [{"id": pending[0].id, "actions": 1}]
    with pytest.raises(InvalidEdit):
        ask._decisions(found, "approve", None, agent.get_state(config))
    edits = [ActionEdit(index=0, values={"title": "Заседание студсовета"})] if decision == "approve" else None
    resume = ask._decisions(found, decision, edits, agent.get_state(config))
    agent.invoke(Command(resume=resume), config, context=context)
    assert not agent.get_state(config).interrupts
    assert requests == ["search_tools"] + (["call_tool"] if decision == "approve" else [])
    assert len(writes) == (1 if decision == "approve" else 0)
    assert occupancy == ([(('synthetic-user', *writes[0][3:]), {'room_id': 'su-office'})]
                         if decision == "approve" else [])
    if writes:
        access, room, title, start, end = writes[0]
        assert (access, room, title) == ("synthetic-user", "su-office", "Заседание студсовета")
        assert (start.hour, end.hour) == (10, 12)


def test_a_booking_with_nothing_given_opens_the_full_form(mcp_http_protocol, monkeypatch):
    writes = []
    monkeypatch.setattr(token, "claims", lambda value: {"uid": "test-user"} if value == "synthetic-user" else None)
    monkeypatch.setattr(core.store, "visible_chats", lambda *a: [])
    monkeypatch.setattr(client, "bookable_rooms", lambda *a: [{"id": "su-office", "title": "Student Union office"}])
    monkeypatch.setattr(client, "can_book_room", lambda *a: (True, None))
    monkeypatch.setattr(client, "room_bookings", lambda *a, **kw: [])
    monkeypatch.setattr(client, "book_room", lambda *a: writes.append(a) or {"outlook_booking_id": "test-booking"})
    script: list[BaseMessage] = [
        tool_call("search_api_tools", {"query": "rooms_book_room"}, "discover"),
        tool_call("call_api_tool", {"name": "rooms_book_room", "arguments": {}}, "empty"),
        AIMessage(content="Бронирование подтверждено сервисом."),
    ]
    agent = core.build_agent(ScriptedModel(responses=script), guardrail=False)
    config = {"configurable": {"thread_id": "form-empty"}}
    context = AgentContext(innohassle_token=SecretStr("synthetic-user"))
    agent.invoke({"messages": [HumanMessage(QUESTION)]}, config, context=context)
    state = agent.get_state(config)
    assert len(state.interrupts) == 1 and writes == []
    form = ask._approval(state.interrupts, "cp", state.values["api_prepared"]).actions[0].fields
    assert [f.name for f in form] == ["title", "day", "time_from", "time_to", "room_id"]
    assert all(f.value == "" and f.required is True for f in form)
    found = [{"id": state.interrupts[0].id, "actions": 1}]
    values = {"room_id": "su-office", "day": "2099-01-01", "time_from": "10:00", "time_to": "12:00", "title": "Заседание"}
    resume = ask._decisions(found, "approve", [ActionEdit(index=0, values=values)], agent.get_state(config))
    agent.invoke(Command(resume=resume), config, context=context)
    assert writes[0][:3] == ("synthetic-user", "su-office", "Заседание")
