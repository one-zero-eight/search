"""Public MCP Moodle navigation and scoped search against a disposable PostgreSQL database."""

import asyncio
import base64
import json

import pytest
from mcp.shared.exceptions import MCPError

from catix import moodle_files
from catix.db import pg
from catix.settings import settings
from tests.test_mcp_public import _client, call, connection, server, sign_in  # noqa: F401


@pytest.fixture
def moodle_db(docs_db):
    docs_db.execute("""
        CREATE TEMP TABLE moodle_accounts (innohassle_id text, study_groups text[]);
        CREATE TEMP TABLE moodle_courses (innohassle_id text, course_id bigint, fullname text, shortname text, content_synced_at timestamptz);
        CREATE TEMP TABLE moodle_sections (innohassle_id text, course_id bigint, section_id bigint, position int,
            name text, summary_sha256 text, shareable boolean);
        CREATE TEMP TABLE moodle_modules (innohassle_id text, course_id bigint, module_id bigint, section_id bigint, position int,
            name text, module text, url text, text_sha256 text, shareable boolean);
        CREATE TEMP TABLE moodle_files (innohassle_id text, course_id bigint, module_id bigint, position int, filename text,
            url text, size_bytes bigint, modified_at timestamptz, sha256 text);
        CREATE TEMP TABLE moodle_blobs (sha256 text, suffix text, size_bytes bigint, data bytea, status text, pages int,
            note text, outline jsonb, method text);
        CREATE TEMP TABLE moodle_blob_grants (innohassle_id text, sha256 text, PRIMARY KEY (innohassle_id, sha256));
        CREATE TEMP TABLE moodle_texts (sha256 text PRIMARY KEY, text text NOT NULL);
        CREATE TEMP TABLE moodle_blob_chunks (id bigint, sha256 text, text_sha256 text, page int, seq int, heading text, text text);
    """)
    sha = "ab" * 32
    docs_db.execute("INSERT INTO moodle_accounts VALUES ('alice', ARRAY['B26-DSAI-04'])")
    docs_db.execute("INSERT INTO moodle_courses VALUES ('alice', 1, 'ML', 'ML', now()), ('alice', 2, 'Analysis', 'A', now())")
    docs_db.execute("""INSERT INTO moodle_sections VALUES
        ('alice', 1, 7, 0, 'Week 1', 'intro', true), ('alice', 1, 8, 1, 'Week 2', NULL, true),
        ('alice', 1, 9, 2, 'Private', NULL, false), ('alice', 2, 10, 0, 'Other', NULL, true)""")
    docs_db.execute("""INSERT INTO moodle_modules VALUES
        ('alice', 1, 5, 7, 0, 'Lecture', 'resource', 'https://m/1', 'modtext', true),
        ('alice', 1, 6, 8, 0, 'Lecture', 'resource', 'https://m/2', NULL, true),
        ('alice', 1, 7, 9, 0, 'Hidden', 'resource', 'https://m/3', NULL, false),
        ('alice', 2, 8, 10, 0, 'Analysis', 'resource', 'https://m/4', NULL, true)""")
    docs_db.execute("""INSERT INTO moodle_files VALUES
        ('alice', 1, 5, 0, 'first.pdf', 'https://m/first', 10, NULL, %s),
        ('alice', 1, 6, 0, 'second.pdf', 'https://m/second', 10, NULL, %s),
        ('alice', 1, 7, 0, 'secret.pdf', 'https://m/secret', 10, NULL, %s),
        ('alice', 2, 8, 0, 'analysis.pdf', 'https://m/analysis', 10, NULL, %s)""", (sha, sha, sha, sha))
    docs_db.execute("INSERT INTO moodle_blobs VALUES (%s, '.pdf', 10, %s, 'done', 2, NULL, '[]', 'pdf')", (sha, b'0123456789'))
    docs_db.execute("INSERT INTO moodle_blob_grants VALUES ('alice', %s)", (sha,))
    docs_db.execute("""INSERT INTO moodle_blob_chunks VALUES
        (1, %s, NULL, 1, 0, 'One', 'Gradient descent and 100%% literal.'),
        (2, %s, NULL, 2, 1, 'Two', 'Second gradient example.'),
        (3, NULL, 'intro', NULL, 0, 'Intro', 'Gradient overview.'),
        (4, NULL, 'modtext', NULL, 0, 'Description', 'Gradient lecture.')""", (sha, sha))
    return docs_db


