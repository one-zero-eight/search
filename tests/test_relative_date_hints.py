"""Deterministic relative-date regressions; no model or external services."""

import asyncio
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from langchain.agents.middleware import ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.runtime import Runtime

from catix.agent import core
from catix.agent.tools import AgentContext
from catix.common import dates

TZ = ZoneInfo("Europe/Moscow")
TRACE_ASKED_AT = datetime.fromisoformat("2026-11-08T07:20:55+03:00")
TRACE_QUESTION = "предложи мне тренировки на после завтра"


def test_original_training_trace_resolves_the_whole_phrase():
    """Trace dc23b42b40763a13cecb0f40c2bc92a1 must not inject tomorrow."""
    assert dates.question_dates(TRACE_QUESTION, TRACE_ASKED_AT) == [
        "'после завтра' = 2026-11-10 Tue (in 2 days)"
    ]


@pytest.mark.parametrize(("phrase", "sent_at", "expected"), [
    ("The\tday  after\ntomorrow", TRACE_ASKED_AT, date(2026, 11, 10)),
])
def test_long_relative_phrase_is_one_date_preserving_its_text(phrase, sent_at, expected):
    assert dates.found_dates(f"({phrase})!", sent_at, sent_at) == [(phrase, expected)]
    assert dates.question_dates(phrase, sent_at) == [
        f"'{phrase}' = {expected:%Y-%m-%d %a} (in 2 days)"
    ]


@pytest.mark.parametrize(("text", "expected"), [
    ("завтра", [("завтра", date(2026, 11, 9))]),
    ("завтрак tomorrowland послезавтрашний", []),
])
def test_existing_dates_and_independent_mentions_are_unchanged(text, expected):
    assert dates.found_dates(text, TRACE_ASKED_AT, TRACE_ASKED_AT) == expected


@pytest.mark.parametrize("offset", ["9" * 5000 + " days", "600000 weeks"])
def test_unrepresentable_offset_preserves_other_dates(offset):
    """Scan secf_7e9c069caf6b365271e881b7: loose dates must not break annotation of a stored message."""
    text = f"The first session is in {offset}; the next session is tomorrow."
    assert dates.resolve(text, TRACE_ASKED_AT, TRACE_ASKED_AT) == ["'tomorrow' = 2026-11-09 Mon (tomorrow)"]
    assert dates.question_dates(text, TRACE_ASKED_AT) == ["'tomorrow' = 2026-11-09 Mon (tomorrow)"]


def test_relative_dates_at_the_calendar_boundary():
    """Scan secf_7e9c069caf6b365271e881b7: a valid count may still land outside the calendar."""
    sent = datetime(9999, 12, 30, tzinfo=TZ)
    assert dates.found_dates("in one week, in ١ day, or the day after tomorrow", sent, sent) == [("in ١ day", date.max)]


@pytest.fixture
def clock(monkeypatch):
    class Clock(datetime):
        current = datetime(2030, 6, 15, 12, 0, tzinfo=TZ)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)

    monkeypatch.setattr(core, "datetime", Clock)
    monkeypatch.setattr(core.settings, "tz", TZ)
    return Clock


@pytest.mark.parametrize(("asked_at", "expected", "asynchronous"), [
    (TRACE_ASKED_AT, "'после завтра' = 2026-11-10 Tue (in 2 days)", False),
])
def test_hint_uses_trusted_question_time_across_model_calls(clock, asked_at, expected, asynchronous):
    previous = HumanMessage("завтра", id="previous")
    question = HumanMessage(TRACE_QUESTION, id="question")
    followup = AIMessage("checking")
    messages = [previous, AIMessage("old answer"), question, followup]
    request: ModelRequest[Any] = ModelRequest(
        model=FakeListChatModel(responses=["unused"]), messages=messages,
        state={"messages": messages}, runtime=Runtime(context=AgentContext(asked_at=asked_at)),
    )
    middleware = core.QuestionNoteMiddleware()
    seen: list[ModelRequest[Any]] = []
    response = ModelResponse(result=[AIMessage("unused")])

    def receive(request):
        seen.append(request)
        return response

    async def areceive(request):
        return receive(request)

    results = []
    for live_time in (datetime(2030, 6, 15, 23, 59, tzinfo=TZ), datetime(2030, 6, 16, 0, 1, tzinfo=TZ)):
        clock.current = live_time
        if asynchronous:
            assert asyncio.run(middleware.awrap_model_call(request, areceive)) is response
        else:
            assert middleware.wrap_model_call(request, receive) is response
        result = seen[-1]
        results.append(result.messages[-2].content)
        assert result.messages[-2].id == question.id
        assert result.messages[:2] == messages[:2]
        assert result.messages[-1] is followup
        assert question.content == TRACE_QUESTION
        assert request.messages == messages
        assert request.state["messages"] == messages
    note = f"Dates in this message, worked out (use them, not your own arithmetic): {expected}."
    assert results == [f"{TRACE_QUESTION}\n\n[{note}]"] * 2


def test_hint_without_context_falls_back_to_local_clock(clock):
    request: ModelRequest[Any] = ModelRequest(
        model=FakeListChatModel(responses=["unused"]), messages=[HumanMessage("tomorrow")],
        runtime=None,
    )
    result = core.QuestionNoteMiddleware()._with_hint(request)
    assert "'tomorrow' = 2030-06-16 Sun (tomorrow)" in result.messages[0].content


def test_no_date_or_reminder_leaves_request_untouched(clock):
    request: ModelRequest[Any] = ModelRequest(
        model=FakeListChatModel(responses=["unused"]), messages=[HumanMessage("предложи мне тренировки")],
        runtime=Runtime(context=AgentContext(asked_at=TRACE_ASKED_AT)),
    )
    assert core.QuestionNoteMiddleware()._with_hint(request) is request
