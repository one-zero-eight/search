"""The user's Moodle data (api/moodle.py, moodle_sync.py): written by the browser extension, private to the user. Runs on the
local dev database, like tests/test_calendar_feed.py."""

import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from catix import groups, moodle_files, moodle_sync
from catix.agent import moodle_tools
from catix.api.app import app
from catix.db import pg
from catix.worker import moodle_reader
from catix.innohassle import token
from catix.settings import settings

U1, U2 = "test-moodle-u1", "test-moodle-u2"
A = {"Authorization": "Bearer good"}
B = {"Authorization": "Bearer other"}
FILE_URL = "https://moodle.innopolis.university/pluginfile.php/1/mod_resource/content/0/slides.pdf"


def _clear_chats():
    with pg.connection() as conn:
        conn.execute("DELETE FROM proposed_chats WHERE owner IN (%s, %s)", (U1, U2))
        conn.execute("DELETE FROM proposed_chats WHERE link LIKE 'https://t.me/+catixMoodleTest%%'")
        conn.execute("DELETE FROM handled_chat_links WHERE link LIKE 'https://t.me/+catixMoodleTest%%'")


@pytest.fixture
def client(monkeypatch):
    claims = {"good": {"uid": U1, "email": "a@innopolis.university"}, "other": {"uid": U2, "email": "b@innopolis.university"}}
    monkeypatch.setattr(token, "claims", lambda t: claims.get(t))
    monkeypatch.setattr(settings, "reranker_route", None)
    monkeypatch.setattr(groups, "website_groups", lambda token: [])
    monkeypatch.setattr(pg, "embed", lambda texts, query=False: [[1.0] + [0.0] * 1023 for _ in texts])
    _clear_chats()
    for uid in (U1, U2):
        moodle_sync.forget(uid)
    yield TestClient(app)
    _clear_chats()
    for uid in (U1, U2):
        moodle_sync.forget(uid)


def overview(username="a@innopolis.university", **extra):
    body = {
        "moodle_user_id": 10,
        "moodle_username": username,
        "courses": [
            {"course_id": 1, "fullname": "Course one", "shortname": "C1"},
            {"course_id": 2, "fullname": "Course two", "shortname": "C2"},
        ],
    }
    return body | extra


def page_content(html="<p>Hello</p>", **extra):
    return {
        "sections": [{"section_id": 7, "name": "Week 1", "summary_html": "<p>Intro</p>",
                      "modules": [{"module_id": 5, "name": "Page", "module": "page", "html": html, **extra}]}]
    }


def texts(text: str) -> int:
    with pg.connection() as conn:
        return pg.scalar(conn, "SELECT count(*) FROM moodle_texts WHERE text = %s", (text,))


def test_sync_round_trip_and_privacy(client):
    event = {"event_id": 1, "course_id": 1, "name": "Lab", "description_html": "<p>Room <b>301</b></p>", "event_type": "due",
             "starts_at": 4102444800, "duration_seconds": 3600, "pending": True}
    items = [{"item_id": i, "name": n, "item_type": "mod"} for i, n in ((3, "B"), (2, "A"))]
    put = client.put("/users/my-moodle/overview", headers=A,
                     json=overview("A@innopolis.university", events=[event], grades=[{"course_id": 1, "items": items}]))
    assert put.json() == {"courses_without_content": [1, 2]}
    assert client.put("/users/my-moodle/courses/1/content", headers=A, json=page_content()).status_code == 200

    got = client.get("/users/my-moodle", headers=A)
    assert got.headers["cache-control"] == "private, no-store"
    [ev] = got.json()["events"]
    assert ev["description"] == "Room **301**"
    assert ev["ends_at"][:19] == "2100-01-01T01:00:00"
    assert [g["name"] for g in got.json()["grades"]] == ["B", "A"]
    content = client.get("/users/my-moodle/courses/1", headers=A).json()
    assert content["sections"][0]["summary"] == "Intro"
    assert content["sections"][0]["modules"][0]["text"] == "Hello"

    assert client.get("/users/my-moodle", headers=B).status_code == 404
    assert client.get("/users/my-moodle/courses/1", headers=B).status_code == 404

    bad = {"event_id": 1, "name": "x", "event_type": "user", "starts_at": 4102444800, "url": "javascript:alert(1)"}
    assert client.put("/users/my-moodle/overview", headers=A, json=overview(events=[bad])).status_code == 422


