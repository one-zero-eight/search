"""The conversations of the site's assistant (POST /ask/) in Postgres, tables api_chats and api_answers (db/schema.sql): whose
each chat is and its name, its answers as the client got them with the user's 👍/👎, and the checkpoint the agent's thread
of the chat goes on from. A chat is named by its first question until the model names it (agent/titles.py) or the user
renames it; the model never replaces the user's name. The agent's thread itself is in LangGraph's tables (AsyncPostgresSaver, api/ask.py `memory`).
A question whose answer waits for the user's decision on actions (api/ask.py) is kept in the chat as `waiting` until the decision
gives the answer or a new question drops it. A search made in the chat (POST /ask/search) is kept as a row of api_answers with `search` set; it does not move the agent's checkpoint.

The functions block: the API calls them with asyncio.to_thread.
"""

from collections.abc import Collection

from psycopg.types.json import Jsonb

from catix import personal_calendar
from catix.api import state
from catix.api.schemas import AskChat, AskChatHistory, AskResponses, SearchResponses, SignupOffer, SignupSelection
from catix.db import pg

TITLE_MAX = 200  # characters of the first question kept as the chat's title
LISTED = 100  # chats in GET /ask/chats
SEARCH_WORDS = 10  # the most words of a query that are searched


def thread_of(chat_id: str) -> str:
    """The agent's thread of the chat."""
    return f"api:{chat_id}"


def start(innohassle_id: str, question: str) -> str:
    """A new chat of the user, titled by its first question."""
    chat_id = state.new_id()
    with pg.connection() as conn:
        conn.execute(
            "INSERT INTO api_chats (chat_id, innohassle_id, title) VALUES (%s, %s, %s)",
            (chat_id, innohassle_id, question.strip()[:TITLE_MAX]),
        )
    return chat_id


def owner(chat_id: str) -> str | None:
    """The InNoHassle id of the chat's owner; None when there is no such chat."""
    with pg.connection() as conn:
        return pg.scalar(conn, "SELECT innohassle_id FROM api_chats WHERE chat_id = %s", (chat_id,))


def checkpoint(chat_id: str) -> str | None:
    """The checkpoint of the agent's thread after the chat's last answer; None before the first one."""
    with pg.connection() as conn:
        return pg.scalar(conn, "SELECT checkpoint FROM api_chats WHERE chat_id = %s", (chat_id,))


def needs_title(chat_id: str) -> bool:
    """Whether the chat is still named by its first question: neither the model nor the user has named it."""
    with pg.connection() as conn:
        return bool(pg.scalar(conn, "SELECT title_by = 'question' FROM api_chats WHERE chat_id = %s", (chat_id,)))


def save_answer(response: AskResponses, span_id: str | None, checkpoint: str | None, title: str | None = None) -> None:
    """Keep an answer in its chat (`response.chat_id`), with the root span of its trace (what a vote annotates) and the
    checkpoint of the agent's thread after it, which the next question goes on from. `title` is the model's name of the
    chat: it is taken only while the chat is named by its question."""
    kept = response.model_dump(mode="json", exclude={"messages", "feedback", "feedback_comment"})
    if response._signup_targets:
        kept['_signup_targets'] = response._signup_targets
    with pg.connection() as conn:
        conn.execute(
            "INSERT INTO api_answers (chat_id, ask_query_id, span_id, response) VALUES (%s, %s, %s, %s)",
            (response.chat_id, response.ask_query_id, span_id, Jsonb(kept)),
        )
        conn.execute(
            "UPDATE api_chats SET checkpoint = %s, waiting_checkpoint = NULL, waiting = NULL, updated_at = now() WHERE chat_id = %s",
            (checkpoint, response.chat_id),
        )
        if title:
            conn.execute(
                "UPDATE api_chats SET title = %s, title_by = 'model' WHERE chat_id = %s AND title_by = 'question'",
                (title[:TITLE_MAX], response.chat_id),
            )


