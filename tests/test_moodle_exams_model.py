"""Bounded real-model routing probe: an exam question reads get_my_moodle(what="exams"). Synthetic data, no writes."""

from datetime import datetime

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_openai import ChatOpenAI

from catix import moodle_sync
from catix.agent import core
from catix.agent.tools import AgentContext
from catix.settings import settings

COURSE = "[F26] Analytical Geometry and Linear Algebra I / Аналитическая геометрия и линейная алгебра I"


@pytest.mark.model
def test_real_model_reads_exams_from_moodle(monkeypatch):
    monkeypatch.setattr(core.store, "visible_chats", lambda *a: [])
    monkeypatch.setattr(core, "tool_call_token", lambda: None)
    monkeypatch.setattr(core, "TOOLS", [tool for tool in core.TOOLS if tool.name in {"search", "get_my_moodle", "get_academic_calendar", "read_chats"}])
    monkeypatch.setattr(settings, "agent_max_model_calls", 4)
    monkeypatch.setattr(moodle_sync, "scopes", lambda *a: [moodle_sync.Scope("synthetic-moodle", 3674, True)])
    monkeypatch.setattr(moodle_sync, "matching_course_ids", lambda *a: [3674])
    monkeypatch.setattr(moodle_sync, "exams", lambda *a: [{
        "kind": "section", "course": COURSE, "shared": False, "title": "Week 15: Final exam (Thursday, December, 10)",
        "text": "**Date**: 10.12.2026\n\n**Time**: **14:30**\n\n**Place**: **108** & **107**",
        "url": "https://moodle.innopolis.university/course/view.php?id=3674#section-15",
    }])
    model = ChatOpenAI(base_url=str(settings.llm_route), api_key="not-needed", model=settings.llm_model,
                       max_tokens=1000, temperature=0, timeout=60, max_retries=0,
                       extra_body={"chat_template_kwargs": {"enable_thinking": False}})
    graph = core.build_agent(model, guardrail=False)
    context = AgentContext(innohassle_id="synthetic-moodle", asked_at=datetime.fromisoformat("2026-12-04T10:00:00+03:00"))
    result = graph.invoke({"messages": [HumanMessage("Когда финальный экзамен по аналитической геометрии?")]},
                          {"configurable": {"thread_id": "moodle-exams-model"}}, context=context)
    calls = [call for m in result["messages"] if isinstance(m, AIMessage) for call in m.tool_calls]
    answer = core.final_answer(result["messages"], {}).answer
    print({"calls": calls, "answer": answer})
    assert any(c["name"] == "get_my_moodle" and c["args"].get("what") == "exams" for c in calls)
    assert "14:30" in answer
    assert "108" in answer
