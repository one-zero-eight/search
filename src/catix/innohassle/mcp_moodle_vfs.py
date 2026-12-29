"""Read-only, account-scoped Moodle hierarchy for the public MCP server."""

import re
from dataclasses import dataclass

from fastmcp.exceptions import ToolError
from psycopg.errors import InvalidRegularExpression, QueryCanceled

from catix import moodle_files, moodle_sync
from catix.db import pg
from catix.db.store import _words

# IDs name occurrences, not blob hashes: the same bytes can occur in several modules.
_ID = re.compile(r"^(?:course:\d{1,18}|(?:section|module):\d{1,18}:\d{1,18}|file:\d{1,18}:\d{1,18}:\d{1,9})$")

_NODES = moodle_sync.SCOPE_CTE + """, nodes AS (
    SELECT 'course:' || s.course_id AS id, '/'::text AS parent, 'course' AS kind,
           mc.fullname AS name, mc.fullname AS path, s.course_id, NULL::bigint AS section_id,
           NULL::bigint AS module_id, NULL::integer AS file_pos, NULL::text AS sha256,
           NULL::text AS text_sha256, NULL::text AS url, NULL::bigint AS size_bytes,
           NULL::text AS blob_status, NULL::integer AS pages, NULL::text AS note,
           NULL::jsonb AS outline, false AS ocr, s.own, mc.fullname AS sort_course,
           -1 AS sec_pos, -1 AS mod_pos, -1 AS position
    FROM s JOIN moodle_courses mc USING (innohassle_id, course_id)
    UNION ALL
    SELECT 'section:' || s.course_id || ':' || sec.section_id, 'course:' || s.course_id,
           'section', sec.name, concat_ws(' › ', mc.fullname, sec.name), s.course_id, sec.section_id,
           NULL, NULL, NULL, sec.summary_sha256, NULL, NULL, NULL, NULL, NULL, NULL, false,
           s.own, mc.fullname, sec.position, -1, -1
    FROM s JOIN moodle_sections sec USING (innohassle_id, course_id)
    JOIN moodle_courses mc ON mc.innohassle_id = s.innohassle_id AND mc.course_id = s.course_id
    WHERE s.own OR sec.shareable
    UNION ALL
    SELECT 'module:' || s.course_id || ':' || m.module_id, 'section:' || s.course_id || ':' || sec.section_id,
           'module', m.name, concat_ws(' › ', mc.fullname, sec.name, m.name), s.course_id, sec.section_id,
           m.module_id, NULL, NULL, m.text_sha256, m.url, NULL, NULL, NULL, NULL, NULL, false,
           s.own, mc.fullname, sec.position, m.position, -1
    FROM s JOIN moodle_modules m USING (innohassle_id, course_id)
    JOIN moodle_sections sec ON sec.innohassle_id = s.innohassle_id AND sec.course_id = s.course_id AND sec.section_id = m.section_id
    JOIN moodle_courses mc ON mc.innohassle_id = s.innohassle_id AND mc.course_id = s.course_id
    WHERE s.own OR (sec.shareable AND m.shareable)
    UNION ALL
    SELECT 'file:' || s.course_id || ':' || m.module_id || ':' || f.position,
           'module:' || s.course_id || ':' || m.module_id, 'file', f.filename,
           concat_ws(' › ', mc.fullname, sec.name, m.name, f.filename), s.course_id, sec.section_id,
           m.module_id, f.position, f.sha256, NULL, f.url, f.size_bytes, b.status, b.pages, b.note, b.outline,
           coalesce(b.method LIKE 'ocr%%', false), s.own, mc.fullname, sec.position, m.position, f.position
    FROM s JOIN moodle_files f USING (innohassle_id, course_id)
    JOIN moodle_modules m USING (innohassle_id, course_id, module_id)
    JOIN moodle_sections sec ON sec.innohassle_id = s.innohassle_id AND sec.course_id = s.course_id AND sec.section_id = m.section_id
    JOIN moodle_courses mc ON mc.innohassle_id = s.innohassle_id AND mc.course_id = s.course_id
    LEFT JOIN moodle_blob_grants g ON (g.innohassle_id, g.sha256) = (f.innohassle_id, f.sha256)
    LEFT JOIN moodle_blobs b ON b.sha256 = g.sha256
    WHERE s.own OR (sec.shareable AND m.shareable)
) """
_ORDER = "sort_course, course_id, sec_pos, mod_pos, position, id"
_GLOB_TO_LIKE = str.maketrans({"*": "%", "?": "_", "%": r"\%", "_": r"\_", "\\": r"\\"})
_TEXT_PAGE_CHARS = 12_000
_REGEX_TIMEOUT_MS = 2_000


