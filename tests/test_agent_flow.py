"""What RunGuardMiddleware does and does not do, without a model (DeepEval).

It never picks tools for the model (an earlier version added a search_userbot_chats call itself: the model answered, that answer
was thrown away and the run asked again, and the Telegram draft showed it). It only keeps a run from ending badly: a repeated
call is not executed again, a tool call written as text is repaired, an InNoHassle operation called by its own name goes through call_api_tool, the last model call has no tools and must answer.
"""

import asyncio
import types
from types import SimpleNamespace

import httpx
import openai
import pytest
from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from catix.agent import core
from catix.agent.core import RunGuardMiddleware

SEARCH = {"name": "search", "args": {"queries": ["мидтерм итп"]}, "id": "call-1", "type": "tool_call"}
TOOLS = [types.SimpleNamespace(name="search"), types.SimpleNamespace(name="read_chats")]
# The reply of trace 69e6400b2e1438f664f53aab07c23947 ("Привет! Кто я?", `<tool_call>` banned): the user got it.
BROKEN_MARKUP = (
    "\n\nTo retrieve your profile information, I need to call the appropriate tool to fetch your account data.\n\n"
    "Let me get your profile details:\n\n<call_api_tool>\n<parameter=name>\naccount_get_my_profile\n</parameter>\n"
    "<parameter=arguments>\n{}\n</parameter>\n</function>\n</tool_call>"
)


@pytest.fixture(autouse=True)
def no_model_server(monkeypatch):
    """No /tokenize asked: no logit bias, unless a test gives the token."""
    monkeypatch.setattr(core, "tool_call_token", lambda: None)


class Req:
    """A ModelRequest with the few things the guard reads, and `override` like the real one."""

    def __init__(self, ai_messages: int, system="base prompt"):
        self.messages = [HumanMessage("вопрос"), *[AIMessage(content="", tool_calls=[SEARCH]) for _ in range(ai_messages)]]
        self.tools, self.system_message, self.tool_choice = TOOLS, types.SimpleNamespace(text=system), None
        self.model_settings, self.state = {}, {}

    def override(self, **changes):
        clone = Req(0)
        clone.__dict__.update(self.__dict__ | changes)
        return clone


def test_the_guard_does_not_add_tool_calls_the_model_did_not_make():
    guard = RunGuardMiddleware()
    response = ModelResponse(result=[AIMessage(content="", tool_calls=[SEARCH])])
    seen = []
    result = guard.wrap_model_call(Req(1), lambda request: seen.append(request) or response)
    assert [c["name"] for c in result.result[-1].tool_calls] == ["search"]  # only the model's own call
    assert seen[0].tools == TOOLS  # the request went on untouched


def test_an_empty_reply_is_asked_again_once_and_a_second_one_is_a_failure():
    """The model ended its thinking with neither text nor a tool call ('создай из этого изображения черновик события'):
    the user got 'Не получилось сформулировать ответ.' Now it is asked once more; the retry that answers is used."""
    seen = []

    def empty_then(reply):
        replies = iter([AIMessage(content=""), reply])
        return lambda request: seen.append(request) or ModelResponse(result=[next(replies)])

    good = AIMessage(content="", tool_calls=[SEARCH])
    result = RunGuardMiddleware().wrap_model_call(Req(0), empty_then(good))
    assert result.result[-1] is good and len(seen) == 2
    assert seen[1].messages[-1].content == core.EMPTY_HINT and seen[1].messages[:-1] == seen[0].messages  # no empty message echoed back

    both_empty = lambda request: ModelResponse(result=[AIMessage(content="  ")])  # noqa: E731
    failed = RunGuardMiddleware().wrap_model_call(Req(0), both_empty)
    assert failed.result[-1].content == core.TOOL_FAILURE_ANSWER