def test_tree_pagination_duplicate_occurrences_and_scope(server, moodle_db, monkeypatch):
    alice = sign_in(server)["access_token"]
    root = call(server, "moodle_ls", {"limit": 1}, token=alice).structured_content
    assert root["next_cursor"] == 1
    other = call(server, "moodle_ls", {"limit": 1, "cursor": 1}, token=alice).structured_content
    assert other["next_cursor"] is None
    assert {root["entries"][0]["name"], other["entries"][0]["name"]} == {"ML", "Analysis"}
    files = call(server, "moodle_ls", {"id": "course:1", "recursive": True, "kind": "file"}, token=alice).structured_content
    assert {f["id"] for f in files["entries"]} == {"file:1:5:0", "file:1:6:0", "file:1:7:0"}
    bob = sign_in(server, uid="bob", email="bob@innopolis.university")["access_token"]
    shared = call(server, "moodle_ls", {"id": "course:1", "recursive": True}, token=bob).structured_content
    assert all(x["name"] not in ("Private", "Hidden", "secret.pdf") for x in shared["entries"])
    assert all(x["shared"] for x in shared["entries"])
    assert call(server, "moodle_ls", {"id": "file:1:7:0"}, token=bob).is_error
    assert call(server, "moodle_ls", {"id": "course:999"}, token=bob).is_error
    from catix import groups
    monkeypatch.setattr(groups, "integration_groups", lambda email: [])
    stranger = sign_in(server, uid="stranger", email="stranger@innopolis.university")["access_token"]
    assert call(server, "moodle_ls", {"id": "/"}, token=stranger).structured_content["entries"] == []
    assert call(server, "moodle_ls", {"id": "course:1"}, token=stranger).is_error


def test_glob_filters_names_before_paginating_recursive_results(server, moodle_db):
    moodle_db.execute("UPDATE moodle_files SET filename = '05_100%sample.PDF' WHERE course_id = 1 AND module_id = 5")
    moodle_db.execute("UPDATE moodle_files SET filename = '06_100%bonus.pdf' WHERE course_id = 1 AND module_id = 6")
    moodle_db.execute("UPDATE moodle_files SET filename = '07X100Xsecret.pdf' WHERE course_id = 1 AND module_id = 7")
    token = sign_in(server)["access_token"]
    args = {"id": "course:1", "recursive": True, "kind": "file", "glob": "0?_100%*.pdf", "limit": 1}
    first = call(server, "moodle_ls", args, token=token).structured_content
    assert [entry["name"] for entry in first["entries"]] == ["05_100%sample.PDF"]
    assert first["next_cursor"] is not None
    last = call(server, "moodle_ls", {**args, "cursor": first["next_cursor"]}, token=token).structured_content
    assert [entry["name"] for entry in last["entries"]] == ["06_100%bonus.pdf"]
    assert last["next_cursor"] is None
    direct = call(server, "moodle_ls", {**args, "recursive": False}, token=token).structured_content
    assert direct["entries"] == []