def test_account_mismatch_is_rejected(client):
    assert client.put("/users/my-moodle/overview", headers=A, json=overview("x@innopolis.university")).status_code == 409
    assert client.get("/users/my-moodle", headers=A).status_code == 404


def test_partial_sync_keeps_what_moodle_did_not_return(client):
    event = {"event_id": 1, "course_id": 1, "name": "Lab", "event_type": "due", "starts_at": 4102444800}
    full = overview(
        events=[event],
        grades=[{"course_id": 2, "items": [{"item_id": 1, "name": "G", "item_type": "mod"}]}],
        assignments=[{"course_id": 2, "items": [{"assignment_id": 1, "module_id": 1, "name": "HW"}]}],
        quizzes=[{"course_id": 2, "items": [{"quiz_id": 1, "module_id": 2, "name": "Quiz"}]}],
        completion=[{"course_id": 2, "items": [{"module_id": 1, "state": 1}]}],
        groups=[{"course_id": 2, "groups": [{"group_id": 1, "name": "G1"}]}],
    )
    client.put("/users/my-moodle/overview", headers=A, json=full)
    client.put("/users/my-moodle/courses/2/content", headers=A, json=page_content("<p>Only two</p>", files=[
        {"filename": "slides.pdf", "url": FILE_URL}]) | {"announcements": [
            {"discussion_id": 1, "title": "News", "html": "<p>Only news</p>", "posted_at": 1700000000}]})

    client.put("/users/my-moodle/overview", headers=A, json=overview(events=None))
    kept = client.get("/users/my-moodle", headers=A).json()
    assert [len(kept[k]) for k in ("events", "grades", "assignments", "quizzes", "completion", "groups")] == [1] * 6

    client.put("/users/my-moodle/overview", headers=A, json=overview(events=None) | {"courses": [overview()["courses"][0]]})
    assert [c["course_id"] for c in client.get("/users/my-moodle", headers=A).json()["courses"]] == [1]
    assert client.get("/users/my-moodle", headers=A).json()["grades"] == []
    assert client.get("/users/my-moodle/courses/2", headers=A).status_code == 404
    assert (texts("Only two"), texts("Only news")) == (0, 0)
    with pg.connection() as conn:
        assert pg.scalar(conn, "SELECT count(*) FROM moodle_files WHERE innohassle_id = %s", (U1,)) == 0

    client.put("/users/my-moodle/overview", headers=A, json=overview() | {"moodle_user_id": 11})
    assert client.get("/users/my-moodle", headers=A).json()["events"] == []


def file_content(sha):
    return page_content(files=[{"filename": "notes.txt", "url": FILE_URL, "sha256": sha}])


def put_file(client, headers, sha, data):
    return client.put(f"/users/my-moodle/files/{sha}", headers=headers | {"Content-Type": "application/octet-stream"}, content=data)


def test_overview_requests_resync_when_a_cached_course_loses_its_file_grant(client):
    """Regression: after secf_502b472966e238f7532da9cc, legacy blobs need a new upload."""
    data = b"Keep the existing blob but remove its account grant.\n"
    sha = hashlib.sha256(data).hexdigest()
    overview_url = "/users/my-moodle/overview"
    content_url = "/users/my-moodle/courses/1/content"
    file_url = f"/users/my-moodle/files/{sha}"

    assert client.put(overview_url, headers=A, json=overview()).json()["courses_without_content"] == [1, 2]
    assert client.put(content_url, headers=A, json=file_content(sha)).json()["files_missing"] == [sha]
    assert put_file(client, A, sha, data).status_code == 204
    assert client.put("/users/my-moodle/courses/2/content", headers=A, json=file_content(None)).is_success
    assert client.put(overview_url, headers=A, json=overview()).json()["courses_without_content"] == []

    with pg.connection() as conn:
        conn.execute("DELETE FROM moodle_blob_grants WHERE innohassle_id = %s AND sha256 = %s", (U1, sha))
    assert client.get(file_url, headers=A).status_code == 404
    assert client.put(overview_url, headers=A, json=overview()).json()["courses_without_content"] == [1]
    assert client.put(content_url, headers=A, json=file_content(sha)).json()["files_missing"] == [sha]
    assert put_file(client, A, sha, data).status_code == 204
    assert client.get(file_url, headers=A).content == data
    assert client.put(overview_url, headers=A, json=overview()).json()["courses_without_content"] == []


