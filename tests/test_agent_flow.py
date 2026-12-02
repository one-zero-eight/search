"""What RunGuardMiddleware does and does not do, without a model (DeepEval).

It never picks tools for the model (an earlier version added a search_userbot_chats call itself: the model answered, that answer
was thrown away and the run asked again, and the Telegram draft showed it). It only keeps a run from ending badly: a repeated
call is not executed again, a tool call written as text is repaired, an InNoHassle operation called by its own name goes through call_api_tool, the last model call has no tools and must answer.
"""

import types
from types import SimpleNamespace

import httpx
import openai
import pytest
from deepeval import assert_test
from deepeval.test_case import LLMTestCase
from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from catix.agent import core
from catix.agent.core import RunGuardMiddleware
from tests.helpers import ContainsAll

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
    assert not hasattr(guard, "_userbot_alongside") and not hasattr(guard, "_userbot_call")
    response = ModelResponse(result=[AIMessage(content="", tool_calls=[SEARCH])])
    seen = []
    result = guard.wrap_model_call(Req(1), lambda request: seen.append(request) or response)
    assert [c["name"] for c in result.result[-1].tool_calls] == ["search"]  # only the model's own call
    assert seen[0].tools == TOOLS  # the request went on untouched


def test_a_final_answer_is_not_followed_by_a_forced_search():
    answer = AIMessage(content="Мидтерм в среду [m1].")
    result = RunGuardMiddleware().wrap_model_call(Req(1), lambda request: ModelResponse(result=[answer]))
    assert result.result[-1] is answer and not answer.tool_calls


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


def test_the_last_call_may_not_call_tools_and_has_an_order_to_answer():
    """The tools and the system prompt stay as they were (the start of the request is the model server's cache): the
    call only forbids tool calls and adds the order after the conversation."""
    guard = RunGuardMiddleware()
    early = guard._final(Req(1))
    assert early.tools == TOOLS and early.system_message.text == "base prompt" and early.tool_choice is None
    before = Req(core.settings.agent_max_model_calls - 1)
    last = guard._final(before)
    assert last.tools == TOOLS and last.system_message.text == "base prompt" and last.tool_choice == "none"
    assert last.messages[:-1] == before.messages
    assert_test(LLMTestCase(input="", actual_output=str(last.messages[-1].content)), [ContainsAll(["You have used your tool budget"], name="OrderToAnswer")])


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



@pytest.mark.parametrize(
    "markup",
    [
        "<tool_call>\n<function=search>\n<parameter=queries>[\"мидтерм итп\"]</parameter>\n</function>\n</tool_call>",
        BROKEN_MARKUP,
    ],
)
def test_markup_on_a_call_without_tools_is_asked_again_with_why_it_was_not_made(markup):
    """Forced to report, the docs helper wrote a third read as text; asked the same again it wrote the same (the server's
    cache), and the report was TOOL_FAILURE_ANSWER. Its markup and the reason go after the conversation, the start stays."""
    markup = AIMessage(content=markup)
    report = AIMessage(content="Мидтерм в среду [m1].")
    seen = []
    before = Req(core.settings.agent_max_model_calls - 1)
    result = RunGuardMiddleware().wrap_model_call(before, lambda request: seen.append(request) or ModelResponse(result=[markup if len(seen) == 1 else report]))
    assert result.result[-1] is report
    assert seen[1].messages[: len(seen[0].messages)] == seen[0].messages and seen[1].tool_choice == "none"
    assert seen[1].messages[-2].content == markup.content
    assert_test(LLMTestCase(input="", actual_output=str(seen[1].messages[-1].content)), [ContainsAll(["was not made"], name="WhyNotMade")])

    both_broken = lambda request: ModelResponse(result=[AIMessage(content=BROKEN_MARKUP)])  # noqa: E731
    failed = RunGuardMiddleware().wrap_model_call(Req(core.settings.agent_max_model_calls - 1), both_broken)
    assert failed.result[-1].content == core.TOOL_FAILURE_ANSWER


def test_a_call_that_may_not_call_tools_may_not_start_the_markup_either(monkeypatch):
    """Sage in NVFP4 wrote a read as text when forced to report, asked again too: `<tool_call>` gets a logit bias of -100 on
    such a call, and only there (a bias is a sampling setting, the server's cache stays)."""
    monkeypatch.setattr(core, "tool_call_token", lambda: 248058)
    seen = []
    model = lambda request: seen.append(request) or ModelResponse(result=[AIMessage(content="Мидтерм в среду [m1].")])  # noqa: E731
    RunGuardMiddleware().wrap_model_call(Req(core.settings.agent_max_model_calls - 1), model)
    RunGuardMiddleware().wrap_model_call(Req(1), model)
    assert seen[0].tool_choice == "none" and seen[0].model_settings == {"logit_bias": {"248058": -100}}
    assert seen[1].tool_choice is None and seen[1].model_settings == {}


def test_a_call_carries_the_priority_of_its_question_with_the_models_extra_body(monkeypatch):
    """With LLM_PRIORITY the model call gets the priority of the question it belongs to (agent/questions.py), and the
    model's own extra_body (enable_thinking) is kept: a call's extra_body replaces the model's. Off, or outside a question,
    nothing is added (vLLM without priority scheduling may refuse one)."""
    from catix.agent import questions
    from catix.agent.core import PriorityMiddleware

    seen = []
    model = lambda request: seen.append(request) or ModelResponse(result=[AIMessage(content="ok")])  # noqa: E731
    request = Req(0)
    request.model = types.SimpleNamespace(extra_body={"chat_template_kwargs": {"enable_thinking": False}})
    request.model_settings = {"logit_bias": {"1": -100}}
    monkeypatch.setattr(core.settings, "llm_priority", True)
    PriorityMiddleware().wrap_model_call(request, model)  # outside a question
    token = questions.PRIORITY.set(-5)
    try:
        PriorityMiddleware().wrap_model_call(request, model)
        monkeypatch.setattr(core.settings, "llm_priority", False)
        PriorityMiddleware().wrap_model_call(request, model)
    finally:
        questions.PRIORITY.reset(token)
    assert seen[0].model_settings == seen[2].model_settings == {"logit_bias": {"1": -100}}
    assert seen[1].model_settings == {"logit_bias": {"1": -100}, "extra_body": {"chat_template_kwargs": {"enable_thinking": False}, "priority": -5}}


