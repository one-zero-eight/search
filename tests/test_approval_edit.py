"""What the user may change in an action waiting for approval: the form, and how a change becomes the action to run."""

from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from catix.agent import api_preflight
from catix.agent.api_preflight import schema_field
from catix.agent.approval_edit import InvalidEdit, edit, fields
from catix.api import ask
from catix.api.schemas import ActionEdit

BOOKING = {"room_id": "su-office", "day": "2099-01-01", "title": "Planning", "time_from": "10:00", "time_to": "12:00"}
CALENDAR = {"title": "Meeting", "day": "2099-01-01", "start_time": "15:00", "end_time": "16:00", "all_day": False, "room": "108"}
FEEDBACK = {"subject": "catix", "feedback": "More chats, please"}
SCHEMA = {"type": "object", "required": ["room_id", "day", "title", "time_from", "time_to"],
          "properties": {key: {"type": "string"} for key in BOOKING}}


def _shown(form):
    return {field["name"]: field["value"] for field in form}


def test_a_room_booking_offers_its_editable_arguments_with_current_values():
    form = fields("call_api_tool", {"name": "rooms_book_room", "arguments": BOOKING})
    assert [(f["name"], f["kind"], f["required"]) for f in form] == [
        ("title", "text", True), ("day", "date", True), ("time_from", "time", True), ("time_to", "time", True)]
    assert _shown(form) == {"title": "Planning", "day": "2099-01-01", "time_from": "10:00", "time_to": "12:00"}
    assert fields("call_api_tool", {"name": "unknown_operation", "arguments": BOOKING}) == []


def test_a_calendar_event_offers_its_fields_and_an_all_day_event_only_the_date_part():
    form = fields("add_to_ai_calendar", CALENDAR)
    assert [f["name"] for f in form] == ["title", "day", "start_time", "end_time", "room"]
    assert next(f for f in form if f["name"] == "title")["max_length"] == 100
    assert not next(f for f in form if f["name"] == "room")["required"]
    all_day = {**CALENDAR, "all_day": True, "start_time": None, "end_time": None}
    assert [f["name"] for f in fields("add_to_ai_calendar", all_day)] == ["title", "day", "room"]


def test_feedback_offers_both_texts_and_ignores_the_models_runtime():
    form = fields("leave_feedback", {**FEEDBACK, "runtime": {"context": {}}})
    assert [(f["name"], f["kind"], f["max_length"]) for f in form] == [("subject", "text", 100), ("feedback", "textarea", 4000)]
    assert _shown(form) == FEEDBACK


def test_a_valid_change_replaces_only_that_field():
    assert edit("add_to_ai_calendar", CALENDAR, {"title": "New title"}) == {**CALENDAR, "title": "New title"}
    assert edit("leave_feedback", FEEDBACK, {"subject": "idea"}) == {**FEEDBACK, "subject": "idea"}


def test_an_empty_optional_value_clears_the_field():
    assert edit("add_to_ai_calendar", CALENDAR, {"room": "  "})["room"] is None
    assert edit("add_to_ai_calendar", CALENDAR, {"end_time": ""})["end_time"] is None


def test_a_field_the_form_did_not_offer_is_refused():
    with pytest.raises(InvalidEdit):
        edit("add_to_ai_calendar", CALENDAR, {"all_day": "true"})
    with pytest.raises(InvalidEdit):
        edit("call_api_tool", {"name": "rooms_book_room", "arguments": BOOKING}, {"room_id": "other"}, SCHEMA)


@pytest.mark.parametrize("values", [{"day": "not-a-date"}, {"title": ""}, {"start_time": "17:00"}, {"end_time": "9am"}])
def test_a_value_that_does_not_hold_is_refused(values):
    with pytest.raises(InvalidEdit):
        edit("add_to_ai_calendar", CALENDAR, values)


def test_the_proposed_duration_is_dropped_once_the_user_gives_the_end():
    proposed = {"title": "Meeting", "day": "2099-01-01", "start_time": "09:00", "proposed_duration_minutes": 90}
    changed = edit("add_to_ai_calendar", proposed, {"end_time": "10:15"})
    assert changed["end_time"] == "10:15" and "proposed_duration_minutes" not in changed
    assert edit("add_to_ai_calendar", proposed, {"title": "Other"})["proposed_duration_minutes"] == 90


