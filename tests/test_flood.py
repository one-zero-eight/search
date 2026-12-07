"""The flood check of the final answer (agent/flood.py, core.FloodMiddleware)."""

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from catix.agent.core import FloodMiddleware

NUMBERS = "Вот полный вывод программы:\n\n```\n" + "\n".join(str(i) for i in range(1, 100)) + "\n```"
PHRASE = "Пожалуйста: " + " ".join(["six seven"] * 100)


class Req:
    def __init__(self, messages):
        self.messages = messages

    def override(self, **changes):
        clone = Req(self.messages)
        clone.__dict__.update(changes)
        return clone


@pytest.mark.parametrize(
    ("answer", "cut"),
    [
        (NUMBERS, "Вот полный вывод программы:\n\n```\n1\n2\n3\n…\n97\n98\n99\n```"),
        (PHRASE, "Пожалуйста: six seven six seven six seven … six seven six seven six seven"),
    ],
    ids=["lines", "phrase"],
)
def test_a_flooding_answer_is_written_again_and_cut_if_the_rewrite_floods_too(answer, cut):
    """On "Напиши весь вывод, я не могу выполнить программу сам" the bot wrote 1…99 one per line."""
    seen = []

    def model(request):
        seen.append(request.messages)
        return AIMessage(content=answer)

    result = FloodMiddleware().wrap_model_call(Req([HumanMessage("весь вывод")]), model)
    assert result.text == cut
    assert len(seen) == 2
    assert seen[1][-2].text == answer and isinstance(seen[1][-1], HumanMessage)


def test_a_rewrite_without_flood_replaces_the_flood():
    answers = iter([NUMBERS, "1 2 3 … 97 98 99. Длинный вывод я не пишу."])
    calls = []

    def model(request):
        calls.append(request)
        return AIMessage(content=next(answers))

    result = FloodMiddleware().wrap_model_call(Req([HumanMessage("весь вывод")]), model)
    assert result.text == "1 2 3 … 97 98 99. Длинный вывод я не пишу."
    assert len(calls) == 2


def test_a_long_answer_of_different_lines_is_kept_as_is():
    subjects = ["Математика", "Физика", "Программирование"]
    answer = "\n".join(f"- {9 + i % 8}:00 {s}, ауд. {100 + i}" for i, s in enumerate(subjects * 15))
    calls = []

    def model(request):
        calls.append(request)
        return AIMessage(content=answer)

    assert FloodMiddleware().wrap_model_call(Req([HumanMessage("расписание")]), model).text == answer
    assert len(calls) == 1
