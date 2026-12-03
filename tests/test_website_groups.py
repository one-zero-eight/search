"""Website group verification uses the caller, never a Telegram/service identity."""

from types import SimpleNamespace

import httpx
import pytest
from langchain_core.messages import AIMessage

from catix import groups
from catix.api import ask
from catix.innohassle import client as upstream
from tests.test_api import client, kept  # noqa: F401 - isolated auth/chat fixtures
from tests.test_sources import db, sources_database  # noqa: F401 - disposable SQL only


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("memberships, allowed, study_group", [
    (["B26", "B27"], {1, 2, 3, 4}, None),
    (["B26"], {1, 2, 4}, "B26"),
    (403, {1}, None),
    ("timeout", {1}, None),
])
def test_ask_uses_all_verified_groups_without_telegram(
    db, client, kept, monkeypatch, streamed, memberships, allowed, study_group,
):
    from catix.innohassle import token

    with db() as conn:
        conn.execute("""INSERT INTO chats (chat_id, title, group_codes, requires_verified_group) VALUES
            (1, 'Public', '{all}', false), (2, 'First', '{B26}', true), (3, 'Second', '{B27}', true),
            (4, 'Legacy first', '{B26}', false), (5, 'Other', '{B99}', true),
            (6, 'Not public', '{all}', true), (7, 'Legacy other', '{B99}', false)""")
    monkeypatch.setattr(token, "claims", lambda t: {"uid": "u1", "email": "a@innopolis.university"})
    monkeypatch.setattr(ask, "_asker_name", lambda token: None)
    seen = []
    calls = []

    def respond(request):
        calls.append(request)
        assert request.url.path == "/schedule-assistant/v0/me/student-groups"
        assert request.headers["Authorization"] == "Bearer good"
        if memberships == "timeout":
            raise httpx.ReadTimeout("private response", request=request)
        if isinstance(memberships, int):
            return httpx.Response(memberships, text="private response", headers={"Location": "/do-not-follow"})
        return httpx.Response(200, json=memberships)

    class Agent:
        def __init__(self):
            self.checkpointer = self

        async def adelete_thread(self, thread):
            pass

        async def aget_state(self, config):
            return SimpleNamespace(values={}, config={"configurable": {"checkpoint_id": "cp"}})

        async def ainvoke(self, inputs, config, *, context):
            seen.append(context)
            return {"messages": [AIMessage("answer")], "sources": {}}

    agent = Agent()
    monkeypatch.setattr(ask, "agent", lambda: agent)
    monkeypatch.setattr(ask, "questions", ask.QuestionQueue(1))

    async def stream(inputs, config, context, events):
        return await agent.ainvoke(inputs, config, context=context)

    async def no_offers(*args, **kwargs):
        return []

    monkeypatch.setattr(ask, "stream_agent", stream)
    monkeypatch.setattr(ask, "calendar_offers", no_offers)
    with httpx.Client(transport=httpx.MockTransport(respond), base_url="https://upstream.test/") as transport:
        monkeypatch.setattr(upstream, "_client", transport)
        response = client.post("/ask/stream" if streamed else "/ask/", json={"query": "hello"},
                               headers={"Authorization": "Bearer good"})
    assert response.status_code == 200
    if streamed:
        assert "event: done" in response.text and "event: error" not in response.text
    assert len(seen) == 1
    assert seen[0].allowed_chat_ids == frozenset(allowed)
    assert seen[0].study_group == study_group
    assert seen[0].verified_study_groups == (tuple(memberships) if allowed != {1} else ())
    assert len(calls) == 1


def test_verification_is_fresh_per_user_and_never_falls_back_or_logs_secrets(monkeypatch, caplog):
    responses = iter([
        httpx.Response(200, json=["B26", "B26", "b27"]),
        httpx.Response(200, json=["B28"]),
        httpx.Response(200, json=[]),
        httpx.Response(503, text="private-diagnostic"),
        httpx.Response(200, content="not JSON"),
    ])
    sent = []

    def respond(request):
        sent.append(request.headers["Authorization"])
        return next(responses)

    with httpx.Client(transport=httpx.MockTransport(respond), base_url="https://upstream.test/") as transport:
        monkeypatch.setattr(upstream, "_client", transport)
        assert groups.website_groups("user-a") == ["B26", "B27"]
        assert groups.website_groups("user-b") == ["B28"]
        assert groups.website_groups("user-a") == []
        assert groups.website_groups("user-b") == []
        assert groups.website_groups("user-a") == []
        assert groups.website_groups(None) == []
    assert sent == ["Bearer user-a", "Bearer user-b", "Bearer user-a", "Bearer user-b", "Bearer user-a"]
    assert not any(value in caplog.text for value in ("private-diagnostic", "user-a", "user-b"))


def test_a_chat_of_several_groups_is_visible_to_each_of_them(db):
    with db() as conn:
        conn.execute("""INSERT INTO chats (chat_id, title, group_codes, requires_verified_group)
                        VALUES (91, 'Two groups', '{B26-CSE-01,B26-CSE-02}', true)""")
    assert 91 in groups.website_chat_ids(["B26-CSE-02"])
    assert 91 not in groups.website_chat_ids(["B26-CSE-03"])


def test_a_stream_code_covers_its_groups(db):
    with db() as conn:
        conn.execute("""INSERT INTO chats (chat_id, title, group_codes, requires_verified_group)
                        VALUES (92, 'Stream', '{B26-CSE}', true), (93, 'Subgroup', '{B26-CSE-01}', true)""")
    assert {92, 93} <= groups.website_chat_ids(["B26-CSE-01"])
    assert 92 in groups.website_chat_ids(["B26-CSE-02"])
    assert 92 in groups.website_chat_ids(["B26-CSE"])
    assert 93 not in groups.website_chat_ids(["B26-CSE"])
    assert 92 not in groups.website_chat_ids(["B26-CSEX-01"])
    assert 92 not in groups.website_chat_ids(["B26"])


def test_normalize_codes():
    assert groups.normalize_codes(["all", "B26"]) is None
    assert groups.normalize_codes([]) is None
    assert groups.normalize_codes(["bad group"]) is None
    assert groups.normalize_codes(["b26", "B26"]) == ["B26"]
    assert groups.normalize_codes(["ALL"]) == ["all"]
