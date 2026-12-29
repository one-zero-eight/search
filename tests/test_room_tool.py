"""book_room: asks for the missing details, checks the free rooms itself, and books only what the user approved."""

import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Command

from catix.agent import approval_edit, room_tools
from catix.agent.core import build_agent
from catix.agent.tools import AgentContext
from catix.api import ask
from catix.api.schemas import ActionEdit
from catix.innohassle import mcp_client
from catix.settings import settings
from tests.test_calendar_approval import call
from tests.test_form_tool import SITE
from tests.test_roles import ScriptedModel

FREE = {"free": [{"room_id": "3.1", "title": "Meeting Room 3.1", "windows": ["19:00-01:00"], "whole_range": True},
                 {"room_id": "3.2", "windows": ["19:00-01:00"], "whole_range": True},
                 {"room_id": "3.3", "windows": ["19:00-20:00"], "whole_range": False}],
        "booked": [], "not_bookable": {}}


@pytest.fixture
def mcp(monkeypatch):
    sent = []

    def request(method, payload, token=None, **credentials):
        sent.append((payload["name"], payload["arguments"]))
        if payload["name"] == "rooms_get_free_rooms":
            return {**FREE, "range": f"{payload['arguments']['time_from']}-{payload['arguments']['time_to']}"}
        return {"done": True, "booked": {"room": payload["arguments"]["room_id"]}}

    monkeypatch.setattr(mcp_client, "request_sync", request)
    return sent


def start(arguments, thread, context=SITE):
    script = [call("book_room", arguments, "b1"), AIMessage(content="Готово.")]
    agent = build_agent(ScriptedModel(responses=script), guardrail=False)
    config = {"configurable": {"thread_id": thread}}
    agent.invoke({"messages": [HumanMessage("забронируй переговорку")]}, config, context=context)
    return agent, config


def result(agent, config) -> dict:
    message = next(m for m in agent.get_state(config).values["messages"] if isinstance(m, ToolMessage) and m.name == "book_room")
    return json.loads(message.content)


def resume(agent, config, decision, edits=None):
    state = agent.get_state(config)
    found = [{"id": state.interrupts[0].id, "actions": 1}]
    approval_id = ask._approval(state.interrupts, state.config["configurable"]["checkpoint_id"], []).id
    agent.invoke(Command(resume=ask._decisions(found, decision, edits, state, approval_id=approval_id)), config, context=SITE)


