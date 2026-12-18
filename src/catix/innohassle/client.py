"""Thin client for the InNoHassle API gateway (https://api.innohassle.ru).

Clubs, events, maps, the timetable and the music room's bookings are public; the service token (scope `users`) is sent only
to the users endpoint. What is the user's own (their schedule, bookings, enrolments) is asked with the user's own token,
which only the site has (api/auth.py): those calls are never cached, and the token is never kept. What is the same for
everybody is kept in the shared cache (common/cache.py) for settings.innohassle_cache_ttl."""

import math
import re
from datetime import date, datetime
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from catix.common import cache, http_tracing
from catix.innohassle.identifiers import validate_calendar_alias, validate_outlook_id, validate_room_id
from catix.settings import settings


def _http_client(base_url: str, *, timeout: float = 20, backend: str = "innohassle", **kwargs) -> httpx.Client:
    """Shared connections, never shared user sessions or redirected credentials."""
    return http_tracing.Client(backend=backend, base_url=base_url, timeout=httpx.Timeout(timeout, connect=5),
                               follow_redirects=False, cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])), **kwargs)


_client = _http_client(str(settings.innohassle_api), timeout=30)


BOOKINGS_TTL = 30  # seconds: public timetable only; availability and writes bypass it


def _url(path: str) -> str:
    """Resolve fixed service paths against operator configuration, never model input."""
    if path.startswith("/events/v1/") and settings.innohassle_events_api is not None:
        return str(settings.innohassle_events_api).rstrip("/") + "/" + path.removeprefix("/events/v1/")
    if path.startswith("/clubs/v0/") and settings.innohassle_clubs_api is not None:
        return str(settings.innohassle_clubs_api).rstrip("/") + "/" + path.removeprefix("/clubs/v0/")
    return path.lstrip("/")


def _get(path: str, *, params: dict | None = None, as_text: bool = False, ttl: int | None = None) -> Any:
    url = _client.build_request("GET", _url(path)).url

    def load() -> Any:
        resp = _client.get(url, params=params)
        resp.raise_for_status()
        return resp.text if as_text else resp.json()

    key = f"innohassle:{url}?{urlencode(sorted((params or {}).items()))}"
    return cache.cached(key, settings.innohassle_cache_ttl if ttl is None else ttl, load)


def clubs() -> list[dict]:
    return _get("/clubs/v0/clubs/")


def club_leaders() -> dict[str, dict | None]:
    """Mapping leader innohassle_id -> leader (name, email, telegram_alias) or None."""
    return _get("/clubs/v0/leaders/")


def events(start: datetime, end: datetime) -> list[dict]:
    """The published university events (InNoHassle Events) starting between `start` and `end`: name, start, duration,
    place, hosts and how to enrol; without their descriptions (`event`)."""
    return _get("/events/v1/events/", params={"from": start.isoformat(), "to": end.isoformat()})


def event(event_id: str, *, fresh: bool = False) -> dict:
    """One published event; exact detail reads bypass shared cached values."""
    if not isinstance(event_id, str) or not re.fullmatch(r"[0-9a-f]{24}", event_id):
        raise ValueError("Invalid event identifier.")
    path = f"/events/v1/events/{event_id}"
    if fresh:
        return _check_response(_client.get(_url(path))).json()
    return _get(path)


def search_areas(query: str) -> list[dict]:
    return _get("/maps/v0/scenes/areas/search", params={"query": query})


def scenes() -> list[dict]:
    return _get("/maps/v0/scenes/")


def timetable() -> dict:
    """The official timetable of the current term (Schedule Assistant): the term and its blocks, the rooms, the
    instructors, the student groups and the courses with their weekly classes and the changes made to them."""
    return _get("/schedule-assistant/v0/timetable")


def music_room_bookings(day: date, *, fresh: bool = False) -> list[dict]:
    """Public occupied intervals; bypass shared cache for availability and writes."""
    path, parameters = "/music-room/v0/bookings/daily_bookings", {"date": day.isoformat()}
    if fresh:
        return _check_response(_client.get(path.lstrip("/"), params=parameters)).json()
    return _get(path, params=parameters, ttl=BOOKINGS_TTL)


