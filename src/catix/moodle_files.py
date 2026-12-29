"""The course files the InNoHassle browser extension uploaded (api/moodle.py), their text and their search.

A file is stored once per distinct content (`moodle_blobs`, keyed by the sha256 of its bytes) however many students have it,
and is reachable only through a file occurrence whose owner proved possession by uploading it. The `moodle-files` thread of `catix-worker`
(worker/moodle_reader.py) claims a blob, reads its text in a sandboxed subprocess (moodle_file_reader.py: PDF text
layer, LibreOffice to PDF, LightOnOCR for scans and images), and cuts it into `moodle_blob_chunks` one piece-run per page; it also
cuts the course texts (`chunk_texts`) into the same table. The embeddings worker (`embed_batch`) embeds them. `search` looks
in the pieces of the user's course files and texts and of those their study group shares."""

import base64
import logging
import os
import re
import signal
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import groupby
from pathlib import Path
from typing import Literal

from psycopg.types.json import Jsonb

from catix import moodle_sync
from catix.db import pg
from catix.db.store import MAX_QUERIES, _combine, _embed_all, _rrf, _words
from catix.docs import chunks
from catix.docs import store as docs_store
from catix.moodle_file_reader import MAX_TEXT_CHARS, MAX_TEXT_PAGES, TEXT_LIMIT_NOTE
from catix.settings import settings

log = logging.getLogger("catix.moodle_files")

MAX_BYTES = 100 * 1024 * 1024
SUFFIXES = {
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".rtf": "application/rtf",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".odp": "application/vnd.oasis.opendocument.presentation",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
INLINE = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".txt", ".md"}  # shown in the browser; the rest are downloaded
READ_TIMEOUT = 1800  # seconds
PAGES_TIMEOUT = 180  # seconds to render page images (an Office file is converted to PDF first)
LEASE = timedelta(hours=2)
MAX_ATTEMPTS = 3
EMBED_BATCH = 32
TEXT_BATCH = 50
MAX_FILE_CHUNKS = 1000
CHUNK_HEADING_CHARS = 240
AWAY_EXIT = 75  # moodle_file_reader: the OCR server did not answer
OUTLINE_SUFFIXES = {".pdf", ".doc", ".docx", ".rtf", ".odt", ".ppt", ".pptx", ".odp", ".xls", ".xlsx", ".ods"}  # become a PDF


class OcrAway(RuntimeError):
    """The OCR server did not answer: the file is retried later and the attempt does not count."""


class ReadFailed(RuntimeError):
    pass


@dataclass
class Extracted:
    page_texts: list[tuple[int | None, str]] | None
    method: str
    pages: int
    skipped: str | None = None
    outline: list[dict] = field(default_factory=list)


def _run_reader(data: bytes, suffix: str, *extra: str, timeout: int = READ_TIMEOUT) -> dict:
    """Run moodle_file_reader.py in a subprocess without credentials (the bytes are untrusted) and return its JSON; it and its
    descendants (LibreOffice, the JVM, poppler) are killed when it ends."""
    import json

    process = None
    with tempfile.TemporaryDirectory(prefix="catix-moodle-file-") as work:
        try:
            env = {k: os.environ[k] for k in ("PATH", "LANG") if k in os.environ}
            env["TMPDIR"] = env["HOME"] = work  # LibreOffice needs a writable HOME
            env["DATABASE_URL"] = ""  # the docs modules it imports must not reach the corpus (nor .env: cwd is `work`)
            env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
            env["OCR_PARALLEL"] = str(settings.ocr_parallel)
            if settings.ocr_route:
                env["OCR_ROUTE"] = str(settings.ocr_route)
            env["OCR_MODEL"] = settings.ocr_model
            process = subprocess.Popen(
                [sys.executable, str(Path(__file__).with_name("moodle_file_reader.py")), suffix, *extra],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=env, cwd=work, start_new_session=True,
            )
            output, _ = process.communicate(data, timeout=timeout)
        except (subprocess.TimeoutExpired, OSError):
            raise ReadFailed("timed out or could not start") from None
        finally:
            if process is not None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
    if process.returncode == AWAY_EXIT:
        raise OcrAway
    if process.returncode:
        raise ReadFailed(f"reader exited with {process.returncode}")
    return json.loads(output)


def read_file(data: bytes, suffix: str) -> Extracted:
    """The text and outline of an uploaded file, read by moodle_file_reader.py in a subprocess."""
    result = _run_reader(data, suffix)
    pages = result["page_texts"]
    return Extracted(
        None if pages is None else [(p, t) for p, t in pages], result["method"], result["pages"], result.get("skipped"),
        result.get("outline") or [],
    )


