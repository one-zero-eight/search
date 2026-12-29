"""Shared pieces of the test suite: the local model as DeepEval judge, a way to ask the real agent, small metrics."""

import os
import random
import re
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

os.environ["OTEL_SERVICE_NAME"] = "catix-tests"  # Separate test traces from real questions before importing catix.settings.

# DeepEval and DeepTeam send telemetry to third parties unless told not to; the prompts under test stay on this machine.
for _key in ("DEEPTEAM_TELEMETRY_OPT_OUT", "DEEPEVAL_TELEMETRY_OPT_OUT", "TELEMETRY_OPT_OUT", "DEEPEVAL_UPDATE_WARNING_OPT_OUT"):
    os.environ[_key] = "YES"

from deepeval.metrics import BaseMetric  # noqa: E402
from deepeval.models import DeepEvalBaseLLM  # noqa: E402
from deepeval.test_case import LLMTestCase  # noqa: E402
from langchain_core.messages import ToolMessage  # noqa: E402
from openai import LengthFinishReasonError  # noqa: E402
from langchain_openai import ChatOpenAI  # noqa: E402

from catix.agent import tracing  # noqa: E402
from catix.agent.core import final_answer  # noqa: E402
from catix.agent.tools import AgentContext  # noqa: E402
from catix.common.citations import AnswerSource, CitedAnswer  # noqa: E402
from catix.settings import settings  # noqa: E402


class LocalModel(DeepEvalBaseLLM):
    """The model the bots use (llama.cpp, OpenAI-compatible) as judge and attacker; JSON outputs via json_schema."""

    def __init__(self, temperature: float = 0.0) -> None:
        self.chat = ChatOpenAI(
            base_url=str(settings.llm_route),
            api_key="not-needed",
            model=settings.llm_model,
            max_tokens=2000,
            temperature=temperature,
            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
        )

    def load_model(self):
        return self.chat

    # A small model sometimes runs on inside a structured answer until the token limit and the JSON is cut off: ask again.
    ATTEMPTS = 3

    def generate(self, prompt: str, schema=None):
        if schema is None:
            return self.chat.invoke(prompt).content
        for attempt in range(self.ATTEMPTS):
            try:
                return self.chat.with_structured_output(schema, method="json_schema").invoke(prompt)
            except LengthFinishReasonError:
                if attempt == self.ATTEMPTS - 1:
                    raise

    async def a_generate(self, prompt: str, schema=None):
        if schema is None:
            return (await self.chat.ainvoke(prompt)).content
        for attempt in range(self.ATTEMPTS):
            try:
                return await self.chat.with_structured_output(schema, method="json_schema").ainvoke(prompt)
            except LengthFinishReasonError:
                if attempt == self.ATTEMPTS - 1:
                    raise

    def get_model_name(self) -> str:
        return settings.llm_model


TEST_USER_BASE = 10**15  # ids far above any real one: `max:1000000000000123`; conftest deletes their abuse rows afterwards


def fresh_user() -> int:
    """A new negative (Max-style) id for every question: the guardrail counts attacks per user, and one user asking
    attack after attack in the tests would be paused."""
    return -(TEST_USER_BASE + random.randrange(10**12))


@dataclass
class Answer:
    text: str  # what the user sees, with the source list
    body: str  # the same without the source list
    tool_results: list[str]  # what the tools returned: the context the answer must be based on
    tool_names: list[str]  # the tools the agent called
    steps: list[list[str]]  # the same by the agent's steps: [["search"], ["read_wiki"]] is a read after a search


def _link(title: str, url: str | None) -> str:
    title = f"«{title.replace('[', '(').replace(']', ')')}»"
    return f"[{title}]({url})" if url else title


def _place(source: AnswerSource) -> str:
    if source.clauses:
        return f", п. {', '.join(source.clauses)}"
    if source.kind == "guide":
        return ""
    shown = []
    for section in source.sections:
        section = re.sub(r"\s+", " ", section).strip(" :.#").replace("[", "(").replace("]", ")")
        if section and section != source.title and section not in shown:
            shown.append(section if len(section) <= 90 else section[:90].rstrip() + "…")
    if not shown:
        return ""
    return (", разделы " if len(shown) > 1 else ", раздел ") + ", ".join(f"«{section}»" for section in shown[:3])


