"""The public MCP server (catix-api /mcp): bearer sign-in, per-account scoping and limit, the Catix tools over MCP."""
import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import pytest
from fastmcp import Client

from catix import groups, personal_calendar
from catix.common import cache
from catix.db import academic_calendar, rows
from catix.db import docs as doc_store
from catix.db import store
from catix.innohassle import mcp_server
from catix.settings import settings

CLAIMS = {"alice-token": {"uid": "alice", "email": "alice@innopolis.university"}}


@pytest.fixture
def server(monkeypatch):
    counter = Counter()
    monkeypatch.setattr(mcp_server.token_verifier, "claims", lambda token: CLAIMS.get(token))
    monkeypatch.setattr(groups, "website_groups", lambda token: ["B26-DSAI-04"])
    monkeypatch.setattr(groups, "website_chat_ids", lambda verified: {11})
    monkeypatch.setattr(cache, "count", lambda key, seconds: counter.update([key]) or counter[key])
    monkeypatch.setattr(settings, "reranker_route", None)
    return mcp_server.public_app()


@asynccontextmanager
async def connection(app, token=None, headers=None):
    import httpx2
    from fastmcp.client.transports import StreamableHttpTransport
    from fastmcp.utilities.asgi_transport import StreamingASGITransport, run_asgi_lifespan

    sent = dict(headers or {})
    if token:
        sent["Authorization"] = f"Bearer {token}"

    def factory(headers=None, timeout=None, auth=None, **kwargs):
        return httpx2.AsyncClient(transport=StreamingASGITransport(app), headers=headers, timeout=timeout, auth=auth, **kwargs)

    async with run_asgi_lifespan(app):
        transport = StreamableHttpTransport("http://testserver/mcp", headers=sent, httpx_client_factory=factory)
        async with Client(transport) as client:
            yield client


def call(app, name, arguments, *, token="alice-token", headers=None):
    async def run():
        async with connection(app, token, headers) as client:
            return await client.call_tool(name, arguments, raise_on_error=False)
    return asyncio.run(run())


def test_bearer_is_required_and_chat_search_is_scoped_to_the_account(server, monkeypatch):
    seen = []
    row = rows.MessageHit(
        ref_id=5, chat_id=11, msg_id=1, date=datetime(2026, 12, 1, tzinfo=timezone.utc), edit_date=None, sender_name="Bob",
        reply_to=None, text="Экзамен в среду", link=None, chat_title="DSAI chat", chat_official=False, chat_groups=["B26-DSAI-04"],
        parent_sender=None, parent_text=None)
    monkeypatch.setattr(store, "search", lambda queries, **kw: seen.append(kw["chat_ids"]) or [row])
    source = rows.SourceRow(id=5, date=row.date, sender_name="Bob", sender_link=None, link="https://t.me/c/1/1", text=row.text,
                            chat_official=False, chat_link=None, chat_title="DSAI chat")
    monkeypatch.setattr(store, "message_sources", lambda ids: {5: source})
    arguments = {"queries": ["экзамен"], "sources": ["chat"]}

    for token, headers in ((None, None), (None, {"X-Innohassle-Token": "alice-token"})):
        refused = call(server, "search", arguments, token=token, headers=headers)
        assert refused.is_error and "Authorization: Bearer" in refused.content[0].text
    assert seen == []

    result = call(server, "search", arguments).structured_content
    assert seen == [frozenset({11})]
    assert result["chat"]["messages"][0]["ref"] == "m0"
    assert result["sources"]["m0"]["url"] == "https://t.me/c/1/1"
    assert result["sources"]["m0"]["kind"] == "chat"


def test_calls_are_limited_per_account(server, monkeypatch):
    monkeypatch.setattr(settings, "public_mcp_calls_per_minute", 1)
    found = []
    monkeypatch.setattr(doc_store, "find_page", lambda name: found.append(name) or None)
    first = call(server, "read_wiki", {"page": "x"})
    second = call(server, "read_wiki", {"page": "x"})
    assert not first.is_error
    assert second.is_error and "Too many calls" in second.content[0].text
    assert found == ["x"]


def test_a_signed_in_call_is_one_span_of_its_user(server, monkeypatch):
    from contextlib import contextmanager

    from catix.agent import tracing

    spans = []

    @contextmanager
    def question(thread_id, user_id, text, name="question", kind="AGENT"):
        spans.append((thread_id, user_id, text, name))
        yield tracing.Question()

    monkeypatch.setattr(tracing, "question", question)
    monkeypatch.setattr(doc_store, "find_page", lambda name: None)
    call(server, "read_wiki", {"page": "x"})
    assert spans == [("mcp-alice", "alice", "read_wiki", "mcp read_wiki")]
    call(server, "read_wiki", {"page": "x"}, token=None)
    assert len(spans) == 1


def test_ai_calendar_write_goes_to_the_callers_account(server, monkeypatch):
    captured = []

    def add_event(user_key, **values):
        captured.append(user_key)
        return personal_calendar.PersonalEvent(id=1, title=values["title"], starts_at=values["starts_at"], ends_at=None,
                                               all_day=False, room=None)

    monkeypatch.setattr(personal_calendar, "add_event", add_event)
    monkeypatch.setattr(personal_calendar, "account_key", lambda uid, telegram_id=None: f"ih:{uid}")

    done = call(server, "add_to_ai_calendar", {"title": "Study", "day": "2026-12-10", "start_time": "10:00"}).structured_content
    assert done["done"] is True
    assert captured == ["ih:alice"]

    invalid = call(server, "add_to_ai_calendar", {"title": "x", "day": "2026-12-10", "end_time": "10:00"}).structured_content
    assert invalid["done"] is False and invalid["code"] == "invalid_arguments"
    assert captured == ["ih:alice"]


def test_academic_calendar_of_a_named_group(server, monkeypatch):
    asked = []
    monkeypatch.setattr(academic_calendar, "lookup", lambda names, start, end: asked.append(list(names)) or {"calendars": []})
    monkeypatch.setattr(doc_store, "page", lambda path: [])
    result = call(server, "get_academic_calendar", {"group": "B25-CSE-01"})
    assert not result.is_error
    assert asked == [["B25-CSE-01"]]