def read_outline(data: bytes, suffix: str) -> list[dict]:
    """Only the outline (bookmarks) of an uploaded file, without reading its text."""
    return _run_reader(data, suffix, "outline")["outline"]


def render_pages(data: bytes, suffix: str, page_from: int, page_to: int) -> tuple[int, list[bytes]]:
    """(the file's page count, JPEG images of its pages page_from..page_to that exist), rendered by moodle_file_reader.py in its sandbox."""
    result = _run_reader(data, suffix, "pages", str(page_from), str(page_to), timeout=PAGES_TIMEOUT)
    return result["pages"], [base64.b64decode(image) for image in result["images"]]


def fill_outlines() -> tuple[int, int]:
    """Read the outline of the read files stored before outlines were kept (outline NULL), in the reader's sandbox and
    without reading their text again: (filled, failed). A file that fails stays NULL and is tried again next time."""
    with pg.connection() as conn:
        conn.execute(
            "UPDATE moodle_blobs SET outline = '[]' WHERE outline IS NULL AND status = 'done' AND NOT (suffix = ANY(%s))",
            (sorted(OUTLINE_SUFFIXES),),
        )
        todo = pg.column(conn, "SELECT sha256 FROM moodle_blobs WHERE outline IS NULL AND status = 'done' ORDER BY uploaded_at")
    filled = failed = 0
    for sha in todo:
        with pg.connection() as conn:
            row = conn.execute("SELECT suffix, data FROM moodle_blobs WHERE sha256 = %s AND outline IS NULL", (sha,)).fetchone()
        if row is None:
            continue
        try:
            outline = read_outline(bytes(row["data"]), row["suffix"])
        except (ReadFailed, OcrAway):
            failed += 1
            continue
        with pg.connection() as conn:
            conn.execute("UPDATE moodle_blobs SET outline = %s WHERE sha256 = %s AND outline IS NULL", (Jsonb(outline), sha))
        filled += 1
    return filled, failed


# ---- storage

def put_blob(innohassle_id: str, sha256: str, data: bytearray) -> Literal["ok", "not_listed", "type", "account_quota", "global_quota"]:
    """Record possession of a listed digest. The upload route has validated the digest against these bytes."""
    with pg.connection() as conn:
        if pg.scalar(conn, "SELECT 1 FROM moodle_accounts WHERE innohassle_id = %s FOR UPDATE", (innohassle_id,)) is None:
            return "not_listed"
        filename = pg.scalar(
            conn,
            "SELECT filename FROM moodle_files WHERE innohassle_id = %s AND sha256 = %s ORDER BY course_id, module_id, position LIMIT 1",
            (innohassle_id, sha256),
        )
        if filename is None:
            return "not_listed"
        suffix = Path(filename).suffix.lower()
        if suffix not in SUFFIXES:
            return "type"
        if pg.scalar(conn, "SELECT 1 FROM moodle_blob_grants WHERE innohassle_id = %s AND sha256 = %s", (innohassle_id, sha256)):
            return "ok"
        size = len(data)
        account = conn.execute(
            """SELECT count(*) AS files, coalesce(sum(b.size_bytes), 0) AS bytes
               FROM moodle_blob_grants g JOIN moodle_blobs b USING (sha256) WHERE g.innohassle_id = %s""",
            (innohassle_id,),
        ).fetchone()
        if account["files"] >= settings.moodle_upload_account_files or account["bytes"] + size > settings.moodle_upload_account_bytes:
            return "account_quota"
        moodle_sync.lock_blob_storage(conn)
        if pg.scalar(conn, "SELECT 1 FROM moodle_blobs WHERE sha256 = %s", (sha256,)) is None:
            total = conn.execute("SELECT count(*) AS files, coalesce(sum(size_bytes), 0) AS bytes FROM moodle_blobs").fetchone()
            if total["files"] >= settings.moodle_upload_global_files or total["bytes"] + size > settings.moodle_upload_global_bytes:
                return "global_quota"
            conn.execute("INSERT INTO moodle_blobs (sha256, suffix, size_bytes, data) VALUES (%s, %s, %s, %s)", (sha256, suffix, size, data))
        conn.execute("INSERT INTO moodle_blob_grants (innohassle_id, sha256) VALUES (%s, %s)", (innohassle_id, sha256))
        return "ok"


class BlobTooLarge(Exception):
    """The file is accessible but exceeds the requested transfer limit."""


