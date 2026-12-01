"""One host read assembles the personal agenda; all services/storage are synthetic."""
from dataclasses import replace

from copy import deepcopy
from datetime import date, datetime
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from fastmcp.exceptions import ToolError

from catix.agent.tools import AgentContext
from catix.innohassle import agenda, mcp_account, mcp_client, mcp_server
from catix.innohassle.client import ServiceError

from tests.mcp_native_helpers import call
from tests.test_schedule_source_timeouts import DAY as SOURCE_DAY, SPORT_TOKEN, TOKEN, sources, training_row  # noqa: F401 - pytest fixtures
DAY = "2026-11-09"
PERIOD = {"date_from": DAY, "date_to": DAY}
ASKED = datetime.fromisoformat(DAY + "T06:00:00+03:00")
CONTEXT = AgentContext(innohassle_id="synthetic-owner", innohassle_token=SecretStr("synthetic-ih"), asked_at=ASKED)
CLASS = {"title": "Selected English", "kind": "class", "calendar": "english-selected", "calendar_uid": "class-uid",
         "starts_at": DAY + "T09:00:00+03:00", "ends_at": DAY + "T10:30:00+03:00"}
BOOKING = {"title": "Study room", "service": "room", "booking_id": "AA+/BB==", "room": "314",
           "starts_at": DAY + "T12:00:00+03:00", "ends_at": DAY + "T13:00:00+03:00"}
LOCAL = {"title": "My meeting", "calendar_event_id": 17, "all_day": False,
         "starts_at": DAY + "T08:00:00Z", "ends_at": DAY + "T08:30:00Z", "source": "https://example.test/message"}


@pytest.fixture(autouse=True)
def signed_in(monkeypatch):
    monkeypatch.setattr(mcp_server.token_verifier, "claims", lambda value: {"uid": "synthetic-owner"} if value == "synthetic-ih" else None)
    monkeypatch.setattr(mcp_account, "_now", lambda: ASKED)
    monkeypatch.setattr(agenda, "events_between", lambda *a: [])


def external_is(monkeypatch, external):
    """Stub the InNoHassle half of the MCP agenda; an exception instance is raised instead. Returns the calls."""
    seen = []

    def read(token, start, end, sport_token, *services):
        seen.append((token, start, end, sport_token))
        if isinstance(external, Exception):
            raise external
        return deepcopy(external)

    monkeypatch.setattr(mcp_account, "_external_schedule", read)
    return seen


def agenda_of(**arguments):
    return call("account_get_my_schedule", arguments, token="synthetic-ih")


def test_one_read_combines_both_sources_and_preserves_ids(monkeypatch):
    local_reads = []
    external = {"range": [DAY, DAY], "schedule": [CLASS], "bookings": [BOOKING]}
    original = deepcopy(external)
    sent = external_is(monkeypatch, external)

    def events(key, start, end):
        local_reads.append((key, start, end))
        return [LOCAL]

    monkeypatch.setattr(agenda, "events_between", events)
    result = agenda_of(**PERIOD)
    assert sent == [("synthetic-ih", date(2026, 11, 9), date(2026, 11, 9), None)]
    assert local_reads == [("ih:synthetic-owner", date(2026, 11, 9), date(2026, 11, 9))]
    assert result["range"] == [DAY, DAY] and result["complete"] is True
    assert result["total"] == 3 and result["truncated"] is False
    assert [e["title"] for e in result["events"]] == ["Selected English", "My meeting", "Study room"]
    assert [e["source"] for e in result["events"]] == ["innohassle", "ai_calendar", "innohassle"]
    assert result["events"][0]["calendar_uid"] == "class-uid"
    assert result["events"][1]["calendar_event_id"] == 17
    assert result["events"][1]["starts_at"] == DAY + "T11:00:00+03:00"
    assert result["events"][1]["source_url"] == LOCAL["source"]
    assert result["events"][2]["booking_id"] == "AA+/BB=="
    assert result["sources"]["innohassle"]["status"] == "complete"
    assert result["sources"]["ai_calendar"]["status"] == "complete"
    assert external == original