def read_all():
    """Read every queued file (the dev database may hold others), then embed them."""
    while moodle_files.chunk_texts():
        pass
    while moodle_reader.read_once():
        pass
    while moodle_files.embed_batch():
        pass


def test_moodle_file_requires_possession_not_a_manifest_digest(client, keyword_only):
    """Regression: secf_502b472966e238f7532da9cc."""
    data = b"Possession regression: zirconium.\n"
    sha = hashlib.sha256(data).hexdigest()
    content_url = "/users/my-moodle/courses/1/content"
    file_url = f"/users/my-moodle/files/{sha}"
    assert client.put("/users/my-moodle/overview", headers=A, json=overview()).is_success
    assert client.put(content_url, headers=A, json=file_content(sha)).json()["files_missing"] == [sha]
    assert put_file(client, A, sha, data).status_code == 204
    read_all()

    assert client.put("/users/my-moodle/overview", headers=B, json=overview("b@innopolis.university")).is_success
    assert client.put(content_url, headers=B, json=file_content(sha)).json()["files_missing"] == [sha]
    info = client.get("/users/my-moodle/courses/1", headers=B).json()["sections"][0]["modules"][0]["files"][0]
    assert info["text_status"] == "not_uploaded"
    assert client.get(file_url, headers=B).status_code == 404
    assert client.get("/users/my-moodle/search", headers=B, params={"q": "zirconium"}).json() == []
    result = payload(moodle_tools.read_moodle_file.func(runtime=rt(U2), file=sha))
    assert "error" in result and "text" not in result
    assert put_file(client, B, sha, b"wrong bytes").status_code == 422
    assert put_file(client, B, sha, data).status_code == 204
    assert client.delete("/users/my-moodle", headers=A).status_code == 204
    assert client.get(file_url, headers=B).content == data

    assert client.put(content_url, headers=B, json=page_content()).is_success
    assert client.put(content_url, headers=B, json=file_content(sha)).json()["files_missing"] == [sha]
    assert client.get(file_url, headers=B).status_code == 404


@pytest.mark.parametrize("quota", ("account_bytes", "account_files", "global_bytes", "global_files"))
def test_upload_quota_is_atomic_and_releases_capacity(client, monkeypatch, quota):
    """Regression: secf_ad3be9362c521b465c3ca003. Distinct uploads race for one slot."""
    global_quota = quota.startswith("global")
    byte_quota = quota.endswith("bytes")
    data = [b"quota race #1\n", b"quota race #2\n"]
    shas = [hashlib.sha256(body).hexdigest() for body in data]
    headers = [A, B] if global_quota else [A, A]
    if global_quota:
        with pg.connection() as conn:
            used = pg.scalar(conn, "SELECT coalesce(sum(size_bytes), 0) FROM moodle_blobs" if byte_quota else "SELECT count(*) FROM moodle_blobs")
    else:
        used = 0
    monkeypatch.setattr(settings, f"moodle_upload_{quota}", int(used) + (len(data[0]) if byte_quota else 1))
    for auth in (A, B) if global_quota else (A,):
        username = "a@innopolis.university" if auth == A else "b@innopolis.university"
        assert client.put("/users/my-moodle/overview", headers=auth, json=overview(username)).is_success
    content_url = "/users/my-moodle/courses/1/content"
    manifest = page_content(files=[{"filename": f"{i}.txt", "url": FILE_URL + f"?file={i}", "sha256": sha}
                                   for i, sha in enumerate(shas)])
    for auth in (A, B) if global_quota else (A,):
        assert client.put(content_url, headers=auth, json=manifest).is_success

    start = Barrier(2)

    def upload(i):
        start.wait(timeout=5)
        return put_file(client, headers[i], shas[i], data[i]).status_code

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(upload, range(2)))
    assert sorted(results) == [204, 507 if global_quota else 413]
    winner = results.index(204)
    loser = 1 - winner
    assert put_file(client, headers[winner], shas[winner], data[winner]).status_code == 204
    assert client.get(f"/users/my-moodle/files/{shas[loser]}", headers=headers[loser]).status_code == 404
    assert client.put(content_url, headers=headers[winner], json=page_content()).is_success
    if not global_quota:
        assert client.put(content_url, headers=A, json=file_content(shas[loser])).is_success
    assert put_file(client, headers[loser], shas[loser], data[loser]).status_code == 204