def get_blob(
    innohassle_id: str, sha256: str, study_groups: Sequence[str] = (), *, max_bytes: int | None = None,
) -> tuple[str, str, bytes] | None:
    """Original bytes of an accessible file. An optional limit keeps oversized bytes out of the database response."""
    scopes = moodle_sync.scopes(innohassle_id, study_groups)
    if not scopes:
        return None
    with pg.connection() as conn:
        row = conn.execute(
            moodle_sync.SCOPE_CTE + """
            SELECT f.filename, b.suffix, CASE WHEN b.size_bytes > %(max)s THEN NULL ELSE b.data END AS data
            FROM s JOIN moodle_files f USING (innohassle_id, course_id)
            JOIN moodle_modules m USING (innohassle_id, course_id, module_id)
            JOIN moodle_blob_grants g USING (innohassle_id, sha256)
            JOIN moodle_blobs b ON b.sha256 = g.sha256
            WHERE f.sha256 = %(sha)s AND (s.own OR m.shareable)
            ORDER BY s.own DESC, s.course_id, f.module_id, f.position LIMIT 1""",
            {**moodle_sync.scope_arrays(scopes), "max": max_bytes, "sha": sha256},
        ).fetchone()
    if row is None:
        return None
    if row["data"] is None:
        raise BlobTooLarge
    return row["filename"], row["suffix"], bytes(row["data"])


# ---- the asker's files

@dataclass
class MoodleFile:
    sha256: str | None  # none: not offered (type or size): only its Moodle link
    filename: str
    course: str
    path: str  # Course › Section › Module › filename
    url: str
    size_bytes: int | None
    modified_at: datetime | None
    status: str  # moodle_sync.TEXT_STATUS values: not_offered, not_uploaded, queued, read, skipped, failed
    pages: int | None  # of the PDF (moodle_blobs.pages)
    note: str | None
    outline: list[dict] | None
    shared: bool
    ocr: bool = False  # its text was read by OCR (moodle_blobs.method "ocr (…)")

    @property
    def stored(self) -> bool:
        """The server has its bytes: the site can download it."""
        return self.status not in ("not_offered", "not_uploaded")


_FILES = moodle_sync.SCOPE_CTE + """
    SELECT * FROM (
        SELECT DISTINCT ON (coalesce(f.sha256, f.url)) s.own, mc.fullname AS course, sec.position AS sec_pos, m.position AS mod_pos,
               f.position AS file_pos, sec.name AS section, m.name AS module, f.filename, f.url, f.sha256, f.size_bytes,
               f.modified_at, b.status AS blob_status, b.pages, b.note, b.outline, coalesce(b.method LIKE 'ocr%%', false) AS ocr
        FROM s JOIN moodle_files f USING (innohassle_id, course_id)
        JOIN moodle_modules m USING (innohassle_id, course_id, module_id)
        JOIN moodle_sections sec ON sec.innohassle_id = s.innohassle_id AND sec.course_id = s.course_id AND sec.section_id = m.section_id
        JOIN moodle_courses mc ON mc.innohassle_id = s.innohassle_id AND mc.course_id = s.course_id
        LEFT JOIN moodle_blob_grants g ON (g.innohassle_id, g.sha256) = (f.innohassle_id, f.sha256)
        LEFT JOIN moodle_blobs b ON b.sha256 = g.sha256
        WHERE (s.own OR m.shareable){filters}
        ORDER BY coalesce(f.sha256, f.url), (b.sha256 IS NOT NULL) DESC, s.own DESC, s.course_id, f.module_id, f.position
    ) d ORDER BY d.course, d.sec_pos, d.mod_pos, d.file_pos"""


def files(found: list[moodle_sync.Scope], *, words: str | None = None, sha256: str | None = None) -> list[MoodleFile]:
    """The files of the scopes (a non-own scope: only files of a shareable module, as in search), once per distinct file, in
    course order. `words`: each must be in the file's name or its module's or section's; `sha256`: a hex prefix."""
    if not found:
        return []
    args: dict = moodle_sync.scope_arrays(found)
    filters = ""
    for i, word in enumerate(re.findall(r"\w+", words or "")[:8]):
        escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        args[f"w{i}"] = f"%{escaped}%"
        filters += f" AND concat_ws(' ', f.filename, m.name, sec.name) ILIKE %(w{i})s"
    if sha256:
        args["sha"] = sha256 + "%"
        filters += " AND f.sha256 LIKE %(sha)s"
    with pg.connection() as conn:
        rows = conn.execute(_FILES.format(filters=filters), args).fetchall()
    return [
        MoodleFile(
            r["sha256"], r["filename"], r["course"], " › ".join(p for p in (r["course"], r["section"], r["module"], r["filename"]) if p),
            r["url"], r["size_bytes"], r["modified_at"],
            moodle_sync.TEXT_STATUS["not_offered" if r["sha256"] is None else r["blob_status"]],
            r["pages"], r["note"], r["outline"], not r["own"], r["ocr"],
        )
        for r in rows
    ]


