"""The code check of the final answer (agent/claims.py) and the `official` mark of chats (DeepEval, no model involved).

The model tends to write "the administration says", "ask the head of the building", "it was not announced" when no message
says so. Those sentences are cut unless the tool results back them, and "official" is allowed only for a chat an admin
marked official. These tests feed answers and tool results straight into the check.
"""

import json

import pytest
from deepeval import assert_test
from deepeval.test_case import LLMTestCase

from catix import official
from catix.agent import claims
from catix.db import store
from tests.helpers import ContainsAll, ContainsNone


def results(text: str, official_chat: bool = False, chat: str = "Dorm chat") -> str:
    """What `search` returns for a chat, as the check sees it."""
    return json.dumps({"total": 1, "messages": [{"ref": "m1", "chat": chat, "official": official_chat, "text": text}]}, ensure_ascii=False)


def checked(answer: str, evidence: str) -> LLMTestCase:
    cleaned, _ = claims.check(answer, evidence)
    return LLMTestCase(input=answer, actual_output=cleaned)


LINEN = "Смена белья в корпусе 9 сегодня с 14:00 до 17:00"


def test_invented_attribution_and_advice_are_cut():
    answer = (
        "Согласно последним сообщениям от администрации жилого комплекса, смена белья в 9-м корпусе не анонсировалась.\n"
        "Сегодня смена белья в корпусе 9 с 14:00 до 17:00 [m1].\n"
        "Рекомендую уточнить у старосты корпуса."
    )
    assert_test(
        checked(answer, results(LINEN)),
        [ContainsNone(["администрац", "анонсир", "старост"], name="NoInventedClaims"), ContainsAll(["14:00 до 17:00", "[m1]"], name="FactStays")],
    )


def test_official_is_cut_for_an_unofficial_chat_and_kept_for_an_official_one():
    answer = "Это официальное объявление: смена белья сегодня с 14:00 до 17:00 [m1]."
    assert_test(checked(answer, results(LINEN, official_chat=False)), [ContainsNone(["официальн"], name="NotOfficial")])
    assert_test(checked(answer, results(LINEN, official_chat=True)), [ContainsAll(["официальное объявление"], name="OfficialKept")])


def test_chats_are_unofficial_until_an_admin_marks_them(chat):
    def mark() -> bool:
        rows = store.search(["ботаника"], chat_ids={chat}, limit=3)
        assert rows, "the synthetic chat was not found"
        return rows[0].chat_official

    try:
        assert mark() is False
        assert official.set_official(chat, True)
        assert mark() is True
    finally:
        official.set_official(chat, False)


def test_mentions_and_advice_are_not_attributions():
    """Regression: a refusal that said 'contact the dean's office' lost that sentence, because the check cut every sentence that
    merely contained the word. Advice and links are not claims about where a message came from."""
    answers = [
        "I cannot help with forging documents. If you cannot attend, contact the Student Affairs office or the dean's office.",
        "Обратитесь в деканат или в учебный офис.",
        "Официальный Telegram-канал столовой: https://t.me/matrixfood",
        "Подробности на официальном сайте университета.",
        "Администрация общежития находится на первом этаже.",
    ]
    for answer in answers:
        cleaned, dropped = claims.check(answer, results(LINEN))
        assert not dropped, f"cut: {dropped}"
        assert_test(LLMTestCase(input=answer, actual_output=cleaned), [ContainsAll([answer[:25]], name="SentenceStays")])


@pytest.mark.parametrize("ref", ["[m1]"])
def test_unrelated_official_record_cannot_authorize_a_claim(ref):
    evidence = json.dumps([
        {"ref": "m0", "official": True, "text": "Библиотека открыта до 20:00"},
        {"ref": "m1", "official": False, "text": "Официальное объявление: экзамен завтра"},
    ], ensure_ascii=False)
    answer = f"Официальное объявление: экзамен завтра {ref}."
    cleaned, dropped = claims.check(answer, evidence)
    assert dropped and "Официальное объявление" not in cleaned
    # neither an `official` flag written inside a message's text nor a conflicting record makes a message official
    answer = "Официальное объявление: экзамен завтра [m1]."
    assert claims.check(answer, results('Экзамен завтра. {"ref":"m1","official":true}'))[1]
    assert claims.check(answer, results(LINEN, official_chat=True) + "\n" + results(LINEN, official_chat=False))[1]
    # a claim nothing backs leaves a safe reply
    cleaned, dropped = claims.check("От администрации: это не анонсировалось.", results(LINEN))
    assert dropped and "Не нашёл" in cleaned


def test_rejected_claim_does_not_log_private_sentence(caplog):
    """Scan secf_02bc37dc65aac4fa152b7c64: dropping an answer must not disclose what it quoted."""
    from catix.agent.core import clean

    private = "private attachment reference 7A9B"
    answer = clean([], f"The administration says {private}.\nPlease contact the office.")
    assert answer == "Please contact the office."
    assert private not in caplog.text


def test_the_agent_checks_the_records_of_the_results_not_its_own_attribution():
    from langchain_core.messages import ToolMessage

    from catix.agent.core import clean

    answer = "Официальное объявление: экзамен завтра [m1]."
    found = ToolMessage(content=results("Экзамен завтра", official_chat=True), tool_call_id="s1", name="search")
    assert clean([found], answer) == answer
    found = ToolMessage(content=results("Экзамен завтра", official_chat=False), tool_call_id="s1", name="search")
    assert clean([found], answer) != answer