def test_host_reads_checked_in_sport_through_native_account_transport(monkeypatch, sources):
    from catix.agent import api_tools
    from tests.mcp_native_helpers import connection

    assert SOURCE_DAY == DAY
    sources["trainings"] = [training_row(), training_row(52, checked_in=False)]
    context = replace(CONTEXT, innohassle_token=SecretStr(TOKEN), sport_token=SecretStr(SPORT_TOKEN))
    def native_connection(token=None, *, sport_token=None):
        return connection(token=token, sport_token=sport_token)

    monkeypatch.setattr(mcp_client, "_connection", native_connection)
    monkeypatch.setattr(agenda, "events_between", lambda *args: [LOCAL])
    result = api_tools._call("account_get_my_schedule", SimpleNamespace(context=context), PERIOD)
    events = result["events"]
    assert result["complete"] is True
    assert any(row.get("calendar_event_id") == 17 for row in events)
    sport_events = [row for row in events if row.get("kind") == "sport"]
    assert len(sport_events) == 1 and sport_events[0]["title"] == "Swimming"
    assert sport_events[0]["ends_at"] == f"{DAY}T09:30:00+03:00"
    direct = [request for request in sources["requests"] if request.url.path == "/users/me/schedule"]
    assert len(direct) == 1 and direct[0].headers["Authorization"] == f"Bearer {SPORT_TOKEN}"
    assert not any(request.url.path.endswith("sport.ics") for request in sources["requests"])
    assert SPORT_TOKEN not in str(result) and TOKEN not in str(result)


def test_generic_host_does_not_forward_sport_credential_to_other_account_reads(monkeypatch):
    from catix.agent import api_tools

    context = replace(CONTEXT, sport_token=SecretStr(SPORT_TOKEN))
    sent = []

    def request(method, payload, token=None, **credentials):
        sent.append((method, payload, token, credentials))
        return {"booking": {"id": "reservation"}}

    monkeypatch.setattr(mcp_client, "request_sync", request)
    result = api_tools._call("account_get_booking", SimpleNamespace(context=context),
                             {"service": "room", "booking_id": "reservation"})
    assert result == {"booking": {"id": "reservation"}}
    assert sent == [("call_tool", {"name": "account_get_booking", "arguments": {
        "service": "room", "booking_id": "reservation"}}, "synthetic-ih", {})]


@pytest.mark.parametrize("broken", ["external_exception", "external_error", "local_exception", "external_partial", "external_truncated",
                                   "local_truncated", "wrong_period", "malformed_bookings"])
def test_unavailable_or_partial_source_does_not_hide_the_other(monkeypatch, broken):
    external = {"range": [DAY, DAY], "schedule": [CLASS], "bookings": []}
    if broken == "external_exception":
        external = ServiceError(503, "sensitive upstream diagnostic")
    elif broken == "external_error":
        external = {"error": "sensitive upstream diagnostic"}
    elif broken == "external_partial":
        external["not_read"] = ["class: selected English feed unavailable"]
    elif broken == "external_truncated":
        external["note"] = "Only the first 40 are shown; narrow the dates."
    elif broken == "wrong_period":
        external["range"] = ["2026-11-10", "2026-11-10"]
    elif broken == "malformed_bookings":
        external["bookings"] = None

    def local(*a, **kw):
        if broken == "local_exception":
            raise RuntimeError("sensitive database diagnostic")
        return [LOCAL] * (41 if broken == "local_truncated" else 1)

    external_is(monkeypatch, external)
    monkeypatch.setattr(agenda, "events_between", local)
    result = agenda_of(**PERIOD)
    assert result["complete"] is False and result["not_read"]
    assert "sensitive" not in str(result)
    good_source = "innohassle" if broken.startswith("local") else "ai_calendar"
    assert any(event["source"] == good_source for event in result["events"])
    assert result["sources"][good_source]["status"] == "complete"
    if broken.endswith("truncated"):
        assert result["truncated"] is True
    if broken == "malformed_bookings":
        assert any(event["title"] == CLASS["title"] for event in result["events"])


