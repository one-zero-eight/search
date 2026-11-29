"""Study groups of chats and of users: who sees what.

Every chat belongs to one group (a code like B26-CSE-01) and starts in `all`. Administrators configure
chat groups through the bot; the website verifies a user's study groups (website_groups).
A user of group `all` (the default) is answered from the chats of group
`all` only; a user of another group from the chats of `all` and of their own group. A chat of a group is never searched for a
user of another group, and the model cannot change that: the scope is worked out here, in code, from the user's key.
Telegram administration configures both Telegram and passive MAX account sources.
"""

import logging
import re

import httpx

from catix.innohassle import client as innohassle
from catix.db import pg

log = logging.getLogger("catix.groups")

ALL = "all"
MAX_CHAT_BASE = 2 * 10**15  # Legacy MAX Bot API archive namespace; userbot identities use a separate base.
CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")



def normalize(code: str) -> str | None:
    """`all` in lower case, other codes in upper case (B26-cse-01 = B26-CSE-01); None if it is not a valid code."""
    code = code.strip()
    if not CODE_RE.match(code):
        return None
    return ALL if code.lower() == ALL else code.upper()




def set_chat_group(chat_id: int, code: str) -> None:
    with pg.connection() as conn:
        conn.execute("UPDATE chats SET group_code = %s WHERE chat_id = %s", (code, chat_id))


def website_groups(token: str | None) -> list[str]:
    """Fresh verified memberships for the website; no Telegram or manual fallback."""
    if not token:
        return []
    try:
        return innohassle.my_student_groups(token)
    except (httpx.HTTPError, innohassle.ServiceError, ValueError):
        # Upstream diagnostics may contain credentials or private response bodies.
        log.warning("Website study group verification unavailable; group sources denied")
        return []


def website_chat_ids(verified_groups: list[str]) -> set[int]:
    """Website access uses verified memberships only, including legacy group chats."""
    with pg.connection() as conn:
        return set(pg.column(conn,
            """SELECT chat_id FROM chats
               WHERE NOT max_legacy_archived
                 AND ((group_code = 'all' AND NOT requires_verified_group)
                      OR (group_code <> 'all' AND group_code = ANY(%s)))""", (verified_groups,)))


def known_codes() -> list[str]:
    """Return all first, then codes in use ordered by popularity and code."""
    with pg.connection() as conn:
        used = pg.column(conn, "SELECT group_code FROM chats WHERE group_code <> %s GROUP BY 1 ORDER BY count(*) DESC, 1", (ALL,))
    return [ALL, *used]