def test_the_markup_token_is_asked_of_the_server_once_and_another_model_gets_no_ban(monkeypatch):
    monkeypatch.undo()
    asked = []

    def post(url, json, timeout):
        asked.append(url)
        return types.SimpleNamespace(json=lambda: {"tokens": tokens})

    monkeypatch.setattr(core.httpx, "post", post)
    for tokens, expected in (([248058], 248058), ([27, 14172, 28541, 29], None)):
        monkeypatch.setattr(core, "_tool_call_token", [])
        assert core.tool_call_token() == expected and core.tool_call_token() == expected
    assert asked == [str(core.settings.llm_route).removesuffix("/").removesuffix("/v1") + "/tokenize"] * 2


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
    assert_test(LLMTestCase(input="", actual_output=str(hint.content)), [ContainsAll(["already made"], name="DuplicateHint")])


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


def test_arguments_the_model_wrapped_itself_are_unwrapped():
    [call] = _routed(_call("sport_get_my_sport", {"arguments": "{}"}))
    assert call["args"] == {"name": "sport_get_my_sport", "arguments": {}}


def test_only_known_operations_called_while_call_api_tool_exists_are_routed():
    message = AIMessage(content="", tool_calls=[_call("get_my_schedule", {})])
    guard = RunGuardMiddleware({"search", "call_api_tool"})
    response, _ = guard._check(ModelResponse(result=[message]), allow_calls=True)
    assert guard._last(response) is message
    [call] = _routed(_call("maps_find_room", {"query": "x"}), tools=("search",))
    assert call["name"] == "maps_find_room"
    first, second = _routed(SEARCH, _call("maps_find_room", {"query": "x"}, "c2"))
    assert first == SEARCH and second["name"] == "call_api_tool" and second["id"] == "c2"


def test_an_operation_written_as_text_is_routed_too():
    markup = AIMessage(content="<tool_call>\n<function=maps_find_room>\n<parameter=query>\nswimming pool\n</parameter>\n</function>\n</tool_call>")
    guard = RunGuardMiddleware({"search", "call_api_tool"})
    response, ok = guard._check(ModelResponse(result=[markup]), allow_calls=True)
    assert ok
    [call] = guard._last(response).tool_calls
    assert call["name"] == "call_api_tool" and call["args"] == {"name": "maps_find_room", "arguments": {"query": "swimming pool"}}


def test_a_routed_write_still_needs_approval():
    from catix.agent import api_tools

    [call] = _routed(_call("rooms_book_room", {"room_id": "r"}))
    assert api_tools._needs_approval(SimpleNamespace(tool_call=call, runtime=None)) is True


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


def test_context_overflow_is_read_from_the_error():
    assert core.context_overflow(_overflow(VLLM)) == (32768, 24577)
    llama = _overflow(
        "the request exceeds the available context size, try increasing it",
        {"n_ctx": 32768, "n_prompt_tokens": 40000, "type": "exceed_context_size_error"},
    )
    assert core.context_overflow(llama) == (32768, 40000)
    assert core.context_overflow(_overflow("'response_format' of type 'json_schema' is not supported")) is None
    assert core.context_overflow(ValueError()) is None


def test_with_room_left_the_call_is_retried_with_fewer_output_tokens():
    response, seen = _run(Req(1), _overflow(VLLM), ANSWER)
    assert response is ANSWER and len(seen) == 2
    assert seen[1].model_settings["max_tokens"] == 8127
    assert seen[1].messages == seen[0].messages and seen[1].tool_choice is None


def test_without_room_the_largest_tool_results_are_cut_and_the_model_must_answer():
    request = _with_results()
    response, seen = _run(request, _overflow(FULL), ANSWER)
    assert response is ANSWER
    retry = seen[1]
    assert retry.tool_choice == "none" and retry.model_settings["max_tokens"] == 4096
    assert retry.messages[-1].content == core.FINAL_HINT
    assert retry.messages[0].content == "вопрос"
    big, small = retry.messages[2], retry.messages[3]
    assert big.content.endswith(core.CUT_RESULT) and len(big.content) <= 40000 - 9568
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


def test_a_second_overflow_cuts_further_and_repeated_ones_give_up():
    response, seen = _run(_with_results(), _overflow(VLLM), _overflow(FULL), ANSWER)
    assert response is ANSWER and len(seen) == 3
    assert seen[1].messages == seen[0].messages and seen[1].model_settings["max_tokens"] == 8127
    assert seen[2].tool_choice == "none" and core.CUT_RESULT in seen[2].messages[2].content
    response, seen = _run(_with_results(), _overflow(VLLM), _overflow(VLLM), _overflow(VLLM))
    assert response is None and len(seen) == 3


@pytest.mark.parametrize("error", [_overflow(FULL), _overflow("bad tool schema")])
def test_what_cannot_be_fixed_by_cutting_is_raised(error):
    response, seen = _run(Req(0), error)
    assert response is None and len(seen) == 1
