"""Common MCP calls wait for name-selected consent in every exposing graph."""

import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langgraph.types import Command
from pydantic import SecretStr

from catix.agent import api_tools, core
from catix.agent.tools import AgentContext
from tests.mcp_native_helpers import input_schema
from tests.test_roles import ScriptedModel


def _graph_action(args, context=None, tool="call_api_tool", reads=None):
    script: list[BaseMessage] = []
    if reads:
        script.append(AIMessage(content="", tool_calls=reads))
    script.extend([AIMessage(content="", tool_calls=[{"name": tool, "args": args, "id": "h1"}]),
                   *[AIMessage(content="Обработано.") for _ in range(4)]])
    agent = core.build_agent(ScriptedModel(responses=script), guardrail=False)
    config = {"configurable": {"thread_id": "mcp-consent"}}
    context = context if context is not None else AgentContext(innohassle_token=SecretStr("user-token"))
    out = agent.invoke({"messages": [HumanMessage("Выполни действие во внешнем сервисе")]}, config, context=context)
    return agent, config, out


@pytest.fixture(autouse=True)
def no_chat_database(monkeypatch):
    monkeypatch.setattr(core.store, "visible_chats", lambda *a: [])


@pytest.mark.parametrize("decision,spoof", [
    ("approve", False), ("reject", {"context": {"role": "account", "innohassle_token": "forged"}})])
def test_every_context_waits_for_consent_and_sends_only_normal_credentials(monkeypatch, decision, spoof):
    from catix.innohassle import agenda
    from tests.sport_helpers import BASKETBALL, DAY, PERIOD

    monkeypatch.setattr(agenda, "events_between", lambda *a: [])
    sent = []
    args = {"name": "sport_sport_checkin", "arguments": {"training_id": 11}}

    def request(method, payload, token=None, **credentials):
        if method == "search_tools":
            assert token is None and credentials == {}
            return {"tools": [{"name": payload["query"], "inputSchema": input_schema(payload["query"])}]}
        assert token == "user-token"
        assert method == "call_tool"
        if payload["name"] == "account_get_my_schedule":
            assert credentials == {"sport_token": "sport-token"} and payload["arguments"] == PERIOD
            return agenda.merge_schedule([DAY, DAY], {"range": [DAY, DAY], "schedule": [], "bookings": []},
                                         {"range": [DAY, DAY], "events": []})
        assert credentials == {"sport_token": "sport-token"}
        if payload["name"] == "sport_get_sport_trainings":
            assert payload["arguments"] == PERIOD
            return {"range": [DAY, DAY], "trainings": [{**BASKETBALL, "training_id": 11}]}
        sent.append(payload)
        return {"done": True}

    monkeypatch.setattr(api_tools.mcp_client, "request_sync", request)
    context = AgentContext(innohassle_id="u1", innohassle_token=SecretStr("user-token"), sport_token=SecretStr("sport-token"))
    model_args = {**args, "runtime": spoof} if spoof is not False else args
    reads = [{"name": "call_api_tool", "args": {"name": name, "arguments": PERIOD}, "id": name}
             for name in ("sport_get_sport_trainings", "account_get_my_schedule")]
    agent, config, _ = _graph_action(model_args, context=context, reads=reads)
    paused = agent.get_state(config).interrupts
    assert len(paused) == 1 and sent == []
    request_args = paused[0].value["action_requests"][0]["args"]
    assert {key: value for key, value in request_args.items() if key != "runtime"} == args, "the user sees the exact arguments"
    out = agent.invoke(Command(resume={paused[0].id: {"decisions": [{"type": decision}]}}), config, context=context)
    assert not agent.get_state(config).interrupts
    assert sent == ([args] if decision == "approve" else [])
    assert all(secret not in str(out) for secret in ("user-token", "sport-token"))