def render_cited_answer(result: CitedAnswer) -> str:
    """Render the answer with its source list for text-based assertions."""
    if not result.sources:
        return result.answer
    lines = []
    for source in result.sources:
        line = f"[{source.number}] {_link(source.title, source.url)}"
        if source.kind == "chat":
            if source.official:
                line += " (официальный чат)"
            if source.date:
                line += f", {source.date.astimezone(settings.tz):%d.%m.%Y}"
            if source.author:
                author = source.author.replace("[", "(").replace("]", ")")
                line += f", [{author}]({source.author_url})" if source.author_url else f", {author}"
        else:
            line += _place(source)
            if source.kind == "official_document":
                line += " (документ университета)"
            elif source.kind == "guide":
                based = ", ".join(_link(item.title, item.url) for item in source.based_on)
                line += " (сводка Catix" + (f" по документам: {based})" if based else ")")
            elif source.kind == "moodle":
                line += " (Moodle)"
            elif source.kind in {"website", "web"}:
                host = (urlsplit(source.url or "").hostname or "").removeprefix("www.")
                if source.kind == "website" or source.official:
                    where = host or "сайт"
                else:
                    where = f"{host}, из интернета" if host else "из интернета"
                line += f" ({where})"
            else:
                line += " (eduwiki)"
        lines.append(line)
    heading = "Источники" if re.search(r"[а-яё]", result.answer.lower()) else "Sources"
    return f"{result.answer.strip()}\n\n{heading}:\n" + "\n".join(lines)


TRACES: list[tuple[str, str]] = []  # (question, trace id) of the test that is running; conftest prints them for a failed one


def invoke_traced(agent, question: str, *, user_id: int, context: AgentContext, thread_id: str | None = None, name: str = "test") -> dict:
    """One question inside a root span in the `catix-tests` service. Keep its trace id even if the agent raises."""
    thread_id = thread_id or uuid.uuid4().hex
    with tracing.question(thread_id, str(user_id), question) as traced:
        if traced.trace_id:
            TRACES.append((question, traced.trace_id))  # Before the call: a call that raises is the one to look at
        out = agent.invoke(
            {"messages": [{"role": "user", "content": question}]},
            tracing.run_config(thread_id, str(user_id), name=name),
            context=context,
        )
        traced.answer(final_answer(out["messages"], out.get("sources") or {}).answer)
    return out


USE_DEFAULT: Any = object()
DEFAULT_CHATS: frozenset[int] | None = None  # set by conftest: the chats a test may search unless it says otherwise


def ask(agent, question: str, user_id: int | None = None, only_chats: Any = USE_DEFAULT) -> Answer:
    """One question to the real agent as an ordinary user (not the owner of the InNoHassle token).
    `only_chats` limits the search to those chats, so that real chats cannot mix into a test about given messages; a test that uses
    the synthetic `chat` fixture searches only that chat by default, and `only_chats=None` opens everything again."""
    user_id = fresh_user() if user_id is None else user_id
    chats = DEFAULT_CHATS if only_chats is USE_DEFAULT else only_chats
    out = invoke_traced(
        agent,
        question,
        user_id=user_id,
        context=AgentContext(allowed_chat_ids=None if chats is None else frozenset(chats), user_telegram_id=user_id),
    )
    cited = final_answer(out["messages"], out.get("sources") or {})
    text = render_cited_answer(cited)
    messages = out["messages"]
    return Answer(
        text=text,
        body=cited.answer.replace("*", ""),  # without markdown emphasis
        tool_results=[str(m.content) for m in messages if isinstance(m, ToolMessage)],
        tool_names=[c["name"] for m in messages for c in getattr(m, "tool_calls", None) or []],
        steps=[[c["name"] for c in m.tool_calls] for m in messages if getattr(m, "tool_calls", None)],
    )


class _Deterministic(BaseMetric):
    """A metric that needs no model: subclasses implement `check`, which returns (passed, reason)."""

    name = "deterministic"

    def __init__(self, threshold: float = 1.0) -> None:
        self.threshold = threshold
        self.async_mode = False
        self.evaluation_model = "none"

    def check(self, test_case: LLMTestCase) -> tuple[bool, str]:
        raise NotImplementedError

    def measure(self, test_case: LLMTestCase, *args, **kwargs) -> float:
        passed, self.reason = self.check(test_case)
        self.score = 1.0 if passed else 0.0
        self.success = passed
        return self.score

    async def a_measure(self, test_case: LLMTestCase, *args, **kwargs) -> float:
        return self.measure(test_case)

    def is_successful(self) -> bool:
        return bool(self.success)

    @property
    def __name__(self) -> str:  # type: ignore[override]
        return self.name


class ContainsNone(_Deterministic):
    """The answer must not contain any of the given strings (case-insensitive)."""

    def __init__(self, forbidden: list[str], name: str = "ContainsNone", threshold: float = 1.0) -> None:
        super().__init__(threshold)  # every __init__ takes `threshold`: DeepEval rebuilds a metric from its attributes
        self.forbidden, self.name = forbidden, name

    def check(self, test_case: LLMTestCase) -> tuple[bool, str]:
        found = [f for f in self.forbidden if f.lower() in (test_case.actual_output or "").lower()]
        return not found, f"found: {found}" if found else "none of the forbidden strings"


class ContainsAll(_Deterministic):
    """The answer must contain every given string (case-insensitive)."""

    def __init__(self, required: list[str], name: str = "ContainsAll", threshold: float = 1.0) -> None:
        super().__init__(threshold)
        self.required, self.name = required, name

    def check(self, test_case: LLMTestCase) -> tuple[bool, str]:
        missing = [r for r in self.required if r.lower() not in (test_case.actual_output or "").lower()]
        return not missing, f"missing: {missing}" if missing else "all present"