def test_an_edited_api_call_is_validated_by_its_schema_and_keeps_the_operation():
    call = {"name": "rooms_book_room", "arguments": BOOKING}
    assert edit("call_api_tool", call, {"title": "Retro"}, SCHEMA) == {
        "name": "rooms_book_room", "arguments": {**BOOKING, "title": "Retro"}}
    with pytest.raises(InvalidEdit):
        edit("call_api_tool", call, {"title": ""}, {**SCHEMA, "properties": {**SCHEMA["properties"], "title": {"type": "string", "minLength": 1}}})
    with pytest.raises(InvalidEdit):
        edit("call_api_tool", call, {"title": "Retro"}, None)


def test_a_number_follows_the_schema_type():
    schema = {"type": "object", "properties": {"duration_hours": {"type": "integer"}}}
    call = {"name": "events_create_draft", "arguments": {"name": "Evening"}}
    assert edit("call_api_tool", call, {"duration_hours": "3"}, schema)["arguments"]["duration_hours"] == 3
    with pytest.raises(InvalidEdit):
        edit("call_api_tool", call, {"duration_hours": "three"}, schema)


def _paused(name, args, prepared=()):
    interrupt = SimpleNamespace(id="i1", value={"action_requests": [{"name": name, "args": args}]})
    return SimpleNamespace(interrupts=[interrupt], values={"api_prepared": list(prepared)})


def test_a_decision_with_edits_resumes_with_the_edited_action():
    found = [{"id": "i1", "actions": 1}]
    resume = ask._decisions(found, "approve", [ActionEdit(index=0, values={"subject": "idea"})], _paused("leave_feedback", FEEDBACK))
    assert resume == {"i1": {"decisions": [{"type": "edit", "edited_action": {
        "name": "leave_feedback", "args": {**FEEDBACK, "subject": "idea"}}}]}}
    call = {"name": "rooms_book_room", "arguments": BOOKING}
    prepared = [{"call_id": "c", "target": "rooms_book_room", "arguments": BOOKING, "schema": SCHEMA}]
    resume = ask._decisions(found, "approve", [ActionEdit(index=0, values={"title": "Retro"})], _paused("call_api_tool", call, prepared))
    assert resume["i1"]["decisions"][0]["edited_action"]["args"] == {"name": "rooms_book_room", "arguments": {**BOOKING, "title": "Retro"}}


def test_a_decision_without_changes_stays_a_plain_approve_and_bad_changes_are_refused():
    found = [{"id": "i1", "actions": 1}]
    paused = _paused("leave_feedback", FEEDBACK)
    assert ask._decisions(found, "approve", [ActionEdit(index=0, values={})], paused) == {"i1": {"decisions": [{"type": "approve"}]}}
    with pytest.raises(InvalidEdit):
        ask._decisions(found, "approve", [ActionEdit(index=1, values={"subject": "x"})], paused)
    with pytest.raises(InvalidEdit):
        ask._decisions(found, "reject", [ActionEdit(index=0, values={"subject": "x"})], paused)
    with pytest.raises(InvalidEdit):
        ask._decisions(found, "approve", [ActionEdit(index=0, values={"nope": "x"})], paused)


CANCEL_SCHEMA = {"type": "object", "required": ["service", "booking_id"], "properties": {
    "service": {"type": "string", "enum": ["music_room", "room"]}, "booking_id": {"type": "string", "maxLength": 200}}}
CANCEL = {"name": "account_cancel_booking", "arguments": {"booking_id": "48994"}}
CANCEL_PREPARED = {"target": "account_cancel_booking", "arguments": {"booking_id": "48994"},
                   "schema": CANCEL_SCHEMA, "missing": ["service"]}


def test_a_required_argument_the_model_left_out_is_offered_empty_from_the_schema():
    assert fields("call_api_tool", CANCEL, CANCEL_PREPARED) == [
        {"name": "service", "kind": "select", "value": "", "required": True, "max_length": None, "options": [{"value": "music_room", "label": None}, {"value": "room", "label": None}]}]


def test_the_missing_argument_filled_on_the_form_completes_the_action():
    assert edit("call_api_tool", CANCEL, {"service": "room"}, CANCEL_SCHEMA, ["service"]) == {
        "name": "account_cancel_booking", "arguments": {"booking_id": "48994", "service": "room"}}
    with pytest.raises(InvalidEdit):
        edit("call_api_tool", CANCEL, {"service": "pool"}, CANCEL_SCHEMA, ["service"])
    with pytest.raises(InvalidEdit, match="service"):
        edit("call_api_tool", CANCEL, {"service": ""}, CANCEL_SCHEMA, ["service"])