def save_waiting(response: AskResponses, checkpoint: str, interrupts: list[dict]) -> None:
    """Keep a question whose answer waits for the user's decision on `response.approval`: the checkpoint the agent paused at
    and its interrupts ({id, actions}: how many decisions each wants). The chat's own checkpoint stays that of its last
    answer: a new question goes on from it, as if this one had not been asked."""
    kept = response.model_dump(mode="json", exclude={"messages", "feedback", "feedback_comment"})
    with pg.connection() as conn:
        conn.execute(
            "UPDATE api_chats SET waiting_checkpoint = %s, waiting = %s, updated_at = now() WHERE chat_id = %s",
            (checkpoint, Jsonb({"response": kept, "interrupts": interrupts}), response.chat_id),
        )


def save_search(response: AskResponses) -> None:
    """Keep a search made in the chat (`response.search`) as one of its turns. The agent's thread and the question waiting
    for a decision stay as they are: the next question shows the search to the agent (`searches_since_answer`)."""
    kept = response.model_dump(mode="json", exclude={"messages", "feedback", "feedback_comment"})
    with pg.connection() as conn:
        conn.execute("INSERT INTO api_answers (chat_id, response) VALUES (%s, %s)", (response.chat_id, Jsonb(kept)))
        conn.execute("UPDATE api_chats SET updated_at = now() WHERE chat_id = %s", (response.chat_id,))


def searches_since_answer(chat_id: str) -> list[tuple[int, SearchResponses]]:
    """(row id, the search) of the chat's searches made after its last answer of the assistant, the oldest first."""
    with pg.connection() as conn:
        rows = conn.execute(
            """SELECT id, response->'search' AS search FROM api_answers
               WHERE chat_id = %s AND jsonb_typeof(response->'search') = 'object'
                 AND id > coalesce((SELECT max(id) FROM api_answers WHERE chat_id = %s
                                    AND coalesce(jsonb_typeof(response->'search'), 'null') <> 'object'), 0)
               ORDER BY id""",
            (chat_id, chat_id),
        ).fetchall()
    return [(row["id"], SearchResponses(**row["search"])) for row in rows]


def waiting(chat_id: str) -> tuple[str, list[dict], AskResponses] | None:
    """(the checkpoint to resume, the interrupts, what the client got) of the chat's question waiting for a decision; None."""
    with pg.connection() as conn:
        row = conn.execute("SELECT waiting_checkpoint, waiting FROM api_chats WHERE chat_id = %s", (chat_id,)).fetchone()
    if row is None or not row["waiting_checkpoint"] or not row["waiting"]:
        return None
    return row["waiting_checkpoint"], row["waiting"]["interrupts"], AskResponses(**row["waiting"]["response"], messages=[])


def take_waiting(chat_id: str, checkpoint: str) -> bool:
    """Take the question waiting at `checkpoint` for the decision now made: it waits no more, whether the agent then answers
    or fails, so that an action is never done twice (a second decision, or the same one again after the client went away).
    False when it is not waiting there any more (decided by another request meanwhile)."""
    with pg.connection() as conn:
        return conn.execute(
            "UPDATE api_chats SET waiting_checkpoint = NULL, waiting = NULL WHERE chat_id = %s AND waiting_checkpoint = %s",
            (chat_id, checkpoint),
        ).rowcount > 0


def rename(chat_id: str, innohassle_id: str, title: str) -> AskChat | None:
    """The user's name of their chat, which the model does not replace; None when the chat is not theirs."""
    with pg.connection() as conn:
        row = conn.execute(
            """UPDATE api_chats SET title = %s, title_by = 'user' WHERE chat_id = %s AND innohassle_id = %s
               RETURNING chat_id, title, created_at, updated_at""",
            (title.strip()[:TITLE_MAX], chat_id, innohassle_id),
        ).fetchone()
    return None if row is None else AskChat(**row)