@dataclass(frozen=True)
class Scope:
    nodes: list[moodle_sync.Scope]
    parent: str
    course: int | None = None
    section: int | None = None
    module: int | None = None
    file_pos: int | None = None

    def params(self) -> dict:
        return {**moodle_sync.scope_arrays(self.nodes), "parent": self.parent, "course": self.course,
                "section": self.section, "module": self.module, "file_pos": self.file_pos}


def scope(uid: str, groups: tuple[str, ...], node: str) -> Scope:
    """Resolve an ID against the caller's current access; no owner's identity is exposed."""
    found = moodle_sync.scopes(uid, groups)
    if node == "/":
        return Scope(found, node)
    match = _ID.fullmatch(node)
    if not match:
        raise ToolError("Invalid Moodle ID: use / or an id returned by moodle_ls.")
    parts = node.split(":")
    kind, course = parts[0], int(parts[1])
    selected = [s for s in found if s.course_id == course]
    if not selected:
        raise ToolError("No accessible Moodle item with that ID.")
    result = Scope(selected, node, course,
                   int(parts[2]) if kind == "section" else None,
                   int(parts[2]) if kind in ("module", "file") else None,
                   int(parts[3]) if kind == "file" else None)
    with pg.connection() as conn:
        exists = conn.execute(_NODES + "SELECT 1 FROM nodes WHERE id = %(parent)s", result.params()).fetchone()
    if not exists:
        raise ToolError("No accessible Moodle item with that ID.")
    return result


def _subtree(selected: Scope, prefix: str = "") -> str:
    if selected.file_pos is not None:
        return f"{prefix}id = %(parent)s"
    if selected.module is not None:
        return f"{prefix}course_id = %(course)s AND {prefix}module_id = %(module)s"
    if selected.section is not None:
        return f"{prefix}course_id = %(course)s AND {prefix}section_id = %(section)s"
    if selected.course is not None:
        return f"{prefix}course_id = %(course)s"
    return "true"


def _item(row: dict) -> dict:
    course_url = f"{moodle_sync.MOODLE_URL}course/view.php?id={row['course_id']}"
    url = row["url"] or (f"{course_url}#section-{row['sec_pos']}" if row["kind"] == "section" else course_url)
    item = {"id": row["id"], "parent": row["parent"], "kind": row["kind"], "name": row["name"],
            "path": row["path"], "shared": not row["own"], "url": url}
    if row["kind"] == "file":
        item.update(size_bytes=row["size_bytes"], pages=row["pages"],
                    status=moodle_sync.TEXT_STATUS["not_offered" if row["sha256"] is None else row["blob_status"]])
    elif row["kind"] in ("section", "module"):
        item["has_text"] = row["text_sha256"] is not None
    return item


def listing(selected: Scope, recursive: bool, cursor: int, limit: int, kind: str | None, glob: str | None) -> dict:
    where = f"({_subtree(selected)}) AND id <> %(parent)s" if recursive else "parent = %(parent)s"
    params = selected.params() | {"kind": kind, "limit": limit + 1, "offset": cursor}
    if glob is not None:
        where += " AND name ILIKE %(glob)s"
        params["glob"] = glob.translate(_GLOB_TO_LIKE)
    with pg.connection() as conn:
        rows = conn.execute(_NODES + f"SELECT * FROM nodes WHERE {where} AND (%(kind)s::text IS NULL OR kind = %(kind)s) "
                            f"ORDER BY {_ORDER} LIMIT %(limit)s OFFSET %(offset)s", params).fetchall()
    return {"id": selected.parent, "entries": [_item(row) for row in rows[:limit]],
            "next_cursor": cursor + limit if len(rows) > limit else None}


def read_text(selected: Scope, cursor: int) -> dict:
    """Read synced Markdown independently of whether it has been indexed for search."""
    if not (selected.parent.startswith(("section:", "module:"))):
        raise ToolError("Expected a section or module ID; use read_moodle_file for files.")
    params = selected.params() | {"start": cursor + 1, "length": _TEXT_PAGE_CHARS + 1}
    with pg.connection() as conn:
        row = conn.execute(_NODES + """
            SELECT n.*, substring(t.text FROM %(start)s::integer FOR %(length)s) AS body
            FROM nodes n LEFT JOIN moodle_texts t ON t.sha256 = n.text_sha256
            WHERE n.id = %(parent)s
        """, params).fetchone()
    if row is None:
        raise ToolError("No accessible Moodle item with that ID.")
    body = row["body"] or ""
    return {**_item(row), "text": body[:_TEXT_PAGE_CHARS],
            "next_cursor": cursor + _TEXT_PAGE_CHARS if len(body) > _TEXT_PAGE_CHARS else None}


