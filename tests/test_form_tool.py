"""request_details pauses for the user's form, returns their values, and refuses values that do not fit it."""

import json

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Command
from pydantic import SecretStr, ValidationError

from catix.agent.approval import DECLINED
from catix.agent.approval_edit import InvalidEdit, edit
from catix.agent.core import build_agent
from catix.agent.form_tools import RequestDetailsArgs
from catix.agent.tools import AgentContext
from catix.api import ask
from catix.api.schemas import ActionEdit
from tests.test_calendar_approval import call
from tests.test_roles import ScriptedModel

SITE = AgentContext(innohassle_id="u1", innohassle_token=SecretStr("t"))
ARGS = {"title": "Бронирование переговорки", "fields": [
    {"name": "day", "label": "Дата", "kind": "date"}, {"name": "time_from", "label": "С", "kind": "time"},
    {"name": "time_to", "label": "До", "kind": "time"}, {"name": "title", "label": "Название", "kind": "text", "value": "Встреча"},
    {"name": "room", "label": "Аудитория", "required": False}]}


def run(context, thread, args=ARGS):
    script = [call("request_details", args, "d1"), AIMessage(content="Ищу свободную переговорку.")]
    agent = build_agent(ScriptedModel(responses=script), guardrail=False)
    config = {"configurable": {"thread_id": thread}}
    agent.invoke({"messages": [HumanMessage("забронируй переговорку")]}, config, context=context)
    return agent, config


def report(agent, config):
    return next(m for m in agent.get_state(config).values["messages"] if isinstance(m, ToolMessage) and m.name == "request_details")


def test_the_form_waits_for_the_user_and_returns_their_values():
    agent, config = run(SITE, "form-approve")
    state = agent.get_state(config)
    assert len(state.interrupts) == 1
    found = [{"id": state.interrupts[0].id, "actions": 1}]
    card = ask._approval(state.interrupts, "cp", [])
    action = card.actions[0]
    assert action.target == "request_details"
    assert [(f.name, f.label, f.value) for f in action.fields] == [
        ("day", "Дата", ""), ("time_from", "С", ""), ("time_to", "До", ""), ("title", "Название", "Встреча"), ("room", "Аудитория", "")]
    assert action.fields[0].kind == "date" and action.fields[4].required is False
    with pytest.raises(InvalidEdit):
        ask._decisions(found, "approve", None, state)
    values = {"day": "2099-01-01", "time_from": "10:00", "time_to": "11:00"}
    resume = ask._decisions(found, "approve", [ActionEdit(index=0, values=values)], state)
    agent.invoke(Command(resume=resume), config, context=SITE)
    content = report(agent, config).content  # a human edit adds a note before the tool's own result
    assert json.loads(content[content.index('{"values"'):])["values"] == {**values, "title": "Встреча", "room": ""}


def test_a_cancelled_form_tells_the_model_nothing_was_given():
    agent, config = run(SITE, "form-reject")
    state = agent.get_state(config)
    found = [{"id": state.interrupts[0].id, "actions": 1}]
    agent.invoke(Command(resume=ask._decisions(found, "reject", None, state)), config, context=SITE)
    content = report(agent, config).content
    assert DECLINED in content and "values" not in content


def test_the_form_needs_a_site_user():
    agent, config = run(AgentContext(), "form-anon")
    assert agent.get_state(config).interrupts == ()
    assert "error" in json.loads(report(agent, config).content)


@pytest.mark.parametrize("values", [{"time_from": "31:00"}, {"day": "завтра"}, {"nope": "x"}])
def test_values_that_do_not_fit_the_form_are_refused(values):
    with pytest.raises(InvalidEdit):
        edit("request_details", ARGS, values)


def test_a_select_takes_only_its_options_and_a_bad_form_shape_is_invalid():
    select = {"title": "x", "fields": [{"name": "kind", "label": "Тип", "kind": "select", "options": [{"value": "a"}]}]}
    with pytest.raises(InvalidEdit):
        edit("request_details", select, {"kind": "b"})
    assert edit("request_details", select, {"kind": "a"})["fields"][0]["value"] == "a"
    with pytest.raises(ValidationError):
        RequestDetailsArgs.model_validate({"title": "x", "fields": [{"name": "kind", "label": "Тип", "kind": "select"}]})
    with pytest.raises(ValidationError):
        RequestDetailsArgs.model_validate({"title": "x", "fields": [{"name": "a", "label": "A"}, {"name": "a", "label": "B"}]})


def test_invalid_form_arguments_skip_the_card():
    agent, config = run(SITE, "form-bad", {"title": "x", "fields": []})
    assert agent.get_state(config).interrupts == ()
    message = report(agent, config)
    assert "values" not in message.content and message.status == "error"