def delete(chat_id: str, innohassle_id: str) -> bool:
    """The user's chat goes with its answers and their votes (ON DELETE CASCADE); False when the chat is not theirs. The
    agent's thread of it is the caller's to delete (api/ask.py `delete_chat`)."""
    with pg.connection() as conn:
        return conn.execute("DELETE FROM api_chats WHERE chat_id = %s AND innohassle_id = %s", (chat_id, innohassle_id)).rowcount > 0


def of_user(innohassle_id: str, answering: Collection[str] = (), query: str = "") -> list[AskChat]:
    """The user's chats with an answer, waiting decision, bound upload or a question being answered (`answering`: the ids of
    the chats being answered now), most recently updated first. With `query`, only the chats where every word of it occurs in
    the title, a question or an answer (any order, any case, ё as е)."""
    words = query.lower().replace("ё", "е").split()[:SEARCH_WORDS]
    patterns = ["%" + w.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%" for w in words]
    found = (
        r""" AND (translate(lower(c.title), 'ё', 'е') LIKE %s ESCAPE '\'
                 OR EXISTS (SELECT 1 FROM api_answers s WHERE s.chat_id = c.chat_id
                            AND translate(lower(coalesce(s.response->>'query', '') || ' ' || coalesce(s.response->>'answer', '')), 'ё', 'е')
                                LIKE %s ESCAPE '\'))"""
        * len(patterns)
    )
    with pg.connection() as conn:
        rows = conn.execute(
            """SELECT chat_id, title, created_at, updated_at,
                      (SELECT count(*) FROM api_answers a WHERE a.chat_id = c.chat_id) AS answer_count
               FROM api_chats c
               WHERE innohassle_id = %s AND (c.waiting IS NOT NULL OR c.chat_id = ANY(%s)
                   OR EXISTS (SELECT 1 FROM api_answers a WHERE a.chat_id = c.chat_id)
                   OR EXISTS (SELECT 1 FROM api_attachments f WHERE f.chat_id = c.chat_id AND f.owner = c.innohassle_id))"""
            + found
            + " ORDER BY updated_at DESC LIMIT %s",
            (innohassle_id, list(answering), *[p for pattern in patterns for p in (pattern, pattern)], LISTED),
        ).fetchall()
    return [AskChat(**row, answering=row["chat_id"] in answering) for row in rows]


def history(chat_id: str, innohassle_id: str) -> AskChatHistory | None:
    """The chat with its answers, the oldest first; None when it is not the user's."""
    with pg.connection() as conn:
        chat = conn.execute(
            "SELECT chat_id, title, created_at, updated_at, waiting FROM api_chats WHERE chat_id = %s AND innohassle_id = %s",
            (chat_id, innohassle_id),
        ).fetchone()
        if chat is None:
            return None
        rows = conn.execute("SELECT response, feedback, comment FROM api_answers WHERE chat_id = %s ORDER BY id", (chat_id,)).fetchall()
    answers = [AskResponses(**row["response"], messages=[], feedback=row["feedback"], feedback_comment=row["comment"]) for row in rows]
    offers = [offer for item in answers for offer in item.calendar_events]
    added = personal_calendar.added_offers(f"ih:{innohassle_id}", [(offer.title, offer.starts_at) for offer in offers])
    for offer in offers:
        offer.added = (offer.title, offer.starts_at) in added
    pending = chat.pop("waiting")
    waiting_for = AskResponses(**pending["response"], messages=[]) if pending else None
    return AskChatHistory(**chat, answer_count=len(answers), answers=answers, waiting=waiting_for)


def asked(ask_query_id: str) -> tuple[str, str] | None:
    """(the InNoHassle id of the chat's owner, the root span of the answer's trace) of an answer; None when there is none."""
    with pg.connection() as conn:
        row = conn.execute(
            "SELECT c.innohassle_id, a.span_id FROM api_answers a JOIN api_chats c USING (chat_id) WHERE a.ask_query_id = %s",
            (ask_query_id,),
        ).fetchone()
    return None if row is None else (row["innohassle_id"], row["span_id"])


def _signup_row(conn, chat_id, owner, offer_id):
    """Ownership and serialization are in SQL, not a process-local click lock."""
    if conn.execute('SELECT chat_id FROM api_chats WHERE chat_id = %s AND innohassle_id = %s FOR UPDATE',
                    (chat_id, owner)).fetchone() is None:
        return None
    return conn.execute("""SELECT id, response FROM api_answers WHERE chat_id = %s
                           AND response->'signup_offers' @> %s ORDER BY id LIMIT 1 FOR UPDATE""",
                        (chat_id, Jsonb([{'id': offer_id}]))).fetchone()


def claim_signup(chat_id: str, owner: str, offer_id: str, selection: SignupSelection | None = None) -> tuple[SignupOffer, dict | None] | None:
    """Commit unknown before any I/O. A crashed/duplicate click never gets a target."""
    from catix.api.signup import UNKNOWN
    from catix.api.booking_offers import select

    with pg.connection() as conn:
        row = _signup_row(conn, chat_id, owner, offer_id)
        if row is None:
            return None
        response = row['response']
        item = next(item for item in response['signup_offers'] if item['id'] == offer_id)
        offer = SignupOffer(**item)
        target = response.get('_signup_targets', {}).get(offer_id)
        if offer.status != 'available' or target is None:
            return offer, None
        offer, target = select(offer, target, selection)
        item.update(offer.model_dump(mode='json'))
        response['_signup_targets'][offer_id] = target
        item.update(status='unknown', message=UNKNOWN)
        conn.execute('UPDATE api_answers SET response = %s WHERE id = %s', (Jsonb(response), row['id']))
        conn.execute('UPDATE api_chats SET updated_at = now() WHERE chat_id = %s', (chat_id,))
    return SignupOffer(**item), target


def finish_signup(chat_id: str, owner: str, result: SignupOffer) -> SignupOffer | None:
    """Persist the sole claimant's receipt, then read back the exact saved target."""
    with pg.connection() as conn:
        row = _signup_row(conn, chat_id, owner, result.id)
        if row is None:
            return None
        response = row['response']
        for index, item in enumerate(response['signup_offers']):
            if item['id'] == result.id:
                if item['status'] != 'unknown':
                    return SignupOffer(**item)
                response['signup_offers'][index] = result.model_dump(mode='json')
                break
        conn.execute('UPDATE api_answers SET response = %s WHERE id = %s', (Jsonb(response), row['id']))
        conn.execute('UPDATE api_chats SET updated_at = now() WHERE chat_id = %s', (chat_id,))
    with pg.connection() as conn:
        saved = conn.execute('SELECT response FROM api_answers WHERE id = %s', (row['id'],)).fetchone()
    if saved is None:
        return None
    return next(SignupOffer(**item) for item in saved['response']['signup_offers'] if item['id'] == result.id)


def signup_receipts(chat_id: str, owner: str) -> list[dict]:
    """Only server-maintained outcomes, never private arguments or credentials."""
    with pg.connection() as conn:
        rows = conn.execute('''SELECT a.response->'signup_offers' AS offers FROM api_answers a
                               JOIN api_chats c USING (chat_id) WHERE c.chat_id = %s AND c.innohassle_id = %s
                               ORDER BY a.id''', (chat_id, owner)).fetchall()
    return [{key: item.get(key) for key in ('id', 'service', 'title', 'booking_title', 'starts_at', 'ends_at', 'all_day', 'location', 'status', 'message')}
            for row in rows for item in row['offers'] or [] if item.get('status') in {'confirmed', 'refused', 'unknown'}]


def vote(ask_query_id: str, feedback: str, comment: str | None) -> None:
    """The user's 👍/👎 on an answer with what they said of it; it replaces the one before."""
    with pg.connection() as conn:
        conn.execute("UPDATE api_answers SET feedback = %s, comment = %s WHERE ask_query_id = %s", (feedback, comment, ask_query_id))