def test_after_two_empty_searches_in_a_row_the_next_call_is_the_report():
    """The agent reworded an empty search four times ('как получить права администратора на компьютер'): one
    rewording is allowed, then it reports. Two searches side by side in one call are one try; one that found something
    starts the count again."""
    import json

    def turn(n: int, *totals: int) -> list:
        calls = [{"name": "search", "args": {"queries": [f"q{n}{i}"]}, "id": f"s{n}{i}", "type": "tool_call"} for i in range(len(totals))]
        return [AIMessage(content="", tool_calls=calls), *(ToolMessage(content=json.dumps({"total": t, "docs": {"total": t, "pieces": []}}), tool_call_id=c["id"], name="search")
                                                           for c, t in zip(calls, totals))]

    guard = RunGuardMiddleware({"search"})
    req = Req(0)
    req.messages = [HumanMessage("права администратора"), *turn(1, 0, 0)]
    assert guard._final(req).tool_choice is None  # one empty try (two searches side by side): one rewording may follow
    req.messages += turn(2, 0)
    assert guard._final(req).tool_choice == "none"
    req.messages = [HumanMessage("права администратора"), *turn(1, 0), *turn(2, 3), *turn(3, 0)]
    assert guard._final(req).tool_choice is None  # (the second found something: the empty ones are not in a row)


def test_a_chat_search_with_nothing_about_the_question_it_had_not_found_before_is_empty():
    """On 'какие требования к компьютеру и камере на дистанционном экзамене' every chat search found 3 to 6 messages (midterm
    notices, arrival in Russia) and the agent searched 5 rounds; on 'сколько нужно заниматься физкультурой' it found the
    one post on physical education again and again. The refs of the messages about the question go with the result as its
    artifact, which the model does not see."""
    import json

    def turn(n: int, relevant: list | None) -> list:
        call = {"name": "search", "args": {"queries": [f"q{n}"]}, "id": f"s{n}", "type": "tool_call"}
        result = ToolMessage(content=json.dumps({"total": 4, "chat": {"total": 4, "messages": [{}] * 4}}), tool_call_id=f"s{n}", name="search",
                             artifact=None if relevant is None else {"relevant": relevant})
        return [AIMessage(content="", tool_calls=[call]), result]

    guard = RunGuardMiddleware({"search"})
    req = Req(0)
    req.messages = [HumanMessage("требования к камере"), *turn(1, []), *turn(2, [])]
    assert guard._final(req).tool_choice == "none"
    req.messages = [HumanMessage("требования к камере"), *turn(1, []), *turn(2, ["m1"])]
    assert guard._final(req).tool_choice is None  # (one is about the question)
    req.messages = [HumanMessage("физкультура"), *turn(1, ["m1"]), *turn(2, ["m1"]), *turn(3, ["m1"])]
    assert guard._final(req).tool_choice == "none"  # (the same post, found again twice)
    req.messages = [HumanMessage("физкультура"), *turn(1, ["m1"]), *turn(2, ["m1"]), *turn(3, ["m1", "m5"])]
    assert guard._final(req).tool_choice is None
    req.messages = [HumanMessage("требования к камере"), *turn(1, None), *turn(2, None)]
    assert guard._final(req).tool_choice is None  # (not scored: the reranker was down)



def test_markup_on_a_call_without_tools_is_asked_again_with_why_it_was_not_made():
    """Forced to report, the docs helper wrote a third read as text; asked the same again it wrote the same (the server's
    cache), and the report was TOOL_FAILURE_ANSWER. Its markup and the reason go after the conversation, the start stays."""
    markup = AIMessage(content=BROKEN_MARKUP)
    report = AIMessage(content="Мидтерм в среду [m1].")
    seen = []
    before = Req(core.settings.agent_max_model_calls - 1)
    result = RunGuardMiddleware().wrap_model_call(before, lambda request: seen.append(request) or ModelResponse(result=[markup if len(seen) == 1 else report]))
    assert result.result[-1] is report
    assert seen[1].messages[: len(seen[0].messages)] == seen[0].messages and seen[1].tool_choice == "none"
    assert seen[1].messages[-2].content == markup.content

    both_broken = lambda request: ModelResponse(result=[AIMessage(content=BROKEN_MARKUP)])  # noqa: E731
    failed = RunGuardMiddleware().wrap_model_call(Req(core.settings.agent_max_model_calls - 1), both_broken)
    assert failed.result[-1].content == core.TOOL_FAILURE_ANSWER