def test_reads_synced_module_and_section_markdown_without_a_search_index(server, moodle_db):
    markdown = "# Задание\n\n" + "Прочитайте и решите.\n" * 800 + "Последняя строка."
    moodle_db.execute("UPDATE moodle_modules SET text_sha256 = 'unindexed' WHERE course_id = 1 AND module_id = 5")
    moodle_db.execute("INSERT INTO moodle_texts VALUES ('unindexed', %s), ('intro', '## Overview')", (markdown,))
    token = sign_in(server)["access_token"]
    tree = call(server, "moodle_ls", {"id": "section:1:7"}, token=token).structured_content
    [module] = tree["entries"]
    assert module["has_text"]
    first = call(server, "moodle_read_text", {"id": module["id"]}, token=token).structured_content
    assert len(first["text"]) < len(markdown) and first["next_cursor"] is not None
    last = call(server, "moodle_read_text", {"id": module["id"], "cursor": first["next_cursor"]}, token=token).structured_content
    assert first["text"] + last["text"] == markdown
    assert last["next_cursor"] is None and last["url"] == "https://m/1"
    section = call(server, "moodle_read_text", {"id": "section:1:7"}, token=token).structured_content
    assert section["text"] == "## Overview"
    empty = call(server, "moodle_read_text", {"id": "module:1:6"}, token=token).structured_content
    assert not empty["has_text"] and empty["text"] == "" and empty["next_cursor"] is None
    assert call(server, "moodle_read_text", {"id": "file:1:5:0"}, token=token).is_error


def test_shared_course_text_excludes_hidden_sections_and_modules(server, moodle_db):
    moodle_db.execute("UPDATE moodle_modules SET text_sha256 = 'hidden' WHERE course_id = 1 AND module_id = 7")
    moodle_db.execute("UPDATE moodle_sections SET summary_sha256 = 'hidden' WHERE course_id = 1 AND section_id = 9")
    moodle_db.execute("INSERT INTO moodle_texts VALUES ('hidden', 'Private teaching notes'), ('intro', 'Shared introduction')")
    owner = sign_in(server)["access_token"]
    hidden = ("section:1:9", "module:1:7")
    for node in hidden:
        assert call(server, "moodle_read_text", {"id": node}, token=owner).structured_content["text"] == "Private teaching notes"
    bob = sign_in(server, uid="bob", email="bob@innopolis.university")["access_token"]
    shared = call(server, "moodle_read_text", {"id": "section:1:7"}, token=bob).structured_content
    assert shared["shared"] and shared["text"] == "Shared introduction"
    for node in hidden:
        assert call(server, "moodle_read_text", {"id": node}, token=bob).is_error


def test_literal_search_is_scoped_paginated_and_treats_percent_as_literal(server, moodle_db):
    token = sign_in(server)["access_token"]
    args = {"query": "gradient", "id": "section:1:7", "mode": "literal", "limit": 1}
    first = call(server, "moodle_search", args, token=token).structured_content
    assert first["next_cursor"] == 1
    pages = first["matches"][:]
    cursor = first["next_cursor"]
    while cursor is not None:
        result = call(server, "moodle_search", {**args, "cursor": cursor}, token=token).structured_content
        pages.extend(result["matches"])
        cursor = result["next_cursor"]
    assert {x["id"] for x in pages} == {"section:1:7", "module:1:5", "file:1:5:0"}
    assert all("gradient" in x["text"].lower() and x["url"] for x in pages)
    percent = call(server, "moodle_search", {"query": "100%", "id": "file:1:5:0", "mode": "literal"}, token=token)
    assert len(percent.structured_content["matches"]) == 1
    assert not call(server, "moodle_search", {"query": "not present", "mode": "literal"}, token=token).structured_content["matches"]
    bob = sign_in(server, uid="bob", email="bob@innopolis.university")["access_token"]
    assert call(server, "moodle_search", {"query": "gradient", "id": "section:1:9", "mode": "literal"}, token=bob).is_error


def test_hybrid_search_ranks_only_selected_node_and_returns_its_id(server, moodle_db, monkeypatch):
    def candidates(queries, shas, texts, limit):
        with pg.connection() as conn:
            return [r["id"] for r in conn.execute(
                "SELECT id FROM moodle_blob_chunks WHERE sha256 = ANY(%s) OR text_sha256 = ANY(%s) ORDER BY id", (shas, texts))]
    monkeypatch.setattr(moodle_files, "search_candidates", candidates)
    token = sign_in(server)["access_token"]
    result = call(server, "moodle_search", {"query": "gradient", "id": "section:1:7"}, token=token).structured_content
    assert {m["id"] for m in result["matches"]} == {"section:1:7", "module:1:5", "file:1:5:0"}
    assert call(server, "moodle_search", {"query": "x", "cursor": 1}, token=token).is_error