@pytest.mark.parametrize("cap", ("text", "chunks"))
def test_large_extraction_keeps_download_but_skips_indexing(client, keyword_only, monkeypatch, cap):
    """Regression: secf_d33283e413b07ad7ff13829c."""
    if cap == "text":
        data = b"capmarker" + b"x" * moodle_files.MAX_TEXT_CHARS
    else:
        monkeypatch.setattr(moodle_files, "MAX_FILE_CHUNKS", 2)
        data = b"capmarker " + b"x" * (3 * moodle_files.chunks.MAX)
    sha = hashlib.sha256(data).hexdigest()
    assert client.put("/users/my-moodle/overview", headers=A, json=overview()).is_success
    assert client.put("/users/my-moodle/courses/1/content", headers=A, json=file_content(sha)).is_success
    assert put_file(client, A, sha, data).status_code == 204
    read_all()
    course = client.get("/users/my-moodle/courses/1", headers=A).json()
    assert course["sections"][0]["modules"][0]["files"][0]["text_status"] == "skipped"
    assert client.get("/users/my-moodle/search", headers=A, params={"q": "capmarker"}).json() == []
    assert client.get(f"/users/my-moodle/files/{sha}", headers=A).content == data


def test_file_upload_extract_and_search(client, keyword_only):
    data = b"Eigenvalues of a symmetric matrix are real.\n"
    sha = hashlib.sha256(data).hexdigest()
    client.put("/users/my-moodle/overview", headers=A, json=overview())
    put = client.put("/users/my-moodle/courses/1/content", headers=A, json=file_content(sha))
    assert (put.status_code, put.json()) == (200, {"files_missing": [sha]})
    assert put_file(client, A, sha, b"x").status_code == 422
    assert put_file(client, A, sha, data).status_code == 204
    assert client.put("/users/my-moodle/courses/1/content", headers=A, json=file_content(sha)).json() == {"files_missing": []}
    course = client.get("/users/my-moodle/courses/1", headers=A).json()
    assert course["sections"][0]["modules"][0]["files"][0]["text_status"] == "queued"

    read_all()
    course = client.get("/users/my-moodle/courses/1", headers=A).json()
    assert course["sections"][0]["modules"][0]["files"][0]["text_status"] == "read"
    hits = client.get("/users/my-moodle/search", headers=A, params={"q": "eigenvalues"}).json()
    assert [h["title"] for h in hits] == ["notes.txt"]
    assert "symmetric" in hits[0]["text"]
    assert client.get("/users/my-moodle/search", headers=B, params={"q": "eigenvalues"}).json() == []
    got = client.get(f"/users/my-moodle/files/{sha}", headers=A)
    assert got.content == data
    assert got.headers["content-disposition"].startswith("inline")
    assert client.get(f"/users/my-moodle/files/{sha}", headers=B).status_code == 404
    assert moodle_files.get_blob(U1, sha, max_bytes=len(data))[2] == data
    with pytest.raises(moodle_files.BlobTooLarge):
        moodle_files.get_blob(U1, sha, max_bytes=len(data) - 1)
    assert moodle_files.get_blob(U2, sha, max_bytes=0) is None
    unlisted = b"Nobody lists this file.\n"
    assert put_file(client, A, hashlib.sha256(unlisted).hexdigest(), unlisted).status_code == 404


@pytest.fixture
def keyword_only(monkeypatch):
    """Search by words alone: the test embedding is one vector for every text, which would make every piece a vector hit."""
    monkeypatch.setattr(moodle_files, "_embed_all", lambda queries: [])


def asking(user, groups=()):
    return SimpleNamespace(context=SimpleNamespace(innohassle_id=user, verified_study_groups=groups))