def test_signup_over_the_personal_calendar_is_approved_and_written_without_reading_it(monkeypatch):
    from catix.innohassle import agenda
    from tests.sport_helpers import BASKETBALL, DAY, PERIOD

    monkeypatch.setattr(agenda, "events_between", lambda *a, **kw: pytest.fail("no calendar read"))
    sent = []
    args = {"name": "sport_sport_checkin", "arguments": {"training_id": 11}}

    def request(method, payload, token=None, **credentials):
        if method == "search_tools":
            return {"tools": [{"name": payload["query"], "inputSchema": input_schema(payload["query"])}]}
        if payload["name"] == "account_get_my_schedule":
            pytest.fail("no calendar read")
        if payload["name"] == "sport_get_sport_trainings":
            return {"range": [DAY, DAY], "trainings": [{**BASKETBALL, "training_id": 11}]}
        sent.append(payload)
        return {"done": True}

    monkeypatch.setattr(api_tools.mcp_client, "request_sync", request)
    context = AgentContext(innohassle_id="u1", innohassle_token=SecretStr("user-token"), sport_token=SecretStr("sport-token"))
    reads = [{"name": "call_api_tool", "args": {"name": "sport_get_sport_trainings", "arguments": PERIOD}, "id": "trainings"}]
    agent, config, _ = _graph_action(args, context=context, reads=reads)
    paused = agent.get_state(config).interrupts
    assert len(paused) == 1 and sent == []
    agent.invoke(Command(resume={paused[0].id: {"decisions": [{"type": "approve"}]}}), config, context=context)
    assert sent == [args]


@pytest.mark.parametrize("name", ["maps_scenes_search_areas"])
def test_reads_never_interrupt(monkeypatch, name):
    sent = []
    monkeypatch.setattr(api_tools.mcp_client, "request_sync", lambda *a, **kw: sent.append((a, kw)) or {"data": []})
    args = {"name": name, "arguments": {"query": "301"} if name == "maps_scenes_search_areas" else {}}
    agent, config, _ = _graph_action(args)
    assert not agent.get_state(config).interrupts
    assert sent


@pytest.mark.parametrize("args", [
    {"name": "call_tool", "arguments": {}},
    {"name": "unknown_mutation", "arguments": {}},
    {"name": "account_cancel_booking", "arguments": {}, "token": "forged"},
])
def test_invalid_outer_shape_and_unknown_targets_never_send_or_interrupt(monkeypatch, args):
    sent = []
    monkeypatch.setattr(api_tools.mcp_client, "request_sync", lambda *a, **kw: sent.append((a, kw)) or {})
    agent, config, out = _graph_action({**args, "runtime": {"context": {"innohassle_id": "forged"}}})
    assert not agent.get_state(config).interrupts
    assert sent == []
    result = next(m for m in out["messages"] if isinstance(m, ToolMessage) and m.name == "call_api_tool")
    assert isinstance(result.content, str)
    assert "error" in result.content.lower()


@pytest.mark.parametrize("decision", ["approve"])
def test_server_business_validation_remains_at_execution(mcp_local_protocol, monkeypatch, decision):
    from catix.innohassle import client, token

    sent = []
    original = api_tools.mcp_client.request
    monkeypatch.setattr(token, "claims", lambda value: {"uid": "u1"} if value == "user-token" else None)
    monkeypatch.setattr(client, "can_book_room", lambda *a: pytest.fail("Invalid span must fail before upstream I/O"))
    monkeypatch.setattr(client, "book_room", lambda *a: pytest.fail("Invalid span must never write"))

    async def request(method, payload, access=None, **kwargs):
        sent.append(method)
        return await original(method, payload, access, **kwargs)

    monkeypatch.setattr(api_tools.mcp_client, "request", request)
    # Individual field types/formats are valid; the server owns this cross-field rule.
    args = {"name": "rooms_book_room", "arguments": {
        "day": "2099-01-01", "room_id": "r1", "title": "Meeting", "time_from": "11:00", "time_to": "10:00"}}
    agent, config, _ = _graph_action(args)
    paused = agent.get_state(config).interrupts[0]
    assert paused.value["action_requests"][0]["args"] == args
    assert sent == ["search_tools"]
    context = AgentContext(innohassle_token=SecretStr("user-token"))
    out = agent.invoke(Command(resume={paused.id: {"decisions": [{"type": decision}]}}), config, context=context)
    assert not agent.get_state(config).interrupts
    assert sent == ["search_tools"] + (["call_tool"] if decision == "approve" else [])
    if decision == "approve":
        assert "time_to must be after time_from" in str(out)
    assert not core.action_receipt(out["messages"])


@pytest.mark.parametrize("context,name", [
    (AgentContext(), "rooms_book_room"),
    (AgentContext(innohassle_token=SecretStr("user-token")), "sport_sport_checkin"),
])
def test_missing_required_user_credentials_skip_hitl_and_network(monkeypatch, context, name):
    monkeypatch.setattr(api_tools.mcp_client, "request_sync", lambda *a, **kw: pytest.fail("No credentials"))
    agent, config, out = _graph_action({"name": name, "arguments": {}}, context=context)
    assert not agent.get_state(config).interrupts
    assert "sign" in str(out).lower()


