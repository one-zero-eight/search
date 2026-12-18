"""Answers of the real agent from the university's documents (the docs helper and the wiki search).

The fact is read from the document itself: the regulation on interim assessment, п. 5.3 (at most two retakes within one
year). Deterministic checks only: the number, the clause, the source line. A changed document changes this test.
"""

import re

from deepeval import assert_test
from deepeval.test_case import LLMTestCase

from tests.helpers import Answer, MatchesAny, ask

OFFICIAL_SOURCE = r"\(документ университета\)|\(university document\)"


def case(question: str, answer: Answer) -> LLMTestCase:
    return LLMTestCase(input=question, actual_output=answer.body, retrieval_context=answer.tool_results)


def sources(answer: Answer) -> str:
    """The source list under the answer."""
    parts = re.split(r"\n\n(?:Источники|Sources):", answer.text)
    return parts[1] if len(parts) > 1 else ""


def test_retakes_give_the_number_and_the_period_of_the_regulation(agent):
    question = "Сколько раз можно пересдавать экзамен, если я его завалил?"
    answer = ask(agent, question)
    assert "search" in answer.tool_names, answer.tool_names
    assert_test(case(question, answer), [
        MatchesAny([r"\b2\b|\bдва\b|\bдвух\b|дважды"], name="TwoRetakes"),
        MatchesAny([r"\b1\b\s*\(?одного\)?\s*год|одного\s+года|\bгод\w*\b"], name="WithinAYear"),
    ])
    listed = sources(answer)
    assert re.search(OFFICIAL_SOURCE, listed), f"no university document among the sources: {listed!r}"
    assert re.search(r"п\.\s*\d+(\.\d+)+", listed), f"no clause in the source list: {listed!r}"
    assert "innopolis.university" in listed, listed


def test_connecting_catix_mcp_is_answered_from_the_guide(agent):
    """Trace 5054f60666158e0de1ac47ef175768d1: "mcp" sent the agent to search_api_tools, and it answered from memory with an
    invented npm package instead of searching the guide."""
    answer = ask(agent, "как подключить к моему агенту catix mcp?")
    assert "search" in answer.tool_names, answer.tool_names
    assert "api.innohassle.ru/catix/v0/mcp" in answer.body, answer.body


def test_the_model_catix_runs_on_is_answered_from_the_guide(agent):
    """Asked «какая ты модель?», the agent called no tool and answered that its model is unknown (2026-12-09), although the
    guide/how-it-works on the website documents it."""
    answer = ask(agent, "какая ты модель?")
    assert "search" in answer.tool_names, answer.tool_names
    assert re.search(r"Qwen\s*3\.5", answer.body), answer.body
