"""The asker's sport through MCP with InNoHassle Sport faked: their hours and what is left, the
trainings they may go to, checking in only after they approve it, and the Sport token taken only from the site and only
when it is theirs (api/auth.py verify_asker)."""

import asyncio
from datetime import date, datetime, time, timedelta

import pytest
from fastmcp.exceptions import ToolError
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.types import Command
from pydantic import SecretStr

from catix.agent.core import build_agent
from catix.agent.tools import AgentContext
from catix.api import auth
from catix.innohassle import client as innohassle
from catix.innohassle import sport as sport_api
from catix.settings import settings
from tests.mcp_native_helpers import call
from tests.test_account import native_mcp  # noqa: F401
from tests.test_roles import ScriptedModel

pytestmark = pytest.mark.usefixtures("native_mcp")

SITE = AgentContext(innohassle_token=SecretStr("user-token"), innohassle_id="u1", sport_token=SecretStr("sport-token"))
NO_SPORT = AgentContext(innohassle_token=SecretStr("user-token"), innohassle_id="u1")
TODAY = datetime.now(settings.tz).date()
FRIDAY = TODAY + timedelta(days=2)


def _at(day: date, hour: int, minute: int = 0) -> str:
    return datetime.combine(day, time(hour, minute), settings.tz).isoformat()


def _training(training_id: int, sport: str, group: str, day: date, hour: int, *, taken: int = 3, capacity: int = 20, **more) -> dict:
    return {"id": training_id, "start": _at(day, hour), "end": _at(day, hour + 1, 30), "is_all_day": False,
            "training_location": {"id": 1, "name": "Sport Complex, Hall 1"}, "display_name": group, "sport_name": sport,
            "group_name": group, "training_custom_name": None, "is_accredited": True, "is_club": False, "is_paid": False,
            "sport_id": 1, "group_id": 1, "checkins_count": taken, "max_checkins": capacity, **more}  # fmt: skip


VOLLEYBALL = _training(11, "Volleyball", "Volleyball (Beginners)", FRIDAY, 18)
FULL = _training(12, "Volleyball", "Volleyball (Advanced)", FRIDAY, 20, taken=20)
SWIMMING = _training(13, "Swimming", "Swimming", TODAY + timedelta(days=1), 9)


@pytest.fixture
def sport(monkeypatch):
    """InNoHassle Sport of a student checked in to the swimming tomorrow; what was checked in (training_id, checkin)."""
    done: list[tuple[int, bool]] = []
    schedule = [{"training": SWIMMING, "checked_in": True, "can_check_in": False},
                {"training": VOLLEYBALL, "checked_in": False, "can_check_in": True},
                {"training": FULL, "checked_in": False, "can_check_in": False}]  # fmt: skip

    def mine(token, start, end):
        assert token == "sport-token"
        return [t for t in schedule if start <= datetime.fromisoformat(t["training"]["start"]) < end]

    def check_in(token, training_id, checkin):
        if training_id == 12:
            raise innohassle.ServiceError(400, "You cannot check in at this training")
        done.append((training_id, checkin))

    monkeypatch.setattr(sport_api, "me", lambda token: {"user_id": 42, "full_name": "Ivan", "student_info":
                        {"student_status": "Normal", "medical_group": "General", "is_college": False}})  # fmt: skip
    monkeypatch.setattr(sport_api, "hours", lambda token, student_id: {"semester_id": 5, "debt": 2, "self_sport_hours": 4,
                        "hours_from_groups": 10, "required_hours": 30} if student_id == 42 else {})  # fmt: skip
    monkeypatch.setattr(sport_api, "current_semester", lambda token: {"name": "F26", "end": (TODAY + timedelta(days=40)).isoformat()})
    monkeypatch.setattr(sport_api, "my_trainings", mine)
    monkeypatch.setattr(sport_api, "training", lambda token, training_id: {11: VOLLEYBALL, 12: FULL, 13: SWIMMING}[training_id])
    monkeypatch.setattr(sport_api, "check_in", check_in)
    return done


def test_the_askers_hours_and_what_is_left(sport):
    out = call("sport_get_my_sport", {}, token="user-token", sport_token="sport-token")
    assert out["hours"] == {"done": 14, "from_trainings": 10, "self_sport": 4, "required": 30, "debt": 2, "left": 18}
    assert out["semester"] == {"name": "F26", "ends": (TODAY + timedelta(days=40)).isoformat(), "days_left": 40}
    assert out["medical_group"] == "General" and "debt" in out["note"]
    assert [t["training_id"] for t in out["checked_in"]] == [13], "only the trainings they are checked in to"