def test_moodle_deadlines_leave_out_mirrored_events_and_later_ones(client):
    now = int(time.time())
    day = 86400
    client.put("/users/my-moodle/overview", headers=A, json=overview(
        assignments=[{"course_id": 1, "items": [{"assignment_id": 1, "module_id": 5, "name": "HW", "due_at": now + 3 * day}]}],
        quizzes=[{"course_id": 1, "items": [{"quiz_id": 1, "module_id": 6, "name": "Quiz", "closes_at": now + 20 * day}]}],
        events=[
            {"event_id": 1, "course_id": 1, "name": "HW due", "event_type": "due", "module": "assign", "starts_at": now + 3 * day},
            {"event_id": 2, "course_id": 1, "name": "Lesson", "event_type": "open", "module": "lesson", "starts_at": now + 2 * day},
        ],
    ))
    result = moodle_tools.get_my_moodle.func(asking(U1), "deadlines")
    assert [i["kind"] for i in result["items"]] == ["event", "assignment"]
    assert result["total"] == 2
    first = datetime.now(settings.tz).date()
    assert result["range"] == [first.isoformat(), (first + timedelta(days=13)).isoformat()]
    assert moodle_tools.get_my_moodle.func(asking(U2), "deadlines")["error"].startswith("No Moodle data")


def test_a_group_reads_shared_materials_but_not_grades_or_hidden_modules(client, keyword_only, monkeypatch):
    monkeypatch.setattr(groups, "website_groups", lambda token: ["B24-SD-01"])
    due = int(time.time()) + 3 * 86400
    client.put("/users/my-moodle/overview", headers=A, json=overview(
        assignments=[{"course_id": 1, "items": [{"assignment_id": 1, "module_id": 5, "name": "HW", "due_at": due,
                                                 "submission_status": "submitted"}]}],
        grades=[{"course_id": 1, "items": [{"item_id": 1, "name": "G", "item_type": "mod", "grade": 9}]}],
    ))
    modules = [
        {"module_id": 5, "name": "Page", "module": "page", "html": "<p>Gradient descent converges</p>", "shareable": True},
        {"module_id": 6, "name": "Key", "module": "page", "html": "<p>Hidden answers key</p>", "shareable": False},
    ]
    client.put("/users/my-moodle/courses/1/content", headers=A,
               json={"sections": [{"section_id": 7, "name": "Week 1", "shareable": True, "modules": modules}]})
    read_all()

    seen = []
    shared = client.get("/users/my-moodle/search", headers=B, params={"q": "gradient"})
    seen.append(shared.text)
    [hit] = shared.json()
    assert hit["shared"] is True
    hidden = client.get("/users/my-moodle/search", headers=B, params={"q": "answers"})
    seen.append(hidden.text)
    assert hidden.json() == []

    ask = asking(U2, ("B24-SD-01",))
    deadlines = moodle_tools.get_my_moodle.func(ask, "deadlines")
    seen.append(json.dumps(deadlines))
    [item] = deadlines["items"]
    assert (item["kind"], item["shared"], item["submission_status"]) == ("assignment", True, None)
    grades = moodle_tools.get_my_moodle.func(ask, "grades")
    seen.append(json.dumps(grades))
    assert grades["items"] == []
    assert not any(U1 in text for text in seen)

    assert moodle_tools.get_my_moodle.func(asking(U2, ("B24-SD-02",)), "deadlines")["error"].startswith("No Moodle data")
    client.delete("/users/my-moodle", headers=A)
    assert client.get("/users/my-moodle/search", headers=B, params={"q": "gradient"}).json() == []