def test_after_a_call_that_only_repeated_earlier_ones_the_next_is_the_report():
    """The agent repeated its one search four times, each refused ('что писали в чатах про физкультуру для
    первокурсников?'): it had nothing new to look for. A call with one new search among the repeats goes on."""
    import json

    first, again, other = {**SEARCH, "id": "a"}, {**SEARCH, "id": "b"}, {**SEARCH, "args": {"queries": ["спорт"]}, "id": "c"}
    refused = ToolMessage(content=json.dumps({"error": core.DUPLICATE_HINT}), name="search", tool_call_id="b")
    guard = RunGuardMiddleware({"search"})
    req = Req(0)
    req.messages = [HumanMessage("физкультура"), AIMessage(content="", tool_calls=[first]), ToolMessage(content='{"total": 3}', name="search", tool_call_id="a")]
    assert guard._final(req).tool_choice is None
    req.messages += [AIMessage(content="", tool_calls=[again]), refused]
    assert guard._final(req).tool_choice == "none"
    req.messages[-2:] = [AIMessage(content="", tool_calls=[again, other]), refused, ToolMessage(content='{"total": 2}', name="search", tool_call_id="c")]
    assert guard._final(req).tool_choice is None


def test_a_repeated_tool_call_is_not_executed_again():
    first = {**SEARCH, "id": "a"}
    again = {**SEARCH, "id": "b"}
    messages = [HumanMessage("q"), AIMessage(content="", tool_calls=[first]), ToolMessage(content="{}", name="search", tool_call_id="a"), AIMessage(content="", tool_calls=[again])]
    guard = RunGuardMiddleware()
    state = {"messages": messages}
    assert guard._duplicate(types.SimpleNamespace(tool_call=first, state=state)) is None  # the first one runs
    hint = guard._duplicate(types.SimpleNamespace(tool_call=again, state=state))
    assert hint is not None and hint.content


def test_a_tool_call_written_as_text_is_repaired_or_never_shown():
    markup = AIMessage(content='<tool_call>\n<function=search>\n<parameter=queries>["мидтерм итп"]</parameter>\n</function>\n</tool_call>')  # Qwen's format
    guard = RunGuardMiddleware()
    repaired, ok = guard._check(ModelResponse(result=[markup]), allow_calls=True)
    assert ok and guard._last(repaired).tool_calls[0]["name"] == "search"
    _, ok = guard._check(ModelResponse(result=[markup]), allow_calls=False)  # no tools left: it cannot become a call
    assert not ok


def _routed(*calls, tools=("search", "call_api_tool")):
    guard = RunGuardMiddleware(set(tools))
    response, ok = guard._check(ModelResponse(result=[AIMessage(content="", tool_calls=list(calls))]), allow_calls=True)
    assert ok
    return guard._last(response).tool_calls


def _call(name, args, ident="c1"):
    return {"name": name, "args": args, "id": ident, "type": "tool_call"}


def test_an_operation_called_by_its_own_name_goes_through_call_api_tool():
    args = {"date_from": "2026-12-02", "date_to": "2026-12-02", "services": "[\"sport\"]"}  # trace 3671f1b9a148430619fddc8ab25b8211
    [call] = _routed(_call("account_get_my_schedule", args))
    assert call["id"] == "c1" and call["name"] == "call_api_tool"
    assert call["args"] == {"name": "account_get_my_schedule", "arguments": {**args, "services": ["sport"]}}
    [booking] = _routed(_call("rooms_book_room", {"room_id": "r"}))
    from catix.agent import api_tools
    assert api_tools._needs_approval(SimpleNamespace(tool_call=booking, runtime=None)) is True  # a routed write still needs approval


VLLM = (
    "This model's maximum context length is 32768 tokens. However, you requested 8192 output tokens and your prompt contains "
    "at least 24577 input tokens, for a total of at least 32769 tokens. Please reduce the length of the input prompt or the "
    "number of requested output tokens. (parameter=input_tokens, value=24577)"
)
FULL = "This model's maximum context length is 32768 tokens. However, your request has 31000 input tokens."
ANSWER = ModelResponse(result=[AIMessage("ответ [m1]")])


def _overflow(message: str, body: dict | None = None) -> openai.BadRequestError:
    response = httpx.Response(400, request=httpx.Request("POST", "http://llm/v1/chat/completions"))
    return openai.BadRequestError(
        f"Error code: 400 - {{'error': {{'message': {message!r}}}}}", response=response, body=body or {"message": message}
    )


