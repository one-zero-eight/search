"""The Telegram and MAX chats a Moodle course links to (its sections, modules, `url` modules' targets, announcements),
recorded in proposed_chats when the course is synced (api/moodle.py put_course_content), for the admins to look through."""
import logging
import re

from catix import chat_links, groups, userbot_config
from catix.db import pg
from catix.maxuserbot import state
from catix.moodle_sync import MoodleCourseContentIn

LINK_RE = re.compile(r"(?:https?://)?(?:www\.)?(t\.me|telegram\.me|max\.ru)/([A-Za-z0-9_+-]+(?:/[A-Za-z0-9_-]+)?)", re.ASCII)
log = logging.getLogger("catix.moodle_chats")


def links(content: MoodleCourseContentIn) -> list[str]:
    texts: list[str] = []
    for section in content.sections:
        texts.append(section.summary_html)
        for module in section.modules:
            texts.append(module.html)
            texts.append(module.external_url or "")
    texts.extend(a.html for a in content.announcements)
    found: dict[str, None] = {}
    for text in texts:
        for m in LINK_RE.finditer(text):
            candidate = f"{'max.ru' if m[1] == 'max.ru' else 't.me'}/{m[2]}"
            try:
                link = chat_links.normalize_link(candidate)
            except (ValueError, AssertionError):
                continue
            if link.startswith("https://t.me/") and not link.startswith("https://t.me/+") and link.lower().endswith("bot"):
                continue
            found.setdefault(link)
    return list(found)


def record_chats(owner: str, course_id: int, content: MoodleCourseContentIn) -> int:
    """Record the chats the course links to in proposed_chats; every finder is kept. A chat that is already connected and
    a link an admin hid or connected (handled_chat_links) are not recorded again; how many rows were new."""
    skip = set(connected_links())
    with pg.connection() as conn:
        skip.update(pg.column(conn, "SELECT link FROM handled_chat_links"))
    found = [link for link in links(content) if link not in skip]
    if not found:
        return 0
    with pg.connection() as conn:
        course = pg.scalar(conn, "SELECT fullname FROM moodle_courses WHERE innohassle_id = %s AND course_id = %s",
                           (owner, course_id)) or ""
        new = sum(conn.execute("INSERT INTO proposed_chats (link, owner, course) VALUES (%s, %s, %s) ON CONFLICT (link, owner) DO NOTHING",
                               (link, owner, course)).rowcount for link in found)
    log.info("moodle course %s: %d chat links, %d new", course_id, len(found), new)
    return new


def connected_links() -> list[str]:
    """The canonical links of the chats already on the admins' list (listened Telegram chats, enabled MAX sources). A
    private invitation cannot be matched to a Telegram chat unless it is the chat's stored link."""
    with pg.connection() as conn:
        telegram = conn.execute(
            "SELECT d.username, c.link FROM userbot_listen l LEFT JOIN userbot_dialogs d ON d.chat_id = l.chat_id "
            "LEFT JOIN chats c ON c.chat_id = l.chat_id").fetchall()
        max_ = conn.execute("SELECT c.link FROM max_sources m JOIN chats c ON c.chat_id = m.chat_id WHERE m.enabled").fetchall()
    candidates: list[str | None] = [f"https://t.me/{row['username']}" if row["username"] else None for row in telegram]
    candidates += [row["link"] for row in telegram] + [row["link"] for row in max_]
    return chat_links.canonical_links(candidates)


_NOT_HANDLED = "p.link <> ALL(%s) AND NOT EXISTS (SELECT 1 FROM handled_chat_links h WHERE h.link = p.link)"


def proposals(offset: int, limit: int) -> tuple[int, list[dict]]:
    """(total, the page of proposed chats grouped by link, with the finders' courses and study groups), the newest first,
    without the chats that are connected, hidden or handled."""
    connected = connected_links()
    with pg.connection() as conn:
        total = pg.scalar(conn, f"SELECT count(DISTINCT p.link) FROM proposed_chats p WHERE {_NOT_HANDLED}", (connected,)) or 0  # noqa: S608
        rows = conn.execute(
            "SELECT p.link, count(DISTINCT p.owner) AS finders, max(p.found_at) AS found_at, "
            "coalesce(array_agg(DISTINCT p.course) FILTER (WHERE p.course <> ''), '{}') AS courses, "
            "coalesce(array_agg(DISTINCT g) FILTER (WHERE g IS NOT NULL), '{}') AS study_groups "
            "FROM proposed_chats p LEFT JOIN moodle_accounts a ON a.innohassle_id = p.owner "
            "LEFT JOIN LATERAL unnest(a.study_groups) AS g ON true "
            f"WHERE {_NOT_HANDLED} "  # noqa: S608
            "GROUP BY p.link ORDER BY max(p.found_at) DESC, p.link OFFSET %s LIMIT %s",
            (connected, offset, limit),
        ).fetchall()
    found = matches([row["link"] for row in rows])
    items = []
    for row in rows:
        codes = {code for g in row["study_groups"] if (code := groups.normalize(g)) is not None}
        items.append({
            "link": row["link"], "platform": "max" if row["link"].startswith("https://max.ru/") else "telegram",
            "courses": sorted(row["courses"]), "finders": row["finders"], "study_groups": sorted(codes),
            "found_at": row["found_at"], "match_chat_id": found.get(row["link"]),
        })
    return total, items


def matches(links: list[str]) -> dict[str, str]:
    """Link -> id of a not-connected chat (Telegram dialog or MAX source) whose public username or stored link it is."""
    wanted = set(links)
    result: dict[str, str] = {}
    if not wanted:
        return result
    on = userbot_config.listened()
    dialogs = [d for d in userbot_config.dialogs() if d.chat_id not in on]
    stored: dict[int, str | None] = {}
    if dialogs:
        with pg.connection() as conn:
            rows = conn.execute("SELECT chat_id, link FROM chats WHERE chat_id = ANY(%s::bigint[])",
                                ([d.chat_id for d in dialogs],)).fetchall()
        stored = {r["chat_id"]: r["link"] for r in rows}
    for d in dialogs:
        for link in chat_links.canonical_links([f"https://t.me/{d.username}" if d.username else None, stored.get(d.chat_id)]):
            if link in wanted:
                result.setdefault(link, str(d.chat_id))
    for s in state.list_sources():
        if s["enabled"]:
            continue
        for link in chat_links.canonical_links([s["link"]]):
            if link in wanted:
                result.setdefault(link, str(s["chat_id"]))
    return result


def dismiss(link: str) -> None:
    """Hide the proposal for good; its rows stay."""
    with pg.connection() as conn:
        conn.execute("INSERT INTO handled_chat_links (link, chat_id) VALUES (%s, NULL) "
                     "ON CONFLICT (link) DO UPDATE SET chat_id = NULL, handled_at = now()", (link,))