def event_groups(*, fresh: bool = False) -> list[dict]:
    """All schedule groups (academic groups, electives, sport, ...) with aliases and names."""
    if fresh:
        data = _client.get("schedule/v0/event-groups/").raise_for_status().json()
    else:
        data = _get("/schedule/v0/event-groups/")
    if not isinstance(data, dict) or not isinstance(data.get("event_groups"), list):
        raise ValueError("Unreadable calendar catalogue.")
    return data["event_groups"]


def group_schedule_ics(alias: str) -> str:
    # The endpoint requires a user_id but serves the same public calendar for any value.
    return _get(
        f"/schedule/v0/{alias}.ics",
        params={"user_id": 0, "export_type": "group"},
        as_text=True,
    )


# ---- as the user, with their token ----------------------------------------------------------------------------


class ServiceError(Exception):
    """An InNoHassle service refused a request made as the user; `detail` is what it said."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"{status}: {detail}")
        self.status, self.detail = status, detail


def _detail(resp: httpx.Response) -> str:
    """What a service said of a refused request: FastAPI's `detail` (a text or a list of validation errors), or its text."""
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:300] or resp.reason_phrase
    detail = body.get("detail", body) if isinstance(body, dict) else body
    if isinstance(detail, list):
        return "; ".join(str(d.get("msg", d)) if isinstance(d, dict) else str(d) for d in detail)[:300]
    return str(detail)[:300]


def _check_response(resp: httpx.Response) -> httpx.Response:
    if 300 <= resp.status_code < 400:
        raise httpx.HTTPStatusError("API redirects are refused.", request=resp.request, response=resp)
    if resp.request.method not in {"GET", "HEAD", "OPTIONS"} and (resp.status_code == 408 or resp.status_code >= 500):
        # These are not definite domain refusals: the mutation may have committed.
        # Escape legacy ServiceError handlers; MCP reports an unknown outcome without retrying.
        raise httpx.HTTPStatusError("The API mutation outcome is unknown.", request=resp.request, response=resp)
    if resp.status_code >= 400:
        raise ServiceError(resp.status_code, _detail(resp))
    return resp


def _as_user(method: str, path: str, token: str, *, params: dict | None = None, json: dict | None = None) -> httpx.Response:
    resp = _client.request(method, _url(path), params=params, json=json, headers={"Authorization": f"Bearer {token}"},
                           timeout=httpx.Timeout(20, connect=5))
    return _check_response(resp)


# These personal feeds are separate from selected study-group calendars. Do not use
# all.ics for classes: it loses the provenance needed for the site's English filter.
MY_CALENDARS = {
    "sport": "/schedule/v0/users/me/sport.ics",
    "event": "/events/v1/users/me/events.ics",
}