def _run(request, *outcomes):
    seen, queue = [], iter(outcomes)

    def handler(req):
        seen.append(req)
        outcome = next(queue)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    try:
        return core.ContextOverflowMiddleware().wrap_model_call(request, handler), seen
    except openai.BadRequestError:
        return None, seen


def _with_results():
    request = Req(1)
    request.messages += [
        ToolMessage("x" * 40000, tool_call_id="call-1", name="search"),
        ToolMessage("y" * 100, tool_call_id="call-2", name="search"),
    ]
    return request


def test_without_room_the_largest_tool_results_are_cut_and_the_model_must_answer():
    request = _with_results()
    response, seen = _run(request, _overflow(FULL), ANSWER)
    assert response is ANSWER
    retry = seen[1]
    assert retry.tool_choice == "none"
    assert retry.messages[-1].content == core.FINAL_HINT
    assert retry.messages[0].content == "вопрос"
    big, small = retry.messages[2], retry.messages[3]
    assert big.content.endswith(core.CUT_RESULT) and len(big.content) < 40000
    assert small.content == "y" * 100
    assert request.messages[2].content == "x" * 40000  # the stored request is untouched


def test_earlier_conversation_is_left_out_up_to_the_current_question():
    messages = [
        HumanMessage("старый вопрос", id="q1"),
        AIMessage("a" * 20000),
        HumanMessage("вопрос", id="q2"),
        AIMessage(content="", tool_calls=[SEARCH]),
        ToolMessage("x" * 50, tool_call_id="call-1", name="search"),
    ]
    request = Req(0)
    request.messages, request.state = list(messages), {"messages": messages}
    response, seen = _run(request, _overflow(FULL), ANSWER)
    assert response is ANSWER
    retry = seen[1]
    assert retry.messages[0].id == "q2"
    assert retry.messages[1:3] == messages[3:]
    assert retry.messages[-1].content == core.FINAL_HINT


def test_a_second_overflow_cuts_further():
    response, seen = _run(_with_results(), _overflow(VLLM), _overflow(FULL), ANSWER)
    assert response is ANSWER and len(seen) == 3
    assert seen[1].messages == seen[0].messages and 0 < seen[1].model_settings["max_tokens"] <= 32768 - 24577
    assert seen[2].tool_choice == "none" and core.CUT_RESULT in seen[2].messages[2].content


def _vllm_server(prompt: int, window: int = 32768):
    """vLLM with a prompt of `prompt` tokens: past its window it names only a lower bound, window - max_tokens + 1."""
    seen = []

    def handler(req):
        seen.append(req)
        asked = req.model_settings["max_tokens"]
        if prompt + asked <= window:
            return ANSWER
        raise _overflow(
            f"This model's maximum context length is {window} tokens. However, you requested {asked} output tokens and your "
            f"prompt contains at least {window - asked + 1} input tokens, for a total of at least {window + 1} tokens."
        )

    return handler, seen


def test_overflow_retries_go_on_until_the_answer_fits():
    """Production: 'you requested 8062 output tokens and your prompt contains at least 24707 input tokens' gave up after 3 attempts."""
    request = _with_results()
    request.model_settings = {"max_tokens": 8192}
    handler, seen = _vllm_server(25000)
    response = core.ContextOverflowMiddleware().wrap_model_call(request, handler)
    assert response is ANSWER and len(seen) > 3
    assert seen[-1].model_settings["max_tokens"] + 25000 <= 32768
    assert seen[-1].tool_choice != "none" and seen[-1].messages == request.messages


def test_overflow_that_cutting_cannot_fix_is_raised_in_the_end():
    seen = []

    async def handler(req):
        seen.append(req)
        raise _overflow(VLLM)

    with pytest.raises(openai.BadRequestError):
        asyncio.run(core.ContextOverflowMiddleware().awrap_model_call(_with_results(), handler))
    assert len(seen) > 3 and seen[-1].tool_choice == "none"
    uncut = [r.model_settings.get("max_tokens") for r in seen[1:] if r.tool_choice != "none"]
    assert uncut == sorted(set(uncut), reverse=True)


@pytest.mark.parametrize("error", [_overflow(FULL)])
def test_what_cannot_be_fixed_by_cutting_is_raised(error):
    response, seen = _run(Req(0), error)
    assert response is None and len(seen) == 1