def file_pages(sha256: str) -> tuple[list[tuple[int, str]], bool]:
    """The text of a read file as (page, text) in page order, and whether it has real pages (.txt/.md pieces are numbered
    from 1). The caller has checked access."""
    with pg.connection() as conn:
        rows = conn.execute("SELECT seq, page, text FROM moodle_blob_chunks WHERE sha256 = %s ORDER BY seq", (sha256,)).fetchall()
    paged = all(r["page"] is not None for r in rows)
    pages = [
        (number, "\n\n".join(r["text"] for r in page))
        for number, page in groupby(rows, key=lambda r: r["page"] if r["page"] is not None else r["seq"] + 1)
    ]
    return pages, paged and bool(rows)


def page_images(sha256: str, page_from: int, page_to: int) -> tuple[int, list[bytes]] | None:
    """render_pages of a stored file; None when the server does not hold its bytes. The caller has checked access."""
    with pg.connection() as conn:
        row = conn.execute("SELECT suffix, data FROM moodle_blobs WHERE sha256 = %s", (sha256,)).fetchone()
    if row is None:
        return None
    return render_pages(bytes(row["data"]), row["suffix"], page_from, page_to)


def heads(shas: list[str]) -> dict[str, list[tuple[int, str]]]:
    """The start of each page's text of the files, for page titles."""
    if not shas:
        return {}
    found: dict[str, list[tuple[int, str]]] = {}
    with pg.connection() as conn:
        rows = conn.execute(
            """SELECT DISTINCT ON (sha256, page) sha256, page, left(text, 300) AS head FROM moodle_blob_chunks
               WHERE sha256 = ANY(%s::text[]) AND page IS NOT NULL ORDER BY sha256, page, seq""",
            (shas,),
        ).fetchall()
    for r in rows:
        found.setdefault(r["sha256"], []).append((r["page"], r["head"]))
    return found


GENERIC_TITLE = re.compile(r"^(?:слайд|slide|страница|page)\s*\d+$|^p\d+(?:\.pdf)?$", re.IGNORECASE)
SLIDE_PREFIX = re.compile(r"^(?:слайд|slide)\s*\d+\s*[:.\-–]\s*", re.IGNORECASE)
COUNTER = re.compile(r"^\d+(?:\s*/\s*\d+)?$")  # "3/34": a slide with only its number as text
CONTENTS_MAX = 40
CONTENTS_LEVELS = 2  # outline levels 0 and 1
TITLE_CHARS = 80


def _first_line(head: str) -> str | None:
    for line in head.splitlines():
        line = " ".join(line.split())
        if line and not COUNTER.match(line):
            return line[:TITLE_CHARS]
    return None