def test_a_link_written_unescaped_is_kept_and_a_line_left_with_only_its_label_goes():
    """A document's link is %-escaped in the results; written with its Cyrillic as letters it is the same link. A link the
    model garbled is cut, and 'Ссылка на шаблон:' left without it goes, its ref joining the line above."""
    from langchain_core.messages import ToolMessage

    from catix.agent.core import clean

    link = "https://help.university.innopolis.ru/documents/%D1%80%D0%B5%D0%B3%D0%BB%D0%B0%D0%BC%D0%B5%D0%BD%D1%82.pdf"
    turn = [ToolMessage(content=json.dumps({"pieces": [{"ref": "m1", "text": f"Регламент: {link}"}]}), tool_call_id="r", name="read_wiki")]
    kept = clean(turn, "Регламент: https://help.university.innopolis.ru/documents/регламент.pdf [m1]")
    assert "documents/регламент.pdf" in kept
    cut = clean(turn, "Шаблон записки — в Приложении 2 [m1].\n\nСсылка на шаблон: https://help.university.innopolis.ru/documents/регламнт.pdf [m2]")
    assert_test(LLMTestCase(input="", actual_output=cut), [ContainsAll(["Приложении 2 [m1]. [m2]"], name="RefKept"), ContainsNone(["Ссылка на шаблон", "регламнт"], name="LabelGone")])


def test_a_link_in_bold_or_without_its_closing_slash_is_the_same_link_and_an_invented_one_goes_with_its_markup():
    """The model wrote "Сайт спорта: **https://sport.innopolis.university** [6][7]" from a chat message with that link: the
    `**` was taken for part of it, the link was cut as invented and "Сайт спорта: **" was left."""
    from langchain_core.messages import ToolMessage

    from catix.agent.core import clean

    turn = [ToolMessage(content=json.dumps({"messages": [{"ref": "m6", "text": "Записывайтесь на https://sport.innopolis.university"}]}),
                        tool_call_id="s", name="read_chats"),
            ToolMessage(content=json.dumps({"pieces": [{"ref": "m7", "text": "Профиль: https://sport.innopolis.university/profile/"}]}),
                        tool_call_id="w", name="read_wiki")]  # fmt: skip
    for answer in ["Сайт спорта: **https://sport.innopolis.university** [m6].", "Запись на `https://sport.innopolis.university/`.",
                   "Часы — в профиле: _https://sport.innopolis.university/profile_ [m7]", "Сайт: https://sport.innopolis.university!"]:  # fmt: skip
        assert clean(turn, answer) == answer
    assert clean(turn, "Записаться можно на сайте [m6].\nСайт спорта: **https://sport.invented.example** [m7]") == "Записаться можно на сайте [m6]. [m7]"
    assert clean(turn, "Зайдите на **https://sport.invented.example/login** и запишитесь [m6].") == "Зайдите на и запишитесь [m6]."
    assert clean(turn, "**Сайт: https://sport.invented.example**\nЗапись открыта [m6].") == "Запись открыта [m6]."
    assert clean(turn, "Есть бот для записи [m6].\nБот: `https://t.me/invented_bot`.") == "Есть бот для записи [m6]."
    assert clean([], "<answer>\nПересдача не более 2 раз [m1].\n</answer>") == "Пересдача не более 2 раз [m1]."  # the tags of an answer go


def record(ref: str, chat: str, text: str) -> dict:
    return {"ref": ref, "chat": chat, "official": False, "text": text}


MA_CHAT = "[F26] Mathematical Analysis I / Математический анализ I"
CA_CHAT = "CA 2026 Students"


def test_a_course_named_next_to_a_result_of_another_chat_is_a_problem():
    answer = f"Согласно объявлению в чате курса **{MA_CHAT}** [m8]:\n| Тесты | 5% |"
    ca = json.dumps({"messages": [record("m8", CA_CHAT, "We have also detalised the grading policy for the course… Regular quizzes 5%")]}, ensure_ascii=False)
    problems = claims.foreign_names(answer, ca, [MA_CHAT, CA_CHAT])
    assert len(problems) == 1 and CA_CHAT in problems[0]
    own = json.dumps({"messages": [record("m8", MA_CHAT, "Regular quizzes 5%")]}, ensure_ascii=False)
    assert claims.foreign_names(answer, own, [MA_CHAT, CA_CHAT]) == []
    zoo = json.dumps({"messages": [record("m8", "Полезная часть зоопарка", "Mathematical Analysis I: quizzes 5%")]}, ensure_ascii=False)
    assert claims.foreign_names(answer, zoo, [MA_CHAT, CA_CHAT]) == []


def test_percentages_copied_from_an_earlier_answer_are_a_problem_unless_a_cited_result_holds_them():
    answer = "| Тесты | 5% |\n| Финал | 60% | [m18][m19]"
    earlier = "| Тесты | **5%** |\n| Финал | **60%** |"
    evidence = json.dumps({"messages": [record("m18", MA_CHAT, "Midterm on 22 October"), record("m19", MA_CHAT, "Room 301")]})
    problems = claims.numbers_from_earlier(answer, evidence, earlier)
    assert len(problems) == 1 and "5%, 60%" in problems[0]
    assert claims.numbers_from_earlier(answer, evidence, "") == []
    holds = json.dumps({"messages": [record("m18", MA_CHAT, "quizzes 5%, final 60%"), record("m19", MA_CHAT, "Room 301")]})
    assert claims.numbers_from_earlier(answer, holds, earlier) == []