def test_default_dates_anchor_to_question_and_match_for_both_sources(monkeypatch):
    local_reads = []
    sent = external_is(monkeypatch, {"range": [DAY, "2026-11-15"], "schedule": [], "bookings": []})
    monkeypatch.setattr(agenda, "events_between", lambda key, start, end: local_reads.append((str(start), str(end))) or [])
    result = agenda_of()
    assert result["range"] == [DAY, "2026-11-15"] and result["complete"] is True
    assert sent == [("synthetic-ih", date(2026, 11, 9), date(2026, 11, 15), None)]
    assert local_reads == [(DAY, "2026-11-15")]


def test_signed_in_external_failure_never_substitutes_group_timetable(monkeypatch):
    sent = external_is(monkeypatch, {"error": "Unavailable"})
    monkeypatch.setattr(mcp_client, "request_sync", lambda *a, **kw: pytest.fail("Only the account MCP leaf reads the agenda"))
    monkeypatch.setattr(agenda, "events_between", lambda *a: [LOCAL])
    result = agenda_of(**PERIOD)
    assert len(sent) == 1
    assert result["complete"] is False and result["events"][0]["source"] == "ai_calendar"
    assert result["sources"]["innohassle"]["status"] == "unavailable"


def test_all_failed_is_not_a_successful_empty_agenda(monkeypatch):
    external_is(monkeypatch, {"error": "Unavailable"})
    def broken(*a):
        raise RuntimeError("sensitive database diagnostic")
    monkeypatch.setattr(agenda, "events_between", broken)
    result = agenda_of()
    assert result["complete"] is False and result["events"] == []
    assert all(s["status"] == "unavailable" for name, s in result["sources"].items() if name != "moodle")
    assert "sensitive" not in str(result)


def test_root_uses_one_tool_and_keeps_combined_read_as_evidence(monkeypatch):
    import json
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from catix.agent import core
    from catix.common.status import TOOL_PHASE
    from tests.test_roles import ScriptedModel

    monkeypatch.setattr(agenda, "events_between", lambda *a: [LOCAL])
    sent = []

    def request(method, payload, token=None, **credentials):
        sent.append((method, payload))
        local = agenda.read_ai_calendar("ih:synthetic-owner", date(2026, 11, 9), date(2026, 11, 9))
        return agenda.merge_schedule([DAY, DAY], {"range": [DAY, DAY], "schedule": [CLASS], "bookings": []}, local)

    monkeypatch.setattr(mcp_client, "request_sync", request)
    monkeypatch.setattr(core.store, "visible_chats", lambda *a: [])
    arguments = {"name": "account_get_my_schedule", "arguments": PERIOD}
    agent = core.build_agent(ScriptedModel(responses=[
        AIMessage(content="", tool_calls=[{"name": "call_api_tool", "args": arguments, "id": "agenda"}]),
        AIMessage(content="У вас английский и личная встреча."),
    ]), guardrail=False)
    config = {"configurable": {"thread_id": "combined-agenda"}}
    result = agent.invoke({"messages": [HumanMessage("Что у меня завтра?")]}, config, context=CONTEXT)
    messages = [m for m in result["messages"] if isinstance(m, ToolMessage)]
    assert len(messages) == 1 and messages[0].name == "call_api_tool"
    assert sent == [("call_tool", arguments)]
    assert isinstance(messages[0].content, str)
    assert json.loads(messages[0].content)["total"] == 2
    assert not agent.get_state(config).interrupts
    assert "call_api_tool" in TOOL_PHASE


@pytest.mark.parametrize("row", [{}, {**CLASS, "title": []}, {**CLASS, "starts_at": "not a timestamp"}])
def test_bad_event_does_not_abort_unaffected_source_or_prove_completeness(monkeypatch, row):
    external_is(monkeypatch, {"range": [DAY, DAY], "schedule": [row], "bookings": []})
    monkeypatch.setattr(agenda, "events_between", lambda *a: [LOCAL])
    result = agenda_of(**PERIOD)
    assert result["complete"] is False and result["not_read"]
    assert result["events"][0]["calendar_event_id"] == 17