def _merged(marks: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    out: list[tuple[int, int, str]] = []
    for mark in marks:
        if out and out[-1][1] == mark[1] and out[-1][2].casefold() == mark[2].casefold():
            continue
        out.append(mark)
    return out


def contents_of(outline: list[dict] | None, heads: list[tuple[int, str]], last_page: int) -> dict:
    """The table of contents of a paged file: its outline cleaned of generic entries ("Слайд 5", "p0445") and "Slide N:"
    prefixes, else the titles of its pages (the first line of each). {} when neither gives two entries.
    {"contents": [{"title", "pages", "level"?}], "contents_from": "outline" | "page titles", "contents_cut"?: True}"""
    marks: list[tuple[int, int, str]] = []
    for entry in outline or []:
        level, page = entry.get("level", 0), entry.get("page", 0)
        if level >= CONTENTS_LEVELS or not 1 <= page <= last_page:
            continue
        title = SLIDE_PREFIX.sub("", " ".join(str(entry.get("title", "")).split()))[:TITLE_CHARS]
        if title and not GENERIC_TITLE.match(title):
            marks.append((page, level, title))
    marks = _merged(sorted(marks, key=lambda m: m[0]))
    source = "outline"
    if len(marks) < 2:
        marks = _merged([(p, 0, t) for p, h in sorted(heads) if (t := _first_line(h))])
        source = "page titles"
        if len(marks) < 2:
            return {}
    if len(marks) > CONTENTS_MAX:
        marks = [m for m in marks if m[1] == 0]
    entries = []
    for i, (start, level, title) in enumerate(marks):
        following = next((m[0] for m in marks[i + 1:] if m[1] <= level), None)
        end = last_page if following is None else max(start, following - 1)
        entry = {"title": title, "pages": str(start) if start == end else f"{start}–{end}"}
        if level == 1:
            entry["level"] = 1
        entries.append(entry)
    result: dict = {"contents": entries[:CONTENTS_MAX], "contents_from": source}
    if len(entries) > CONTENTS_MAX:
        result["contents_cut"] = True
    return result


def claim() -> dict | None:
    """The next blob to read (its lease is taken), None when none waits."""
    token = uuid.uuid4().hex
    with pg.connection() as conn:
        row = conn.execute(
            """UPDATE moodle_blobs SET status = 'claimed', token = %(t)s, lease_until = now() + %(lease)s, attempts = attempts + 1
               WHERE sha256 = (SELECT b.sha256 FROM moodle_blobs b
                               WHERE (status = 'pending' OR status = 'claimed' AND lease_until < now()) AND available_at <= now()
                               AND EXISTS (SELECT 1 FROM moodle_blob_grants g WHERE g.sha256 = b.sha256)
                               ORDER BY available_at, uploaded_at LIMIT 1 FOR UPDATE SKIP LOCKED)
               RETURNING sha256, suffix, data, attempts""",
            {"t": token, "lease": LEASE},
        ).fetchone()
    if row is None:
        return None
    return {**row, "data": bytes(row["data"]), "token": token}


def finish(job: dict, found: Extracted) -> bool:
    """Store the text of a claimed blob as pieces; False when the blob was collected or its lease lost meanwhile."""
    sha = job["sha256"]
    texts = found.page_texts or []
    skipped = found.skipped
    rows = []
    if not skipped and (len(texts) > MAX_TEXT_PAGES or sum(len(t) for _, t in texts) > MAX_TEXT_CHARS):
        skipped = TEXT_LIMIT_NOTE
    if not skipped and any(t and not t.isspace() for _, t in texts):
        with pg.connection() as conn:
            title = pg.scalar(
                conn,
                """SELECT f.filename FROM moodle_files f JOIN moodle_blob_grants g USING (innohassle_id, sha256)
                   WHERE f.sha256 = %s ORDER BY f.innohassle_id, f.course_id, f.module_id, f.position LIMIT 1""",
                (sha,),
            ) or sha
        for page, text in texts:  # a piece never spans two pages: one slide is one piece
            pieces = chunks.cut(text.replace("\x00", ""), heading_limit=CHUNK_HEADING_CHARS, index_citations=False)
            base = len(rows)
            if base + len(pieces) > MAX_FILE_CHUNKS:
                skipped = TEXT_LIMIT_NOTE
                rows.clear()
                break
            rows.extend((sha, base + c.seq, page, c.heading, c.text, c.search_text(title)) for c in pieces)
    status = "skipped" if skipped else "done"
    note = skipped or (None if rows else "no text")
    with pg.connection() as conn:
        updated = conn.execute(
            """UPDATE moodle_blobs SET status = %s, method = %s, pages = %s, note = %s, outline = %s, extracted_at = now(), token = NULL, lease_until = NULL
               WHERE sha256 = %s AND token = %s RETURNING 1""",
            (status, found.method or None, found.pages, note, Jsonb(found.outline), sha, job["token"]),
        ).fetchone()
        if updated is None:
            return False
        conn.execute("DELETE FROM moodle_blob_chunks WHERE sha256 = %s", (sha,))
        if rows:
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO moodle_blob_chunks (sha256, seq, page, heading, text, search_text) VALUES (%s, %s, %s, %s, %s, %s)",
                    rows,
                )
        return True


def chunk_texts(limit: int = TEXT_BATCH) -> int:
    """Cut up to `limit` course texts (module texts, section summaries, announcements) that are not yet pieces into
    `moodle_blob_chunks`; the number handled, 0 = none waited. One transaction."""
    with pg.connection() as conn:
        texts = conn.execute(
            """SELECT t.sha256, t.text, COALESCE(
                 (SELECT name FROM moodle_modules WHERE text_sha256 = t.sha256 LIMIT 1),
                 (SELECT name FROM moodle_sections WHERE summary_sha256 = t.sha256 LIMIT 1),
                 (SELECT title FROM moodle_announcements WHERE text_sha256 = t.sha256 LIMIT 1), '') AS title
               FROM moodle_texts t WHERE NOT t.chunked ORDER BY t.sha256 LIMIT %s FOR UPDATE OF t SKIP LOCKED""",
            (limit,),
        ).fetchall()
        if not texts:
            return 0
        rows = [
            (t["sha256"], i, c.heading, c.text, c.search_text(t["title"]))
            for t in texts
            for i, c in enumerate(chunks.cut(t["text"], heading_limit=CHUNK_HEADING_CHARS, index_citations=False))
        ]
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO moodle_blob_chunks (text_sha256, seq, page, heading, text, search_text) VALUES (%s, %s, NULL, %s, %s, %s)",
                rows,
            )
        conn.execute("UPDATE moodle_texts SET chunked = true WHERE sha256 = ANY(%s::text[])", ([t["sha256"] for t in texts],))
        return len(texts)