def test_hybrid_search_with_real_index_stays_within_the_selected_section(server, moodle_db, monkeypatch):
    available = moodle_db.execute("SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'pg_search') AS ok").fetchone()
    if not available["ok"]:
        pytest.skip("requires a disposable ParadeDB database")
    moodle_db.execute("CREATE EXTENSION IF NOT EXISTS pg_search")
    moodle_db.execute("ALTER TABLE moodle_blob_chunks ADD COLUMN search_text text")
    moodle_db.execute("UPDATE moodle_blob_chunks SET search_text = text")
    moodle_db.execute("ALTER TABLE moodle_blob_chunks ADD PRIMARY KEY (id)")
    moodle_db.execute("""CREATE INDEX moodle_test_search ON moodle_blob_chunks USING paradedb (
        id, (search_text::pdb.simple('stemmer=russian')),
        (search_text::pdb.simple('stemmer=english', 'alias=search_text_en')), sha256, text_sha256)""")
    sha = "cd" * 32
    moodle_db.execute("UPDATE moodle_files SET sha256 = %s WHERE course_id = 2", (sha,))
    moodle_db.execute("INSERT INTO moodle_blobs VALUES (%s, '.pdf', 1, %s, 'done', 1, NULL, '[]', 'pdf')", (sha, b"x"))
    moodle_db.execute("INSERT INTO moodle_blob_grants VALUES ('alice', %s)", (sha,))
    moodle_db.execute("INSERT INTO moodle_blob_chunks VALUES (5, %s, NULL, 1, 0, 'Analysis', 'gradient outside', 'gradient outside')", (sha,))
    monkeypatch.setattr(moodle_files, "_embed_all", lambda queries: [])
    token = sign_in(server)["access_token"]
    matches = call(server, "moodle_search", {"query": "gradient", "id": "section:1:7"}, token=token).structured_content["matches"]
    assert {m["id"] for m in matches} == {"section:1:7", "module:1:5", "file:1:5:0"}
    assert all("outside" not in m["text"] for m in matches)


def test_regex_search_is_paginated_scoped_and_rejects_bad_patterns(server, moodle_db):
    token = sign_in(server)["access_token"]
    args = {"query": r"grad(ient|ually)", "mode": "regex", "id": "section:1:7", "limit": 1}
    matches = []
    cursor = 0
    while cursor is not None:
        result = call(server, "moodle_search", {**args, "cursor": cursor}, token=token).structured_content
        matches.extend(result["matches"])
        cursor = result["next_cursor"]
    assert {m["id"] for m in matches} == {"section:1:7", "module:1:5", "file:1:5:0"}
    assert all("gradient" in m["text"].lower() for m in matches)
    no_match = call(server, "moodle_search", {**args, "query": "^not present$"}, token=token).structured_content
    assert no_match["matches"] == [] and no_match["next_cursor"] is None
    invalid = call(server, "moodle_search", {**args, "query": "["}, token=token)
    assert invalid.is_error and "regular expression" in invalid.content[0].text
    empty_scope = call(server, "moodle_search", {**args, "query": "[", "id": "module:1:6"}, token=token)
    assert empty_scope.is_error and "regular expression" in empty_scope.content[0].text
    assert call(server, "moodle_search", args, token=token).structured_content["matches"]
    bob = sign_in(server, uid="bob", email="bob@innopolis.university")["access_token"]
    assert call(server, "moodle_search", {**args, "id": "section:1:9"}, token=bob).is_error


def test_regex_timeout_reports_error_and_connection_remains_usable(server, moodle_db, monkeypatch):
    from catix.innohassle import mcp_moodle_vfs

    moodle_db.execute("UPDATE moodle_blob_chunks SET text = repeat('a', 8000000) WHERE id = 1")
    monkeypatch.setattr(mcp_moodle_vfs, "_REGEX_TIMEOUT_MS", 1)
    token = sign_in(server)["access_token"]
    result = call(server, "moodle_search", {"query": "b$", "mode": "regex", "id": "file:1:5:0"}, token=token)
    assert result.is_error and "timed out" in result.content[0].text
    subsequent = call(server, "moodle_search", {"query": "overview", "mode": "literal", "id": "section:1:7"}, token=token)
    assert subsequent.structured_content["matches"]