@pytest.mark.parametrize("tool_name", ["call_api_tool"])
def test_agenda_progress_is_shown_before_any_tool_result(monkeypatch, tool_name):
    import asyncio
    from langchain_core.messages import AIMessageChunk
    from catix.api import ask
    from catix.common.status import TOOL_PHASE
    from catix.agent.core import SUPERVISOR_NAME

    chunk = AIMessageChunk(content="", id="model", tool_call_chunks=[
        {"name": tool_name, "args": "", "id": "agenda", "index": 0}])
    event = ("messages", (chunk, {"langgraph_node": "model", "lc_agent_name": SUPERVISOR_NAME}))
    queue = asyncio.Queue()
    class Stream:
        async def astream(self, *a, **kw):
            yield event
            # The consumer must publish progress before the tool yields its result.
            sent = [queue.get_nowait() for _ in range(queue.qsize())]
            assert ("status", {"phase": TOOL_PHASE[tool_name]}) in sent
            yield "values", {"messages": []}
    monkeypatch.setattr(ask, "agent", lambda: Stream())
    asyncio.run(ask.stream_agent({}, {}, CONTEXT, queue))



def test_services_reads_only_the_named_sources(monkeypatch):
    kinds_seen = []

    def calendar(token, start, end, sport_token=None, kinds=None):
        kinds_seen.append(kinds)
        return [], {}, {}

    def no_bookings(*args):
        pytest.fail("bookings were not asked for")

    def no_local(*args):
        pytest.fail("the AI Calendar was not asked for")

    monkeypatch.setattr(mcp_account, "_calendar", calendar)
    monkeypatch.setattr(mcp_account, "_bookings", no_bookings)
    monkeypatch.setattr(agenda, "events_between", no_local)
    out = agenda_of(**PERIOD, services=["sport"])
    assert kinds_seen == [frozenset({"sport"})]
    assert out["sources"].keys() == {"innohassle"} and out["services"] == ["sport"]

    monkeypatch.setattr(agenda, "events_between", lambda *a: [])
    monkeypatch.setattr(mcp_account, "_bookings", lambda *a: ([], [], {}))
    out = agenda_of(**PERIOD, services=[])
    assert out["services"] == ["classes", "sport", "events", "bookings", "ai", "moodle"]
    assert out["sources"].keys() == {"innohassle", "ai_calendar", "moodle"}
    assert out["sources"]["moodle"]["status"] == "not_synced" and out["complete"] is True


def test_unknown_service_is_refused(monkeypatch):
    def no_read(*args, **kwargs):
        pytest.fail("a refused request must not read anything")

    monkeypatch.setattr(mcp_account, "_external_schedule", no_read)
    monkeypatch.setattr(agenda, "events_between", no_read)
    with pytest.raises(ToolError):
        agenda_of(**PERIOD, services=["calendar"])


def test_moodle_deadlines_join_the_agenda(monkeypatch):
    from datetime import timezone

    from catix.moodle_sync import Scope

    monkeypatch.setattr(mcp_account, "_moodle_agenda", lambda token, uid, s, e: agenda.read_moodle(uid, [], s, e))
    due = datetime.fromisoformat(DAY + "T23:59:00+03:00").astimezone(timezone.utc)
    scopes = []
    monkeypatch.setattr(agenda.moodle_sync, "scopes", lambda *a, **k: scopes)
    monkeypatch.setattr(agenda.moodle_sync, "deadlines", lambda *a, **k: [
        {"kind": "assignment", "name": "Homework 3", "course": "Algebra", "due": due, "shared": False}])
    scopes.append(Scope("synthetic-owner", 7, True))
    out = agenda_of(**PERIOD, services=["moodle"])
    [event] = out["events"]
    assert (event["source"], event["kind"], event["deadline_type"], event["time"]) == ("moodle", "deadline", "assignment", "23:59")
    assert out["sources"]["moodle"]["status"] == "complete"
    scopes.clear()
    out = agenda_of(**PERIOD, services=["moodle"])
    assert out["sources"]["moodle"]["status"] == "not_synced" and out["not_read"] == [] and out["complete"] is True