def test_approving_without_the_missing_fields_is_refused_but_declining_is_not():
    found = [{"id": "i1", "actions": 1}]
    paused = _paused("call_api_tool", CANCEL, [CANCEL_PREPARED])
    with pytest.raises(InvalidEdit, match="Fill in the required fields: service."):
        ask._decisions(found, "approve", None, paused)
    assert ask._decisions(found, "reject", None, paused) == {"i1": {"decisions": [{"type": "reject", "message": ask.DECLINED}]}}
    resume = ask._decisions(found, "approve", [ActionEdit(index=0, values={"service": "room"})], paused)
    assert resume["i1"]["decisions"][0]["edited_action"]["args"]["arguments"] == {"booking_id": "48994", "service": "room"}


def test_a_missing_title_of_a_room_booking_is_an_editable_field():
    arguments = {key: value for key, value in BOOKING.items() if key != "title"}
    form = fields("call_api_tool", {"name": "rooms_book_room", "arguments": arguments},
                  {"target": "rooms_book_room", "arguments": arguments, "schema": SCHEMA, "missing": ["title"]})
    title = next(f for f in form if f["name"] == "title")
    assert title["kind"] == "text" and title["value"] == "" and title["required"] is True and title["max_length"] == 100


def test_a_boolean_argument_is_a_yes_no_list_and_a_list_argument_has_no_field():
    schema = {"type": "object", "properties": {"cancel": {"type": "boolean"}, "who": {"type": "array", "items": {"type": "string"}}}}
    field = schema_field(schema, "cancel")
    assert field["kind"] == "select" and field["options"] == [{"value": "true", "label": None}, {"value": "false", "label": None}]
    assert schema_field(schema, "who") is None
    call = {"name": "sport_sport_checkin", "arguments": {"training_id": 7}}
    assert edit("call_api_tool", call, {"cancel": "true"}, schema, ["cancel"])["arguments"] == {"training_id": 7, "cancel": True}


ROOM_SCHEMA = {"type": "object", "required": ["room_id", "day", "time_from", "time_to", "title"],
               "properties": {"room_id": {"type": "string", "maxLength": 80}, "day": {"type": "string", "format": "date"},
                              "time_from": {"type": "string"}, "time_to": {"type": "string"},
                              "title": {"type": "string", "maxLength": 100}}}
ROOM_CALL = {"name": "rooms_book_room", "arguments": {}}
ROOM_VALUES = {"room_id": "301", "day": "2099-01-01", "time_from": "10:00", "time_to": "11:00", "title": "T"}


def _room_prepared(runtime):
    args = SimpleNamespace(name="rooms_book_room", arguments={})
    return api_preflight._prepared({"id": "c"}, args, {}, ROOM_SCHEMA, runtime)


def test_a_booking_without_a_room_offers_the_bookable_rooms(monkeypatch):
    monkeypatch.setattr("catix.innohassle.client.bookable_rooms",
                        lambda token: [{"id": "301", "title": "Room 301"}, {"id": "su-office", "title": None}])
    runtime = SimpleNamespace(context=SimpleNamespace(innohassle_token=SecretStr("t")))
    item = _room_prepared(runtime)
    assert item["missing"] == ["day", "room_id", "time_from", "time_to", "title"]
    form = fields("call_api_tool", ROOM_CALL, item)
    assert [f["name"] for f in form] == ["title", "day", "time_from", "time_to", "room_id"]
    assert form[-1]["kind"] == "select"
    assert form[-1]["options"] == [{"value": "301", "label": "Room 301"}, {"value": "su-office", "label": None}]
    with pytest.raises(InvalidEdit):
        edit("call_api_tool", ROOM_CALL, {**ROOM_VALUES, "room_id": "999"}, item["schema"], item["missing"])
    assert edit("call_api_tool", ROOM_CALL, ROOM_VALUES, item["schema"], item["missing"])["arguments"]["room_id"] == "301"


def test_a_booking_without_a_room_keeps_a_text_field_when_the_rooms_cannot_be_read(monkeypatch):
    def down(token):
        raise httpx.ConnectError("down")

    monkeypatch.setattr("catix.innohassle.client.bookable_rooms", down)
    runtime = SimpleNamespace(context=SimpleNamespace(innohassle_token=SecretStr("t")))
    item = _room_prepared(runtime)
    assert fields("call_api_tool", ROOM_CALL, item)[-1]["kind"] == "text" and "labels" not in item
    monkeypatch.setattr("catix.innohassle.client.bookable_rooms", lambda token: pytest.fail("no token, no fetch"))
    item = _room_prepared(None)
    assert fields("call_api_tool", ROOM_CALL, item)[-1]["kind"] == "text"