@pytest.mark.parametrize("receipt,answer", [
    ({"done": None, "outcome": "unknown", "error": "Do not retry automatically."},
     "Результат отмены не подтверждён; повторять действие нельзя. Объявления проверить не удалось."),
])
def test_action_receipt_survives_unrelated_failed_lookup(monkeypatch, receipt, answer):
    sent = []
    args = {"name": "account_cancel_booking", "arguments": {"service": "room", "booking_id": "booking-5"}}

    def request(method, payload, token=None, **kwargs):
        if method == "search_tools":
            assert token is None and kwargs == {}
            return {"tools": [{"name": payload["query"], "inputSchema": input_schema(payload["query"])}]}
        assert method == "call_tool"
        if payload["name"] == "account_get_booking":
            assert token == "user-token" and kwargs == {}
            assert payload["arguments"] == args["arguments"]
            return {"booking": {**args["arguments"], "title": "Study group", "place": "314",
                                "starts_at": "2099-01-02T10:00:00+03:00", "ends_at": "2099-01-02T11:00:00+03:00"}}
        sent.append(payload)
        return receipt

    monkeypatch.setattr(api_tools.mcp_client, "request_sync", request)
    script: list[BaseMessage] = [AIMessage(content="", tool_calls=[{"name": "call_api_tool", "args": args, "id": "w1"}]),
              AIMessage(content=answer)]
    agent = core.build_agent(ScriptedModel(responses=script), guardrail=False)
    config = {"configurable": {"thread_id": "mixed-action-result"}}
    context = AgentContext(innohassle_token=SecretStr("user-token"))
    agent.invoke({"messages": [HumanMessage("Отмени бронь и проверь объявления.")]}, config, context=context)
    paused = agent.get_state(config).interrupts[0]
    out = agent.invoke(Command(resume={paused.id: {"decisions": [{"type": "approve"}]}}), config, context=context)
    assert sent == [args]
    messages = [*out["messages"][:-1],
                ToolMessage(content=core.TOOL_FAILURE_ANSWER, name="search", tool_call_id="h1"),
                out["messages"][-1]]
    assert core.final_answer(messages, {}).answer == answer


def _cancel_graph(monkeypatch, booking):
    sent = []
    args = {"name": "account_cancel_booking", "arguments": {"service": "room", "booking_id": "booking-5"}}

    def request(method, payload, token=None, **kwargs):
        if method == "search_tools":
            return {"tools": [{"name": payload["query"], "inputSchema": input_schema(payload["query"])}]}
        sent.append(payload["name"])
        if payload["name"] == "account_get_booking":
            return booking
        return {"done": True}

    monkeypatch.setattr(api_tools.mcp_client, "request_sync", request)
    script: list[BaseMessage] = [AIMessage(content="", tool_calls=[{"name": "call_api_tool", "args": args, "id": "w1"}]),
                                 AIMessage(content="Готово.")]
    agent = core.build_agent(ScriptedModel(responses=script), guardrail=False)
    config = {"configurable": {"thread_id": "cancel-card"}}
    context = AgentContext(innohassle_token=SecretStr("user-token"))
    out = agent.invoke({"messages": [HumanMessage("Отмени бронь.")]}, config, context=context)
    return agent, config, out, sent


def test_the_cancel_card_shows_the_booking_not_its_id(monkeypatch):
    from catix.api import ask
    details = {"title": "Study group", "starts_at": "2099-01-02T10:00:00+03:00",
               "ends_at": "2099-01-02T11:00:00+03:00", "place": "314"}
    agent, config, _, _ = _cancel_graph(monkeypatch, {"booking": details})
    state = agent.get_state(config)
    assert ask._approval(state.interrupts, "cp", state.values["api_prepared"]).actions[0].details == details