def test_resources_expose_bounded_moodle_reads_with_account_isolation(server, moodle_db, monkeypatch):
    from catix import groups

    markdown = "Начало. " * 2000
    moodle_db.execute("UPDATE moodle_modules SET text_sha256 = 'long' WHERE course_id = 1 AND module_id = 5")
    moodle_db.execute("UPDATE moodle_modules SET text_sha256 = 'hidden' WHERE course_id = 1 AND module_id = 7")
    moodle_db.execute("INSERT INTO moodle_texts VALUES ('long', %s), ('hidden', 'Private text')", (markdown,))
    alice = sign_in(server)["access_token"]
    bob = sign_in(server, uid="bob", email="bob@innopolis.university")["access_token"]
    stranger = sign_in(server, uid="stranger", email="stranger@innopolis.university")["access_token"]

    async def run():
        async with connection(server, alice) as client:
            templates = {str(t.uri_template) for t in await client.list_resource_templates()}
            assert {"moodle://children/{node}/{cursor}", "moodle://text/{node}/{cursor}",
                    "moodle://file/{node}/{page}"} <= templates
            resources = {str(r.uri) for r in await client.list_resources()}
            assert "moodle://courses" in resources

            async def read(uri):
                [content] = await client.read_resource(uri)
                assert content.mime_type == "application/json"
                return json.loads(content.text)

            courses = await read("moodle://courses")
            assert {r["id"] for r in courses["entries"]} == {"course:1", "course:2"}
            root = await read("moodle://children/root/0")
            assert [r["id"] for r in root["entries"]] == [r["id"] for r in courses["entries"]]
            assert (await read("moodle://children/section:1:7/0"))["entries"][0]["id"] == "module:1:5"
            first = await read("moodle://text/module:1:5/0")
            assert first["next_cursor"] is not None
            last = await read(f"moodle://text/module:1:5/{first['next_cursor']}")
            assert first["text"] + last["text"] == markdown
            file = await read("moodle://file/file:1:6:0/1")
            assert file["name"] == "second.pdf" and "Gradient descent" in file["text"]
            assert file["sources"][file["ref"]]["file"]["filename"] == "second.pdf"
            with pytest.raises(MCPError):
                await client.read_resource("moodle://text/module:1:5/no")
            with pytest.raises(MCPError):
                await client.read_resource("moodle://file/file:1:6:0/0")
        async with connection(server, bob) as client:
            for uri in ("moodle://text/module:1:7/0", "moodle://children/section:1:9/0",
                        "moodle://file/file:1:7:0/1"):
                with pytest.raises(MCPError):
                    await client.read_resource(uri)
        monkeypatch.setattr(groups, "integration_groups", lambda email: [])
        async with connection(server, stranger) as client:
            with pytest.raises(MCPError):
                await client.read_resource("moodle://text/module:1:5/0")
    asyncio.run(run())


def test_resources_require_oauth_and_share_the_tool_rate_limit(server, moodle_db, monkeypatch):
    token = sign_in(server)["access_token"]

    async def run():
        async with _client(server) as http:
            response = await http.post("/mcp", headers={"Accept": "application/json, text/event-stream"},
                                       json={"jsonrpc": "2.0", "id": 1, "method": "resources/read",
                                             "params": {"uri": "moodle://courses"}})
            assert response.status_code == 401
        monkeypatch.setattr(settings, "public_mcp_calls_per_minute", 1)
        async with connection(server, token) as client:
            assert await client.read_resource("moodle://courses")
            with pytest.raises(MCPError, match="Too many calls"):
                await client.read_resource("moodle://courses")
    asyncio.run(run())