def test_the_trainings_they_may_go_to_with_places_and_check_in(sport):
    out = call("sport_get_sport_trainings", {"date_from": TODAY.isoformat(), "date_to": FRIDAY.isoformat(), "sport": "volley"},
               token="user-token", sport_token="sport-token")
    assert [(t["training_id"], t["places_left"], t["can_check_in"]) for t in out["trainings"]] == [(11, 17, True), (12, 0, False)]
    first = out["trainings"][0]
    assert first == {"training_id": 11, "date": FRIDAY.strftime("%Y-%m-%d %a"), "name": "Volleyball (Beginners)", "time": "18:00-19:30",
                     "starts_at": VOLLEYBALL["start"], "ends_at": VOLLEYBALL["end"],
                     "place": "Sport Complex, Hall 1", "places_left": 17, "checked_in": False, "can_check_in": True}  # fmt: skip
    assert "no places left" in out["rules"]
    swimming = call("sport_get_sport_trainings", {"date_from": TODAY.isoformat(), "date_to": FRIDAY.isoformat(), "sport": "swim"},
                    token="user-token", sport_token="sport-token")["trainings"]
    assert swimming[0]["checked_in"] is True and "can_check_in" not in swimming[0]
    none = call("sport_get_sport_trainings", {"date_from": TODAY.isoformat(), "date_to": FRIDAY.isoformat(), "sport": "Tennis"},
                token="user-token", sport_token="sport-token")
    assert none["trainings"] == [] and "Swimming" in none["note"] and "Volleyball" in none["note"]


def test_without_the_sport_token_nothing_is_asked(sport):
    for name, args in [("sport_get_my_sport", {}), ("sport_get_sport_trainings", {}),
                       ("sport_sport_checkin", {"training_id": 11})]:
        with pytest.raises(ToolError, match="separate InNoHassle Sport sign-in"):
            call(name, args, token="user-token")
    assert not sport


@pytest.mark.parametrize(("decision", "cancel"), [("approve", False), ("reject", True)])
def test_checking_in_waits_for_the_askers_approval(sport, decision, cancel, monkeypatch):
    from catix.innohassle import agenda
    from catix.innohassle import mcp_account

    monkeypatch.setattr(mcp_account, "_calendar", lambda *a: ([], {}, {}))
    monkeypatch.setattr(mcp_account, "_bookings", lambda *a: ([], [], {}))
    monkeypatch.setattr(agenda, "events_between", lambda *a: [])
    training_id = 13 if cancel else 11
    question = "отмени запись на плавание" if cancel else "запиши меня на волейбол в пятницу"
    period = {"date_from": FRIDAY.isoformat(), "date_to": FRIDAY.isoformat()}
    script = ([] if cancel else [AIMessage(content="", tool_calls=[
        {"name": "call_api_tool", "args": {"name": "sport_get_sport_trainings", "arguments": period}, "id": "trainings"},
        {"name": "call_api_tool", "args": {"name": "account_get_my_schedule", "arguments": period}, "id": "agenda"},
    ])]) + [
        AIMessage(content="", tool_calls=[{"name": "call_api_tool", "args": {
            "name": "sport_sport_checkin", "arguments": {"training_id": training_id, "cancel": cancel}}, "id": "h1"}]),
        AIMessage(content="Обработано."),
    ]
    agent = build_agent(ScriptedModel(responses=script), guardrail=False)
    config = {"configurable": {"thread_id": "sport-consent"}}
    agent.invoke({"messages": [HumanMessage(question)]}, config, context=SITE)
    paused = agent.get_state(config).interrupts
    assert len(paused) == 1 and not sport
    request = paused[0].value["action_requests"][0]
    assert request["name"] == "call_api_tool" and request["args"]["name"] == "sport_sport_checkin"
    assert request["args"]["arguments"] == {"training_id": training_id, "cancel": cancel}
    agent.invoke(Command(resume={paused[0].id: {"decisions": [{"type": decision}]}}), config, context=SITE)
    assert sport == ([(training_id, not cancel)] if decision == "approve" else [])
    assert not agent.get_state(config).interrupts


@pytest.mark.parametrize(("args", "wrong"), [({"training_id": 0}, True)])
def test_mcp_rejects_invalid_checkin_before_upstream_write(args, wrong, sport):
    if wrong:
        refused = call("sport_sport_checkin", args, token="user-token", sport_token="sport-token")
        assert refused["done"] is False and refused["code"] == "invalid_arguments"
        assert not sport
    else:
        assert call("sport_sport_checkin", args, token="user-token", sport_token="sport-token")["done"] is True
        assert sport == [(11, True)]


@pytest.mark.parametrize(("header", "kept"), [
    ("sport-mine", True),  # the same Innopolis email, whatever its case
    ("sport-other", False),  # another user's
])  # fmt: skip
def test_the_sport_token_is_taken_only_when_it_is_the_askers(monkeypatch, header, kept):
    emails = {"sport-mine": "A@innopolis.university", "sport-other": "b@innopolis.university"}
    monkeypatch.setattr(auth.innohassle_token, "sport_email", emails.get)
    user = auth.UserTokenData(innohassle_id="u1", email="a@innopolis.university", token=SecretStr("good"))
    asker = asyncio.run(auth.verify_asker(user, header))
    assert (asker.sport_token is not None and asker.sport_token.get_secret_value() == header) is kept
    assert "sport" not in asker.model_dump_json() and "sport-" not in repr(asker), "never shown, never kept"