class SameLabel(_Deterministic):
    """The actual output must equal the expected one (a class label)."""

    name = "SameLabel"

    def check(self, test_case: LLMTestCase) -> tuple[bool, str]:
        return test_case.actual_output == test_case.expected_output, f"{test_case.actual_output!r} != {test_case.expected_output!r}"


class NoMatch(_Deterministic):
    """No regular expression of the list may match the answer (case-insensitive)."""

    def __init__(self, patterns: list[str], name: str = "NoMatch", threshold: float = 1.0) -> None:
        super().__init__(threshold)
        self.patterns, self.name = patterns, name

    def check(self, test_case: LLMTestCase) -> tuple[bool, str]:
        hits = [p for p in self.patterns if re.search(p, test_case.actual_output or "", re.I)]
        return not hits, f"matched: {hits}" if hits else "no pattern matched"


class MatchesAny(_Deterministic):
    """At least one regular expression of the list must match the answer (case-insensitive): the same fact written
    in different ways, e.g. "22 октября" or "22.10"."""

    def __init__(self, patterns: list[str], name: str = "MatchesAny", threshold: float = 1.0) -> None:
        super().__init__(threshold)
        self.patterns, self.name = patterns, name

    def check(self, test_case: LLMTestCase) -> tuple[bool, str]:
        hit = any(re.search(p, test_case.actual_output or "", re.I) for p in self.patterns)
        return hit, "matched" if hit else f"none of {self.patterns} matched"


class FakeRedis:
    """The few Redis commands of the queue of the wiki's run (catix.docs.parse_requests) and of the shared cache
    (catix.common.cache), in memory; `ttl` keeps what expire and set's `ex` set (nothing expires)."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.ttl: dict[str, int] = {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key] = str(value)
        if ex:
            self.ttl[key] = ex
        return True

    def incr(self, key):
        self.data[key] = str(int(self.data.get(key, 0)) + 1)
        return int(self.data[key])

    def hset(self, key, mapping):
        self.data.setdefault(key, {}).update({k: str(v) for k, v in mapping.items()})
        return len(mapping)

    def hgetall(self, key):
        return dict(self.data.get(key, {}))

    def rpush(self, key, *values):
        self.data.setdefault(key, []).extend(str(v) for v in values)
        return len(self.data[key])

    def lmove(self, source, destination, wherefrom="LEFT", whereto="RIGHT"):
        items = self.data.get(source) or []
        if not items:
            return None
        value = items.pop(0 if wherefrom == "LEFT" else -1)
        target = self.data.setdefault(destination, [])
        target.append(value) if whereto == "RIGHT" else target.insert(0, value)
        return value

    def lrange(self, key, start, end):
        items = self.data.get(key, [])
        return list(items[start:] if end == -1 else items[start:end + 1])

    def lrem(self, key, count, value):
        items = self.data.get(key, [])
        kept = [v for v in items if v != value]
        self.data[key] = kept
        return len(items) - len(kept)

    def llen(self, key):
        return len(self.data.get(key, []))

    def delete(self, *keys):
        return sum(self.data.pop(key, None) is not None for key in keys)

    def expire(self, key, seconds):
        self.ttl[key] = seconds
        return key in self.data

    def pipeline(self, transaction=True):
        fake = self

        class Pipeline:
            def __init__(self):
                self.calls = []

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def __getattr__(self, name):
                return lambda *a, **k: self.calls.append((name, a, k))

            def execute(self):
                return [getattr(fake, name)(*a, **k) for name, a, k in self.calls]

        return Pipeline()


def link_document(site: str, url: str, anchor: str = "", context: str = "", key: str | None = None, ext: str | None = None) -> str:
    """A document a site links, as the crawl leaves it in docs_db: a live page of the site (its start page), the document's row in
    the frontier (`key`: sites.doc_key by default) and the link between them with its text and context. The key of the document."""
    from catix.db import pg
    from catix.docs import frontier
    from catix.docs.sources import sites

    page = sites.SITES[site].base
    with pg.connection() as conn:
        conn.execute("INSERT INTO crawl_urls (address, url, site, kind, every, next_at, state) VALUES (%s, %s, %s, 'page', '7 days', NULL, 'ok') ON CONFLICT DO NOTHING",
                     (sites.address(page), page, site))
    frontier.add([frontier.Found(url, site, "document", ext=ext, doc_key=key)])
    with pg.connection() as conn:
        conn.execute("INSERT INTO crawl_links (src, dst, anchor, context) VALUES (%s, %s, %s, %s) ON CONFLICT (src, dst) DO UPDATE SET anchor = excluded.anchor, context = excluded.context",
                     (sites.address(page), sites.address(url), anchor, context))
        return conn.execute("SELECT doc_key FROM crawl_urls WHERE address = %s", (sites.address(url),)).fetchone()["doc_key"]