def file(selected: Scope) -> moodle_files.MoodleFile:
    if selected.file_pos is None:
        raise ToolError("Expected a file ID from moodle_ls or moodle_search.")
    with pg.connection() as conn:
        row = conn.execute(_NODES + "SELECT * FROM nodes WHERE id = %(parent)s", selected.params()).fetchone()
    if not row:
        raise ToolError("No accessible Moodle item with that ID.")
    return moodle_files.MoodleFile(row["sha256"], row["name"], row["sort_course"], row["path"], row["url"],
                                   row["size_bytes"], None,
                                   moodle_sync.TEXT_STATUS["not_offered" if row["sha256"] is None else row["blob_status"]],
                                   row["pages"], row["note"], row["outline"], not row["own"], row["ocr"])


def _matching_chunks(selected: Scope, query: str, mode: str, cursor: int, limit: int) -> dict:
    params = selected.params() | {"query": query, "limit": limit + 1, "offset": cursor}
    where = _subtree(selected, "n.")
    regex = mode == "regex"
    predicate = "c.text ~* %(query)s" if regex else "strpos(lower(c.text), lower(%(query)s)) > 0"
    sql = _NODES + f"""
        SELECT n.*, c.page, c.heading, c.text
        FROM nodes n JOIN moodle_blob_chunks c ON
          (n.kind = 'file' AND n.blob_status IS NOT NULL AND n.sha256 = c.sha256
           OR n.kind IN ('section', 'module') AND n.text_sha256 = c.text_sha256)
        WHERE ({where}) AND {predicate}
        ORDER BY n.sort_course, n.course_id, n.sec_pos, n.mod_pos, n.position, n.id, c.id LIMIT %(limit)s OFFSET %(offset)s
    """
    try:
        with pg.connection() as conn:
            if regex:
                with conn.transaction():
                    conn.execute("SELECT set_config('statement_timeout', %s, true)", (f"{_REGEX_TIMEOUT_MS}ms",))
                    # Validate even when there are no indexed chunks in this scope.
                    conn.execute("SELECT '' ~* %s", (query,))
                    rows = conn.execute(sql, params).fetchall()
            else:
                rows = conn.execute(sql, params).fetchall()
    except InvalidRegularExpression:
        raise ToolError("Invalid PostgreSQL regular expression.") from None
    except QueryCanceled:
        if not regex:
            raise
        raise ToolError("Regular expression search timed out; narrow the Moodle scope or simplify the pattern.") from None
    matches = [{**_item(row), "page": row["page"], "heading": row["heading"], "text": row["text"]} for row in rows[:limit]]
    return {"mode": mode, "matches": matches, "next_cursor": cursor + limit if len(rows) > limit else None,
            "note": "Only indexed, extracted text is searched; a match is a chunk, not an individual occurrence."}


def search(selected: Scope, query: str, mode: str, cursor: int, limit: int) -> dict:
    if mode != "hybrid":
        return _matching_chunks(selected, query, mode, cursor, limit)
    params = selected.params()
    where = _subtree(selected, "n.")
    with pg.connection() as conn:
        hashes = conn.execute(_NODES + f"SELECT DISTINCT n.sha256, n.text_sha256 FROM nodes n WHERE ({where}) "
                              "AND (n.blob_status IS NOT NULL OR n.text_sha256 IS NOT NULL)", params).fetchall()
    queries = [query.strip()] if _words(query) else []
    if not queries:
        return {"mode": mode, "matches": [], "next_cursor": None}
    shas = list({r["sha256"] for r in hashes if r["sha256"]})
    text_shas = list({r["text_sha256"] for r in hashes if r["text_sha256"]})
    ids = moodle_files.search_candidates(queries, shas, text_shas, limit)
    if not ids:
        return {"mode": mode, "matches": [], "next_cursor": None}
    with pg.connection() as conn:
        rows = conn.execute(_NODES + f"""
            SELECT DISTINCT ON (c.id) n.*, c.id AS chunk_id, c.page, c.heading, c.text
            FROM nodes n JOIN moodle_blob_chunks c ON
              (n.kind = 'file' AND n.blob_status IS NOT NULL AND n.sha256 = c.sha256
               OR n.kind IN ('section', 'module') AND n.text_sha256 = c.text_sha256)
            WHERE ({where}) AND c.id = ANY(%(ids)s::bigint[])
            ORDER BY c.id, n.own DESC, n.id
        """, params | {"ids": ids}).fetchall()
    by_id = {r["chunk_id"]: r for r in rows}
    hits = []
    for chunk_id in ids:
        if chunk_id not in by_id:
            continue
        row = by_id[chunk_id]
        hits.append(moodle_files.MoodleHit(chunk_id, row["kind"], row["course_id"], row["sort_course"], row["path"],
                                          row["name"], row["url"] or "", row["page"], row["heading"], row["text"],
                                          row["sha256"], not row["own"]))
    ranked = moodle_files.rank_hits(queries, hits, limit)
    return {"mode": mode, "matches": [{**_item(by_id[h.chunk_id]), "page": h.page, "heading": h.heading,
                                          "text": h.text[:1500]} for h in ranked], "next_cursor": None,
            "note": "Ranked results are not exhaustive; use literal mode for exact matches."}
