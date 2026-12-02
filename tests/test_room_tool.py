"""book_room: asks for the missing details, checks the free rooms itself, and books only what the user approved."""

import json

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Command

from catix.agent.core import build_agent
from catix.agent.tools import AgentContext
from catix.api import ask
from catix.api.schemas import ActionEdit
from catix.innohassle import mcp_client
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
            return FREE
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
    agent.invoke(Command(resume=ask._decisions(found, decision, edits, state)), config, context=SITE)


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
