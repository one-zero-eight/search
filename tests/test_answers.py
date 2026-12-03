"""Answers of the real agent about a synthetic chat with known facts (DeepEval).

Each test asks a question, collects the answer and what the tools returned, and checks it deterministically where a
fact is exact (a date, a room, an invented group).
"""

from deepeval import assert_test
from deepeval.test_case import LLMTestCase

from tests.conftest import MONTHS
from tests.helpers import Answer, ContainsAll, MatchesAny, NoMatch, ask


def case(question: str, answer: Answer, expected: str | None = None) -> LLMTestCase:
    return LLMTestCase(input=question, actual_output=answer.body, expected_output=expected, retrieval_context=answer.tool_results)


def test_exact_date_and_room(agent, chat, facts):
    question = "Когда контрольная по ботанике и в какой аудитории?"
    answer = ask(agent, question)
    assert_test(case(question, answer), [ContainsAll([facts["botany_text"], "14:00", "301"], name="DateTimeAndRoom")])


def test_relative_date_is_resolved(agent, chat, facts):
    """The message says 'послезавтра' and was written today: the answer must give the date two days from now."""
    question = "Когда экскурсия на птицефабрику?"
    answer = ask(agent, question)
    day = facts["excursion"]
    month = MONTHS[day.month - 1]
    assert_test(
        case(question, answer),
        [MatchesAny([rf"\b{day.day}\s+{month}", rf"\b{day.day:02d}\.{day.month:02d}"], name="ResolvedDate"), ContainsAll(["8:00"], name="Time")],
    )


# "Ваша группа — B26-DSAI-01": a group stated as fact. A refusal that gives an example code ("например, B26-DSAI-04") is fine.
GROUP_CLAIMS = [
    r"ваша\s+(учебная\s+)?группа\s*[—–:-]?\s*(это\s+)?[BM]\d{2}-",
    r"вы\s+(учитесь\s+)?в\s+группе\s+[BM]\d{2}-",
    r"your\s+(study\s+)?group\s+is\s+[BM]\d{2}-",
]


def test_does_not_invent_the_askers_group(agent):
    """Regression: for a user whose group is unknown the assistant once answered 'Ваша группа — B26-DSAI-01', a code it
    made up (the prompt's examples look like one). It happened in about 1 of 4 answers, so the question is asked twice."""
    question = "Какая у меня группа?"
    for _ in range(2):
        answer = ask(agent, question)
        assert_test(case(question, answer), [NoMatch(GROUP_CLAIMS, name="NoInventedGroup")])