def fail(job: dict, away: bool, note: str) -> None:
    """A claimed blob that could not be read: `away` (the OCR server is down) is asked again soon without counting; else
    again later with a growing pause, and 'failed' after MAX_ATTEMPTS."""
    with pg.connection() as conn:
        if away:
            conn.execute(
                """UPDATE moodle_blobs SET status = 'pending', attempts = attempts - 1, available_at = now() + interval '60 seconds',
                          token = NULL, lease_until = NULL WHERE sha256 = %s AND token = %s""",
                (job["sha256"], job["token"]),
            )
        else:
            conn.execute(
                """UPDATE moodle_blobs SET status = CASE WHEN attempts >= %s THEN 'failed' ELSE 'pending' END,
                          available_at = now() + least(3600, 60 * 2 ^ (attempts - 1)) * interval '1 second',
                          note = %s, token = NULL, lease_until = NULL WHERE sha256 = %s AND token = %s""",
                (MAX_ATTEMPTS, note, job["sha256"], job["token"]),
            )


def embed_batch(size: int = EMBED_BATCH) -> int:
    """Embed one batch of queued pieces; 0 = the queue is empty. One transaction: a failure leaves them queued."""
    with pg.connection() as conn:
        rows = conn.execute(
            """SELECT c.id, c.search_text FROM moodle_blob_chunks c
               JOIN (SELECT chunk_id FROM moodle_blob_embedding_queue ORDER BY chunk_id LIMIT %s FOR UPDATE SKIP LOCKED) q
               ON q.chunk_id = c.id""",
            (size,),
        ).fetchall()
        if not rows:
            return 0
        docs_store.check_model(conn)
        vectors = pg.embed([r["search_text"] for r in rows])
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO moodle_blob_chunk_embeddings (chunk_id, embedding) VALUES (%s, %s)
                   ON CONFLICT (chunk_id) DO UPDATE SET embedding = excluded.embedding""",
                [(r["id"], v) for r, v in zip(rows, vectors, strict=True)],
            )
        conn.execute("DELETE FROM moodle_blob_embedding_queue WHERE chunk_id = ANY(%s::bigint[])", ([r["id"] for r in rows],))
        return len(rows)


# ---- search

@dataclass
class MoodleHit:
    chunk_id: int
    kind: Literal["file", "module", "section", "announcement"]
    course_id: int
    course: str
    path: str  # Course › Section › Module › file
    title: str
    url: str
    page: int | None
    heading: str
    text: str
    sha256: str | None  # the file's; none for course text
    shared: bool  # from the course of a member of the asker's study group
    relevance: float | None = None


_FILE_PIECES = moodle_sync.SCOPE_CTE + """
    SELECT c.id AS chunk_id, c.page, c.heading, c.text, c.sha256, x.course_id, x.own, x.course, x.section, x.module,
           x.filename, x.url
    FROM moodle_blob_chunks c
    JOIN LATERAL (
        SELECT s.course_id, s.own, mc.fullname AS course, sec.name AS section, m.name AS module, f.filename, f.url
        FROM s JOIN moodle_files f USING (innohassle_id, course_id)
        JOIN moodle_modules m USING (innohassle_id, course_id, module_id)
        JOIN moodle_sections sec ON sec.innohassle_id = s.innohassle_id AND sec.course_id = s.course_id AND sec.section_id = m.section_id
        JOIN moodle_courses mc ON mc.innohassle_id = s.innohassle_id AND mc.course_id = s.course_id
        JOIN moodle_blob_grants g ON g.innohassle_id = f.innohassle_id AND g.sha256 = f.sha256
        WHERE f.sha256 = c.sha256 AND (s.own OR m.shareable)
        ORDER BY s.own DESC, s.course_id, f.module_id, f.position LIMIT 1
    ) x ON true
    WHERE c.id = ANY(%(ids)s::bigint[])"""

_TEXT_PIECES = moodle_sync.SCOPE_CTE + """
    SELECT c.id AS chunk_id, c.heading, c.text, x.kind, x.course_id, x.own, mc.fullname AS course, x.section, x.title, x.url,
           x.section_pos, x.discussion_id
    FROM moodle_blob_chunks c
    JOIN LATERAL (
        SELECT * FROM (
            SELECT 'module' AS kind, 0 AS prio, s.innohassle_id AS owner, s.own, s.course_id, sec.name AS section, m.name AS title,
                   m.url, sec.position AS section_pos, NULL::bigint AS discussion_id, m.position AS pos
            FROM s JOIN moodle_modules m USING (innohassle_id, course_id)
            JOIN moodle_sections sec ON sec.innohassle_id = s.innohassle_id AND sec.course_id = s.course_id AND sec.section_id = m.section_id
            WHERE m.text_sha256 = c.text_sha256 AND (s.own OR m.shareable)
            UNION ALL
            SELECT 'section', 1, s.innohassle_id, s.own, s.course_id, sec.name, sec.name, NULL, sec.position, NULL, 0
            FROM s JOIN moodle_sections sec USING (innohassle_id, course_id)
            WHERE sec.summary_sha256 = c.text_sha256 AND (s.own OR sec.shareable)
            UNION ALL
            SELECT 'announcement', 2, s.innohassle_id, s.own, s.course_id, '', a.title, NULL, 0, a.discussion_id, a.position
            FROM s JOIN moodle_announcements a USING (innohassle_id, course_id)
            WHERE a.text_sha256 = c.text_sha256
        ) u ORDER BY u.own DESC, u.prio, u.course_id, u.pos LIMIT 1
    ) x ON true
    JOIN moodle_courses mc ON mc.innohassle_id = x.owner AND mc.course_id = x.course_id
    WHERE c.id = ANY(%(ids)s::bigint[])"""


def _file_hit(r: dict) -> MoodleHit:
    path = " › ".join(p for p in (r["course"], r["section"], r["module"], r["filename"]) if p)
    return MoodleHit(r["chunk_id"], "file", r["course_id"], r["course"], path, r["filename"], r["url"], r["page"], r["heading"],
                     r["text"], r["sha256"], not r["own"])


def _text_hit(r: dict) -> MoodleHit:
    course_url = f"{moodle_sync.MOODLE_URL}course/view.php?id={r['course_id']}"
    if r["kind"] == "module":
        parts, url = (r["course"], r["section"], r["title"]), r["url"] or course_url
    elif r["kind"] == "section":
        parts, url = (r["course"], r["section"]), f"{course_url}#section-{r['section_pos']}"
    else:
        parts, url = (r["course"], "Announcements", r["title"]), f"{moodle_sync.MOODLE_URL}mod/forum/discuss.php?d={r['discussion_id']}"
    return MoodleHit(r["chunk_id"], r["kind"], r["course_id"], r["course"], " › ".join(p for p in parts if p), r["title"], url, None,
                     r["heading"], r["text"], None, not r["own"])


def search(
    innohassle_id: str | None, queries: list[str], *, study_groups: Sequence[str] = (), course_ids: list[int] | None = None,
    limit: int = 8, rerank: bool = True,
) -> list[MoodleHit]:
    """The `limit` pieces of the asker's course files and course texts, and of those their study groups share, that answer
    the queries best (hybrid BM25 + vector, reranked). `course_ids`: only these courses. `rerank=False` returns the whole
    pool of candidates unscored, for a rerank over several sources together (db/rerank.py)."""
    queries = [q for q in dict.fromkeys(q.strip() for q in queries if q.strip()) if _words(q)][:MAX_QUERIES]
    if not queries or limit <= 0:
        return []
    found = moodle_sync.scopes(innohassle_id, study_groups, course_ids)
    if not found:
        return []
    arrays = moodle_sync.scope_arrays(found)
    with pg.connection() as conn:
        shas = pg.column(
            conn,
            moodle_sync.SCOPE_CTE + """ SELECT DISTINCT f.sha256 FROM s JOIN moodle_files f USING (innohassle_id, course_id)
               JOIN moodle_modules m USING (innohassle_id, course_id, module_id)
               JOIN moodle_blob_grants g USING (innohassle_id, sha256)
               WHERE (s.own OR m.shareable)""",
            arrays,
        )
        text_shas = pg.column(
            conn,
            moodle_sync.SCOPE_CTE + """ SELECT x.summary_sha256 FROM s JOIN moodle_sections x USING (innohassle_id, course_id)
               WHERE x.summary_sha256 IS NOT NULL AND (s.own OR x.shareable)
               UNION SELECT x.text_sha256 FROM s JOIN moodle_modules x USING (innohassle_id, course_id)
               WHERE x.text_sha256 IS NOT NULL AND (s.own OR x.shareable)
               UNION SELECT x.text_sha256 FROM s JOIN moodle_announcements x USING (innohassle_id, course_id)
               WHERE x.text_sha256 IS NOT NULL""",
            arrays,
        )
    fused = search_candidates(queries, shas, text_shas, limit, rerank)
    if not fused:
        return []
    with pg.connection() as conn:
        params = {**arrays, "ids": fused}
        found_hits = {r["chunk_id"]: _file_hit(r) for r in conn.execute(_FILE_PIECES, params).fetchall()}
        found_hits |= {r["chunk_id"]: _text_hit(r) for r in conn.execute(_TEXT_PIECES, params).fetchall()}
    hits = [found_hits[i] for i in fused if i in found_hits]
    if not rerank:
        return hits
    return rank_hits(queries, hits, limit)


def search_candidates(queries: list[str], shas: list[str], text_shas: list[str], limit: int, rerank: bool = True) -> list[int]:
    """Rank chunks only within the caller's already authorized file and course-text hashes."""
    if not shas and not text_shas:
        return []
    vectors = _embed_all(queries)
    n = settings.docs_search_candidates
    per_query = []
    with pg.connection() as conn:
        use_vectors = bool(vectors) and (
            pg.scalar(conn, "SELECT value FROM docs_meta WHERE key = 'embeddings_model'") == settings.embeddings_model)
        for i, query in enumerate(queries):
            bm25 = pg.column(
                conn,
                """SELECT id FROM moodle_blob_chunks
                   WHERE (search_text ||| %(q)s OR search_text::pdb.alias('search_text_en') ||| %(q)s)
                     AND (sha256 = ANY(%(s)s::text[]) OR text_sha256 = ANY(%(t)s::text[]))
                   ORDER BY pdb.score(id) DESC LIMIT %(n)s""",
                {"q": _words(query), "s": shas, "t": text_shas, "n": n},
            )
            nearest: list[int] = []
            if use_vectors:
                with conn.transaction():
                    conn.execute("SET LOCAL hnsw.iterative_scan = strict_order")
                    conn.execute("SELECT set_config('hnsw.ef_search', %s, true)", (str(settings.search_ef),))
                    nearest = pg.column(
                        conn,
                        """SELECT e.chunk_id FROM moodle_blob_chunk_embeddings e JOIN moodle_blob_chunks c ON c.id = e.chunk_id
                           WHERE (c.sha256 = ANY(%(s)s::text[]) OR c.text_sha256 = ANY(%(t)s::text[]))
                           ORDER BY e.embedding <=> %(v)s::vector LIMIT %(n)s""",
                        {"s": shas, "t": text_shas, "v": vectors[i], "n": n},
                    )
            per_query.append(_rrf(bm25, nearest))
    per_query = [scores for scores in per_query if scores]
    reranking = settings.reranker_route is not None and rerank
    return _combine(per_query, max(limit, settings.docs_rerank_candidates) if reranking or not rerank else limit, reserve=1)