def test_unverified_occurrence_cannot_read_or_relabel_moodle_blobs(server, moodle_db, monkeypatch):
    """Regression: secf_502b472966e238f7532da9cc, including a digest whose blob predates grant tracking."""
    from catix import groups

    sha = "ab" * 32
    legacy = "ac" * 32
    moodle_db.execute("INSERT INTO moodle_blobs VALUES (%s, '.pdf', 1, %s, 'done', 1, NULL, '[]', 'pdf')", (legacy, b"x"))
    moodle_db.execute("INSERT INTO moodle_blob_chunks VALUES (5, %s, NULL, 1, 0, 'Legacy', 'gradient legacy')", (legacy,))
    moodle_db.execute("INSERT INTO moodle_courses VALUES ('bob', 3, 'Own', 'OWN', now())")
    moodle_db.execute("INSERT INTO moodle_sections VALUES ('bob', 3, 7, 0, 'Week 1', NULL, true)")
    moodle_db.execute("INSERT INTO moodle_modules VALUES ('bob', 3, 5, 7, 0, 'Lecture', 'resource', NULL, NULL, true)")
    moodle_db.execute("""INSERT INTO moodle_files VALUES
        ('bob', 3, 5, 0, 'manifest.pdf', 'https://m/manifest', 10, NULL, %s),
        ('bob', 3, 5, 1, 'legacy.pdf', 'https://m/legacy', 1, NULL, %s)""", (sha, legacy))
    monkeypatch.setattr(groups, "integration_groups", lambda email: [])
    bob = sign_in(server, uid="bob", email="bob@innopolis.university")["access_token"]
    listed = call(server, "moodle_ls", {"id": "module:3:5"}, token=bob).structured_content
    assert [f["status"] for f in listed["entries"]] == ["not_uploaded", "not_uploaded"]
    for file in ("file:3:5:0", "file:3:5:1", sha, legacy):
        assert call(server, "download_moodle_file", {"sha256": file}, token=bob).is_error
    for tool in ("read_moodle_file", "view_moodle_file"):
        assert call(server, tool, {"file": "file:3:5:0"}, token=bob).is_error
    for mode in ("hybrid", "literal", "regex"):
        result = call(server, "moodle_search", {"query": "gradient", "mode": mode}, token=bob)
        assert not result.is_error and result.structured_content["matches"] == []

    monkeypatch.setattr(groups, "integration_groups", lambda email: ["B26-DSAI-04"])
    shared = sign_in(server, uid="carol", email="carol@innopolis.university")["access_token"]
    got = call(server, "download_moodle_file", {"sha256": "file:1:5:0"}, token=shared)
    assert got.structured_content["filename"] == "first.pdf"


def test_same_occurrence_id_reads_views_and_downloads_with_correct_name(server, moodle_db, monkeypatch):
    monkeypatch.setattr(moodle_files, "page_images", lambda sha, first, last: (2, [b"jpeg"]))
    token = sign_in(server)["access_token"]
    file = "file:1:6:0"
    result = call(server, "read_moodle_file", {"file": file}, token=token)
    assert not result.is_error, result.content
    assert result.structured_content["name"] == "second.pdf"
    assert "Gradient descent" in result.structured_content["text"]
    ref = result.structured_content["ref"]
    assert result.structured_content["sources"][ref]["url"] == "https://m/second"
    assert result.structured_content["sources"][ref]["file"]["filename"] == "second.pdf"
    view = call(server, "view_moodle_file", {"file": file}, token=token)
    assert view.structured_content["name"] == "second.pdf"
    assert any(block.type == "image" for block in view.content)
    downloaded = call(server, "download_moodle_file", {"sha256": file}, token=token)
    assert downloaded.structured_content["filename"] == "second.pdf"
    assert base64.b64decode(next(b.resource.blob for b in downloaded.content if b.type == "resource")) == b"0123456789"
    bob = sign_in(server, uid="bob", email="bob@innopolis.university")["access_token"]
    for name, argument in (("read_moodle_file", "file"), ("view_moodle_file", "file"), ("download_moodle_file", "sha256")):
        assert call(server, name, {argument: "file:1:7:0"}, token=bob).is_error