def test_details_then_free_rooms_then_the_chosen_room_is_booked(mcp):
    agent, config = start({}, "room-full")
    card = ask._approval(agent.get_state(config).interrupts, "cp", []).actions[0]
    assert card.target == "request_details"
    assert [f.name for f in card.fields] == ["day", "time_from", "time_to", "title"]
    assert mcp == []

    resume(agent, config, "approve", [ActionEdit(index=0, values={"time_from": "19:00", "time_to": "01:00", "title": "Тест"})])
    card = ask._approval(agent.get_state(config).interrupts, "cp", []).actions[0]
    assert card.target == "rooms_book_room"
    room = next(f for f in card.fields if f.name == "room_id")
    assert room.options
    assert [o.value for o in room.options] == ["3.1", "3.2"] and room.value == "3.1"
    assert room.options[0].label == "Meeting Room 3.1"
    assert [name for name, _ in mcp] == ["rooms_get_free_rooms"]

    resume(agent, config, "approve", [ActionEdit(index=0, values={"room_id": "3.2"})])
    name, booking = mcp[-1]
    assert name == "rooms_book_room" and booking["room_id"] == "3.2" and booking["time_to"] == "01:00"
    assert result(agent, config)["done"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("needs_form", [False, True])
async def test_booking_resume_keeps_exact_card_even_if_time_and_free_rooms_change(monkeypatch, needs_form):
    """Scan secf_2ee265b9dbe9c40ffbb6ef97: replay must not resolve the implied day or auto-pick a different room."""
    from tests.test_api import FakeChats

    now = datetime(2030, 1, 1, 18, tzinfo=settings.tz)
    sent = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    async def request(method, payload, token=None):
        assert token == SITE.innohassle_token.get_secret_value()
        sent.append(payload)
        if payload["name"] == room_tools.FREE:
            free = FREE["free"] if now.day == 1 else FREE["free"][1:]
            return {**FREE, "free": free, "range": "19:00-01:00"}
        return {"done": False, "error": "The approved interval has passed."}

    monkeypatch.setattr(room_tools, "datetime", Clock)
    monkeypatch.setattr(mcp_client, "request", request)
    interval = {"time_from": "19:00", "time_to": "01:00"}
    args = {**interval, "title": "Семинар"}
    graph = build_agent(ScriptedModel(responses=[call("book_room", interval if needs_form else args, "b1"),
                                                 AIMessage("Не забронировано.")]), guardrail=False)
    fake = FakeChats()
    monkeypatch.setattr(ask, "agent", lambda: graph)
    monkeypatch.setattr(ask, "chats", fake)
    monkeypatch.setattr(ask, "_asker_name", lambda *a: None)
    monkeypatch.setattr(ask.titles, "name", lambda *a: "Бронирование")
    monkeypatch.setattr(ask.attachments, "list_for_chat", lambda *a: [])
    monkeypatch.setattr(ask.groups, "website_chat_ids", lambda *a: set())
    monkeypatch.setattr(ask.groups, "website_groups", lambda *a: [])
    query = "Забронируй переговорку"
    user = ask.UserTokenData(innohassle_id=SITE.innohassle_id, email="a@innopolis.university", token=SITE.innohassle_token)
    chat_id = fake.start(user.innohassle_id, query)
    waiting = await ask.run(query, chat_id, user)
    if needs_form:
        form_id = waiting.approval.id
        waiting = await ask.decide(user, chat_id, ask.AskDecision(decision="approve", approval_id=form_id,
                                   edits=[ActionEdit(index=0, values={"title": args["title"]})]))
        with pytest.raises(HTTPException) as stale:
            await ask.decide(user, chat_id, ask.AskDecision(decision="approve", approval_id=form_id))
        assert stale.value.status_code == 409
    expected = waiting.approval.actions[0].args
    assert expected == {"day": "2030-01-01", "room_id": "3.1", **args}
    with pytest.raises(HTTPException) as error:
        await ask.decide(user, chat_id, ask.AskDecision(decision="approve"))
    assert error.value.status_code == 422 and [request["name"] for request in sent] == [room_tools.FREE]

    now = now.replace(day=2)
    answer = await ask.decide(user, chat_id, ask.AskDecision(decision="approve", approval_id=waiting.approval.id))
    assert answer.approval is None
    assert sent[-1] == {"name": room_tools.BOOK, "arguments": expected}
    assert [request["name"] for request in sent] == [room_tools.FREE, room_tools.BOOK]


def test_legacy_or_unidentified_room_approval_is_rejected(mcp):
    """Scan secf_2ee265b9dbe9c40ffbb6ef97: a stale or unbound decision must not authorize a booking."""
    agent, config = start({"time_from": "19:00", "time_to": "01:00", "title": "Private booking title"}, "room-legacy")
    state = agent.get_state(config)
    card = state.interrupts[0]
    found = [{"id": card.id, "actions": 1}]
    request = card.value["action_requests"][0]
    old = {**request, "prepared": {k: v for k, v in request["prepared"].items() if k != "room_approval_id"}}
    paused = SimpleNamespace(values=state.values, config=state.config,
                             interrupts=[SimpleNamespace(id=card.id, value={"action_requests": [old]})])
    with pytest.raises(approval_edit.InvalidEdit, match="no longer valid") as error:
        ask._decisions(found, "approve", [ActionEdit(index=0, values={"room_id": "3.2"})], paused,
                       approval_id=state.config["configurable"]["checkpoint_id"])
    assert "Private booking title" not in str(error.value)
    agent.invoke(Command(resume={card.id: {"decisions": [{"type": "approve"}]}}), config, context=SITE)
    assert result(agent, config)["done"] is False
    assert [name for name, _ in mcp] == [room_tools.FREE]


def test_a_named_room_that_is_not_free_is_reported_with_the_free_ones(mcp):
    agent, config = start({"time_from": "10:00", "time_to": "11:00", "title": "T", "room": "301"}, "room-busy")
    assert not agent.get_state(config).interrupts
    data = result(agent, config)
    assert "error" in data and data["free"] == ["3.1", "3.2"]
    assert [name for name, _ in mcp] == ["rooms_get_free_rooms"]


def test_declining_the_details_card_calls_nothing(mcp):
    agent, config = start({}, "room-decline")
    resume(agent, config, "reject")
    assert result(agent, config)["declined"] is True
    assert mcp == []


def test_only_a_signed_in_site_user_can_book(mcp):
    agent, config = start({}, "room-anonymous", AgentContext())
    assert not agent.get_state(config).interrupts
    assert "error" in result(agent, config) and mcp == []


def test_a_passed_start_stops_before_the_approval_card(monkeypatch):
    names = []

    def request(method, payload, token=None, **credentials):
        names.append(payload["name"])
        return {**FREE, "range": "12:15-16:00"}

    monkeypatch.setattr(mcp_client, "request_sync", request)
    agent, config = start({"day": "2026-11-09", "time_from": "09:15", "time_to": "16:00", "title": "Лекция"}, "room-past")
    assert not agent.get_state(config).interrupts
    assert "error" in result(agent, config)
    assert names == ["rooms_get_free_rooms"]