def test_moodle_exams_come_from_course_pages_and_hide_unshared(client, monkeypatch):
    monkeypatch.setattr(groups, "website_groups", lambda token: ["B24-SD-01"])
    client.put("/users/my-moodle/overview", headers=A, json=overview())
    title = "Week 15: Final exam (Thursday, December, 10)"
    modules = [
        {"module_id": 5, "name": "Examples", "module": "page", "html": "<p>Worked example</p>", "shareable": True},
        {"module_id": 6, "name": "Midterm key", "module": "page", "html": "<p>Answers</p>", "shareable": False},
        {"module_id": 8, "name": "Syllabus", "module": "page", "shareable": True,
         "html": "<p>" + "Lorem ipsum dolor. " * 200 + "</p><p>Retake on December 21 in room 106</p>"},
    ]
    section = {"section_id": 7, "name": title, "summary_html": "<p><b>Time</b>: 14:30</p><p><b>Place</b>: 108 &amp; 107</p>",
               "shareable": True, "modules": modules}
    announcement = {"discussion_id": 3, "title": "Final exam rooms", "html": "<p>Rooms 108 and 107</p>", "posted_at": int(time.time())}
    put = client.put("/users/my-moodle/courses/1/content", headers=A, json={"sections": [section], "announcements": [announcement]})
    assert put.status_code == 200

    items = moodle_tools.get_my_moodle.func(asking(U1), "exams")["items"]
    assert [(i["kind"], i["title"]) for i in items] == [
        ("section", title), ("module", "Midterm key"), ("module", "Syllabus"), ("announcement", "Final exam rooms")]
    assert "14:30" in items[0]["text"]
    assert "December 21" in items[2]["text"]
    assert isinstance(items[3]["posted"], str)

    shared = moodle_tools.get_my_moodle.func(asking(U2, ("B24-SD-01",)), "exams")["items"]
    assert "Midterm key" not in [i["title"] for i in shared]
    assert shared and all(i["shared"] is True for i in shared)


def test_course_chat_links_are_recorded_once(client):
    link = "https://t.me/+catixMoodleTest" + "A" * 8
    content = {"sections": [{
        "section_id": 1, "summary_html": f'<a href="{link}">chat</a>',
        "modules": [
            {"module_id": 2, "name": "Chat", "module": "url", "external_url": link.replace("t.me", "telegram.me")},
            {"module_id": 3, "name": "L", "module": "label", "html": "https://t.me/some_bot https://t.me/durov/1"},
        ],
    }]}

    def rows():
        with pg.connection() as conn:
            return conn.execute("SELECT link, owner, course FROM proposed_chats WHERE owner IN (%s, %s) "
                                "OR link LIKE 'https://t.me/+catixMoodleTest%%' ORDER BY owner", (U1, U2)).fetchall()

    assert client.put("/users/my-moodle/overview", headers=A, json=overview()).status_code == 200
    assert client.put("/users/my-moodle/courses/1/content", headers=A, json=content).status_code == 200
    assert rows() == [{"link": link, "owner": U1, "course": "Course one"}]

    assert client.put("/users/my-moodle/overview", headers=B, json=overview("b@innopolis.university")).status_code == 200
    assert client.put("/users/my-moodle/courses/1/content", headers=B, json=content).status_code == 200
    assert rows() == [{"link": link, "owner": U1, "course": "Course one"}, {"link": link, "owner": U2, "course": "Course one"}]


def test_proposals_merge_finders_and_a_hidden_link_stays_hidden(client, monkeypatch):
    from catix import moodle_chats

    monkeypatch.setattr(moodle_chats, "connected_links", lambda: [])
    monkeypatch.setattr(moodle_chats, "matches", lambda links: {})
    link = "https://t.me/+catixMoodleTest" + "B" * 8
    content = moodle_sync.MoodleCourseContentIn.model_validate({"sections": [{
        "section_id": 1, "summary_html": f'<a href="{link}">chat</a>', "modules": []}]})
    with pg.connection() as conn:
        for uid, name, study in ((U1, "Course one", ["b26-cse-01"]), (U2, "Course two", ["B26-CSE-02", "B26-CSE-01"])):
            conn.execute("INSERT INTO moodle_accounts (innohassle_id, moodle_user_id, study_groups) VALUES (%s, 1, %s) "
                         "ON CONFLICT (innohassle_id) DO UPDATE SET study_groups = excluded.study_groups", (uid, study))
            conn.execute("INSERT INTO moodle_courses (innohassle_id, course_id, fullname, shortname) VALUES (%s, 1, %s, %s) "
                         "ON CONFLICT (innohassle_id, course_id) DO UPDATE SET fullname = excluded.fullname", (uid, name, name))
    try:
        assert moodle_chats.record_chats(U1, 1, content) == 1
        assert moodle_chats.record_chats(U2, 1, content) == 1
        total, items = moodle_chats.proposals(0, 200)
        [item] = [i for i in items if i["link"] == link]
        assert item["finders"] == 2 and item["platform"] == "telegram"
        assert item["courses"] == ["Course one", "Course two"]
        assert item["study_groups"] == ["B26-CSE-01", "B26-CSE-02"]

        moodle_chats.dismiss(link)
        assert link not in [i["link"] for i in moodle_chats.proposals(0, 200)[1]]
        assert moodle_chats.record_chats("test-moodle-u3", 1, content) == 0
        assert link not in [i["link"] for i in moodle_chats.proposals(0, 200)[1]]
    finally:
        with pg.connection() as conn:
            conn.execute("DELETE FROM moodle_accounts WHERE innohassle_id IN (%s, %s)", (U1, U2))