def _current_term_id() -> str:
    """Cache only the public catalogue; re-evaluate semester boundaries on every request."""
    terms = _get("/schedule-assistant/v0/terms/")
    if not isinstance(terms, list):
        raise ValueError("Unreadable semester catalogue.")
    today = datetime.now(settings.tz).date()
    current = None
    for term in terms:
        if not isinstance(term, dict) or term.get("status") != "published":
            continue
        try:
            semester = term["semester"]
            start = date.fromisoformat(semester["start_date"])
            end = date.fromisoformat(semester["end_date"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("Unreadable semester dates.") from exc
        if start <= today <= end:
            term_id = term.get("id")
            if current is not None or not isinstance(term_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", term_id):
                raise ValueError("Ambiguous or invalid current semester.")
            current = term_id
    if current is None:
        raise ValueError("No current published semester.")
    return current


def _group_codes(data: object) -> list[str]:
    if not isinstance(data, list) or any(
        not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}", code)
        or code.lower() == "all" for code in data
    ):
        raise ValueError("Unreadable verified student groups.")
    return list(dict.fromkeys(code.upper() for code in data))


def my_student_groups(token: str) -> list[str]:
    """Verified memberships, not user-selected calendars; never shared-cached."""
    term_id = _current_term_id()
    return _group_codes(_as_user("GET", f"/schedule-assistant/v0/terms/{term_id}/me/student-groups", token).json())


def student_groups_of(email: str) -> list[str]:
    """Verified student groups of `email` from Schedule Assistant's integration endpoint, asked with Catix's service token
    (scope `users`). Never cached."""
    assert settings.innohassle_service_token is not None
    data = _as_user(
        "GET", f"/schedule-assistant/v0/integration/users/{quote(email, safe='')}/groups",
        settings.innohassle_service_token.get_secret_value(),
    ).json()
    groups = data.get("student_groups") if isinstance(data, dict) else None
    if not isinstance(groups, list) or any(not isinstance(group, dict) for group in groups):
        raise ValueError("Unreadable verified student groups.")
    return _group_codes([group.get("code") for group in groups])


def my_name_and_email(token: str) -> tuple[str | None, str]:
    """The asker's name (Innopolis SSO, as Schedule copied it from Accounts) and email, from Schedule /users/me with their own
    token: Accounts /users/me takes only its session cookie. Never cached."""
    user = _as_user("GET", "/schedule/v0/users/me", token).json()
    if not isinstance(user, dict) or not isinstance(user.get("email"), str) or not isinstance(user.get("name"), str | None):
        raise ValueError("Unreadable profile.")
    return (user["name"] or "").strip() or None, user["email"]


def my_calendar_groups(token: str) -> tuple[int, list[str]]:
    """Fresh Schedule identity and visible aliases: (favorites + predefined) - hidden."""
    user = _as_user("GET", "/schedule/v0/users/me", token).json()
    predefined = _as_user("GET", "/schedule/v0/users/me/predefined", token).json()
    if not isinstance(user, dict) or not isinstance(predefined, dict) or type(user.get("id")) is not int:
        raise ValueError("Unreadable calendar selection.")
    favorites, hidden, assigned = user.get("favorite_event_groups", []), user.get("hidden_event_groups", []), predefined.get("event_groups")
    if any(not isinstance(values, list) or any(not isinstance(alias, str) for alias in values)
           for values in (favorites, hidden, assigned)):
        raise ValueError("Unreadable calendar selection.")
    visible = list(dict.fromkeys(alias for alias in favorites + assigned if alias not in hidden))
    for alias in visible:
        validate_calendar_alias(alias)
    return user["id"], visible


def my_group_calendar_ics(token: str, user_id: int, alias: str) -> str:
    """A selected group's web feed, using the identity returned by Schedule /users/me."""
    segment = quote(validate_calendar_alias(alias), safe="")
    return _as_user("GET", f"/schedule/v0/{segment}.ics", token,
                    params={"user_id": user_id, "export_type": "web"}).text


def my_calendar_ics(token: str, kind: str) -> str:
    """One of the user's calendars (MY_CALENDARS) as iCalendar text."""
    return _as_user("GET", MY_CALENDARS[kind], token).text


def my_music_room_bookings(token: str) -> list[dict]:
    return _as_user("GET", "/music-room/v0/bookings/my_bookings", token).json()


def my_music_room_profile(token: str) -> dict:
    """Verify registration/access in Music Room without retaining profile data."""
    return _as_user("GET", "/music-room/v0/users/me", token).json()


def music_room_hours_left(token: str, day: date) -> tuple[float, float]:
    """(hours of the music room the user may still book on that day, in that week)."""
    daily = _as_user("GET", "/music-room/v0/users/me/remaining_daily_hours", token, params={"date": day.isoformat()}).json()
    weekly = _as_user("GET", "/music-room/v0/users/me/remaining_weekly_hours", token, params={"date": day.isoformat()}).json()
    if any(type(value) not in (int, float) or not math.isfinite(value) for value in (daily, weekly)):
        raise ValueError("Invalid Music Room quota response.")
    return float(daily), float(weekly)


def book_music_room(token: str, start: datetime, end: datetime) -> dict:
    """Book the music room for the user; the booking. The times go in local time without an offset, as the service wants."""
    body = {"time_start": start.replace(tzinfo=None).isoformat(), "time_end": end.replace(tzinfo=None).isoformat()}
    booking = _as_user("POST", "/music-room/v0/bookings/", token, json=body).json()
    if isinstance(booking, str):  # The service's declared HTTP 200 refusal variant is a string.
        raise ServiceError(200, booking[:300])
    if not isinstance(booking, dict):
        # A malformed reply after POST does not prove that nothing was booked.
        raise ValueError("Invalid Music Room booking response.")
    return booking


def cancel_music_room(token: str, booking_id: int) -> None:
    if type(booking_id) is not int:
        raise ValueError("Invalid music room booking identifier.")
    cancelled = _as_user("DELETE", f"/music-room/v0/bookings/{booking_id}", token).json()
    if type(cancelled) is not bool:
        raise ValueError("Invalid Music Room cancellation response.")
    if cancelled is False:
        raise ServiceError(200, "the music room did not cancel the booking")


def bookable_rooms(token: str) -> list[dict]:
    """Fresh room inventory including staff rooms; each still requires a personal permission check."""
    rooms = _as_user("GET", "/room-booking/v0/rooms/", token, params={"include_red": True}).json()
    if not isinstance(rooms, list):
        raise ValueError("Invalid room inventory response.")
    for room in rooms:
        if not isinstance(room, dict) or not isinstance(room.get("id"), str):
            raise ValueError("Invalid room inventory entry.")
        validate_room_id(room["id"])
    return rooms


def my_access_rooms(token: str) -> set[str]:
    """Rooms the user has special access to (309A, 108, ...); personal, never cached."""
    rooms = _as_user("GET", "/room-booking/v0/rooms/my-access-list", token).json()
    if not isinstance(rooms, list) or any(not isinstance(r, dict) or not isinstance(r.get("id"), str) for r in rooms):
        raise ValueError("Invalid room access list response.")
    return {validate_room_id(r["id"]) for r in rooms}


def room_bookings(token: str, start: datetime, end: datetime, *, room_id: str | None = None) -> list[dict]:
    """Read occupancy again, optionally for one exact room (including restricted rooms)."""
    params = {"start": start.isoformat(), "end": end.isoformat()}
    if room_id is not None:
        params["room_id"] = validate_room_id(room_id)
    else:
        params["include_red"] = "true"
    return _as_user("GET", "/room-booking/v0/bookings/", token, params=params).json()


def my_room_bookings(token: str, start: datetime, end: datetime) -> list[dict]:
    return _as_user("GET", "/room-booking/v0/bookings/my", token, params={"start": start.isoformat(), "end": end.isoformat()}).json()


def can_book_room(token: str, room_id: str, start: datetime, end: datetime) -> tuple[bool, str]:
    """Personal access/time permission and refusal reason, NOT an occupancy check."""
    segment = quote(validate_room_id(room_id), safe="")
    answer = _as_user(
        "GET", f"/room-booking/v0/room/{segment}/can-book", token, params={"start": start.isoformat(), "end": end.isoformat()}
    ).json()
    if not isinstance(answer, dict) or type(answer.get("can_book")) is not bool:
        raise ValueError("Invalid room permission response.")
    reason = answer.get("reason_why_cannot", "")
    if not isinstance(reason, str):
        raise ValueError("Invalid room permission reason.")
    return answer["can_book"], reason


def book_room(token: str, room_id: str, title: str, start: datetime, end: datetime) -> dict:
    validate_room_id(room_id)
    body = {"room_id": room_id, "title": title, "start": start.isoformat(), "end": end.isoformat(),
            "participant_emails": []}  # Required upstream even when nobody else is invited.
    return _as_user("POST", "/room-booking/v0/bookings/", token, json=body).json()


def room_booking(token: str, outlook_booking_id: str) -> dict:
    """Fresh exact booking. Callers must check related_to_me before projecting it."""
    segment = quote(validate_outlook_id(outlook_booking_id), safe="")
    return _as_user("GET", f"/room-booking/v0/bookings/{segment}", token).json()


def cancel_room(token: str, outlook_booking_id: str) -> None:
    segment = quote(validate_outlook_id(outlook_booking_id), safe="")
    _as_user("DELETE", f"/room-booking/v0/bookings/{segment}", token)


def my_event(token: str, event_id: str) -> dict:
    """Fresh authenticated exact EventOut (Events v1); never project participant emails.

    The live EventOut contract has `enrolled: bool | null`, visible only to the
    authenticated user. A mutation acknowledgement alone is not this readback.
    """
    if not isinstance(event_id, str) or not re.fullmatch(r'[0-9a-f]{24}', event_id):
        raise ValueError('Invalid event identifier.')
    response = _as_user('GET', f'/events/v1/events/{event_id}', token)
    if len(response.content) > 1_000_000:
        raise ValueError('Unreadable event response.')
    item = response.json()
    if not isinstance(item, dict) or item.get('id') != event_id or type(item.get('enrolled')) is not bool:
        raise ValueError('Unreadable own enrollment.')
    return item


def enroll(token: str, event_id: str) -> dict:
    return _as_user("POST", f"/events/v1/events/{event_id}/enroll", token).json()


def unenroll(token: str, event_id: str) -> dict:
    return _as_user("POST", f"/events/v1/events/{event_id}/unenroll", token).json()