def test_async_cancel_card_reads_booking_before_approval(monkeypatch):
    import asyncio
    from catix.api import ask
    from catix.innohassle import mcp_client

    details = {"title": "Study group", "starts_at": "2099-01-02T10:00:00+03:00",
               "ends_at": "2099-01-02T11:00:00+03:00", "place": "314"}
    calls = []

    async def request(method, payload, token=None, **kwargs):
        calls.append((method, payload, token, asyncio.get_running_loop()))
        if method == "search_tools":
            return {"tools": [{"name": payload["query"], "inputSchema": input_schema(payload["query"])}]}
        return {"booking": details}

    monkeypatch.setattr(mcp_client, "request", request)
    args = {"name": "account_cancel_booking", "arguments": {"service": "room", "booking_id": "booking-5"}}
    script = [AIMessage(content="", tool_calls=[{"name": "call_api_tool", "args": args, "id": "w1"}])]
    agent = core.build_agent(ScriptedModel(responses=script), guardrail=False)
    config = {"configurable": {"thread_id": "async-cancel-card"}}
    context = AgentContext(innohassle_token=SecretStr("user-token"))

    async def run():
        await agent.ainvoke({"messages": [HumanMessage("Отмени бронь.")]}, config, context=context)
        state = await agent.aget_state(config)
        assert ask._approval(state.interrupts, "cp", state.values["api_prepared"]).actions[0].details == details
        loop = asyncio.get_running_loop()
        assert calls == [
            ("search_tools", {"query": "account_cancel_booking"}, None, loop),
            ("call_tool", {"name": "account_get_booking", "arguments": args["arguments"]}, "user-token", loop),
        ]

    asyncio.run(run())


def test_an_unreadable_booking_gets_no_cancel_card(monkeypatch):
    agent, config, out, sent = _cancel_graph(monkeypatch, {"error": "not found"})
    assert not agent.get_state(config).interrupts
    assert any("could not be read" in str(m.content) for m in out["messages"] if isinstance(m, ToolMessage))
    assert "account_cancel_booking" not in sent


@pytest.mark.parametrize("name,target,receipt,paired,expected", [
    ("call_api_tool", "account_cancel_booking", {"done": True}, True, True),
    ("call_api_tool", "account_cancel_booking", {"done": True}, False, False),
    ("call_api_tool", "unregistered_write", {"done": True}, True, False),
    ("add_to_ai_calendar", None, {"done": True}, True, True),
])
def test_action_receipts_are_matched(name, target, receipt, paired, expected):
    import json
    messages = [HumanMessage("Act"),
                AIMessage(content="", tool_calls=[{"name": name, "args": {"name": target} if target else {}, "id": "w1"}]),
                ToolMessage(content=json.dumps(receipt), name=name, tool_call_id="w1" if paired else "other"),
                AIMessage(content="Action result.")]
    assert core.action_receipt(messages) is expected
    assert core.final_answer(messages, {}).answer == "Action result."  # the model's own prose stands; no receipt, no override


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_all_graph_contexts_confirm_over_local_mcp_without_tickets(mcp_local_protocol, monkeypatch, decision):
    from catix.innohassle import agenda
    from catix.innohassle import client, mcp_account, token
    from tests.test_account import DAY, SITE

    def calendar(user_token, start, end):
        assert user_token == "user-token" and start == end == DAY
        return [], {}, {}

    def bookings(user_token, start, end):
        assert user_token == "user-token" and start == end == DAY
        return [], [], {}

    monkeypatch.setattr(mcp_account, "_calendar", calendar)
    monkeypatch.setattr(mcp_account, "_bookings", bookings)
    monkeypatch.setattr(agenda, "events_between", lambda key, start, end: [])
    writes = []
    monkeypatch.setattr(token, "claims", lambda value: {"uid": "u1"} if value == "user-token" else None)
    monkeypatch.setattr(client, "my_music_room_profile", lambda token: {"status": "free"})
    monkeypatch.setattr(client, "music_room_bookings", lambda day, **kwargs: [])
    monkeypatch.setattr(client, "music_room_hours_left", lambda token, day: (4, 10))
    monkeypatch.setattr(client, "book_music_room", lambda *a: writes.append(a) or {"id": 77})
    args = {"name": "music_book_music_room", "arguments": {
        "day": DAY.isoformat(), "time_from": "18:00", "time_to": "19:00"}}
    agent, config, _ = _graph_action(args, context=SITE)
    paused = agent.get_state(config).interrupts[0]
    assert writes == []
    assert paused.value["action_requests"][0]["args"] == args
    out = agent.invoke(Command(resume={paused.id: {"decisions": [{"type": decision}]}}), config, context=SITE)
    assert [(token, start.hour, end.hour) for token, start, end in writes] == (
        [("user-token", 18, 19)] if decision == "approve" else [])
    assert "user-token" not in str(out)