def rt(user, groups=()):
    return SimpleNamespace(state={"messages": [], "sources": {}}, config={"configurable": {"thread_id": "t"}}, tool_call_id="x",
                           context=SimpleNamespace(innohassle_id=user, verified_study_groups=groups))


def payload(cmd):
    return json.loads(cmd.update["messages"][0].content)


def test_the_agent_finds_reads_and_sends_a_course_file(client, keyword_only):
    from catix.agent import sources

    data = b"Eigenvalues of a symmetric matrix are real.\n"
    sha = hashlib.sha256(data).hexdigest()
    client.put("/users/my-moodle/overview", headers=A, json=overview())
    content = page_content(files=[{"filename": "Lecture 5 eigenvalues.txt", "url": FILE_URL, "sha256": sha}])
    client.put("/users/my-moodle/courses/1/content", headers=A, json=content)
    assert put_file(client, A, sha, data).status_code == 204
    read_all()

    found = payload(moodle_tools.find_moodle_files.func(runtime=rt(U1), name="lecture"))
    [item] = found["files"]
    assert (item["text"], item["file"]) == ("read", sha[:12])
    assert item["path"].startswith("Course one › Week 1") and "contents" not in item
    assert payload(moodle_tools.find_moodle_files.func(runtime=rt(U1), name="nothing-like-it"))["total"] == 0

    cmd = moodle_tools.read_moodle_file.func(runtime=rt(U1), file=sha[:12])
    read = payload(cmd)
    assert "symmetric" in read["text"] and read["read"] == [1, 1]
    cited = sources.cite(f"Файл [{read['ref']}].", cmd.update["sources"]).sources[0]
    assert (cited.file.sha256, cited.file.filename) == (sha, "Lecture 5 eigenvalues.txt")
    assert payload(moodle_tools.read_moodle_file.func(runtime=rt(U2), file=sha[:12]))["error"].startswith("No such file")
    with pg.connection() as conn:
        assert pg.scalar(conn, "SELECT outline FROM moodle_blobs WHERE sha256 = %s", (sha,)) == []


def test_a_group_downloads_and_reads_shared_files_but_not_hidden_ones(client, keyword_only, monkeypatch):
    monkeypatch.setattr(groups, "website_groups", lambda token: ["B24-SD-01"])
    shared, hidden = b"Shared lecture notes.\n", b"Hidden answers key.\n"
    sha_a, sha_b = hashlib.sha256(shared).hexdigest(), hashlib.sha256(hidden).hexdigest()
    client.put("/users/my-moodle/overview", headers=A, json=overview())
    modules = [
        {"module_id": 5, "name": "Notes", "module": "resource", "shareable": True,
         "files": [{"filename": "shared.txt", "url": FILE_URL + "?a", "sha256": sha_a}]},
        {"module_id": 6, "name": "Key", "module": "resource", "shareable": False,
         "files": [{"filename": "key.txt", "url": FILE_URL + "?b", "sha256": sha_b}]},
    ]
    client.put("/users/my-moodle/courses/1/content", headers=A,
               json={"sections": [{"section_id": 7, "name": "Week 1", "shareable": True, "modules": modules}]})
    assert put_file(client, A, sha_a, shared).status_code == 204
    assert put_file(client, A, sha_b, hidden).status_code == 204
    read_all()

    got = client.get(f"/users/my-moodle/files/{sha_a}", headers=B)
    assert (got.status_code, got.content) == (200, shared)
    assert client.get(f"/users/my-moodle/files/{sha_b}", headers=B).status_code == 404

    cmd = moodle_tools.find_moodle_files.func(runtime=rt(U2, ("B24-SD-01",)))
    [item] = payload(cmd)["files"]
    assert (item["name"], item["shared"]) == ("shared.txt", True)
    assert U1 not in cmd.update["messages"][0].content