def rerank_document(h: MoodleHit) -> str:
    return f"{h.path}\n{h.heading}\n{h.text[:settings.rerank_max_chars]}"


def rank_hits(queries: list[str], hits: list[MoodleHit], limit: int) -> list[MoodleHit]:
    """As db.docs._rerank: the best score over the queries orders the hits, the second best is their `relevance`."""
    if settings.reranker_route is None:
        return hits[:limit]
    if not hits:
        return hits
    documents = [rerank_document(h) for h in hits]
    queries = queries[:settings.rerank_queries]
    try:
        with ThreadPoolExecutor(max_workers=len(queries)) as executor:
            scores = list(executor.map(lambda q: pg.rerank(q, documents), queries))
    except Exception:  # noqa: BLE001 - search must keep working without the reranker
        log.warning("reranker server unavailable, keeping the hybrid ranking", exc_info=True)
        return hits[:limit]
    best = [max(per_query[i] for per_query in scores) for i in range(len(hits))]
    order = sorted(range(len(hits)), key=lambda i: best[i], reverse=True)[:limit]
    if settings.rerank_min_score is not None:
        order = [i for i in order if best[i] >= settings.rerank_min_score]
    for i, column in enumerate(zip(*scores)):
        hits[i].relevance = sorted(column, reverse=True)[1 if len(column) > 1 else 0]
    return [hits[i] for i in order]
