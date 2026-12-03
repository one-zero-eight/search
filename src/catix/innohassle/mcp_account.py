"""Explicit MCP account integrations. Business rules execute here, not in the agent."""

from __future__ import annotations

import logging
from time import perf_counter
from typing import TYPE_CHECKING, Annotated, Literal, get_args

if TYPE_CHECKING:
    from catix.innohassle import client as innohassle
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import date, datetime, time, timedelta

import httpx
import icalendar
import recurring_ical_events
from fastmcp.dependencies import Depends
from fastmcp.tools import tool
from pydantic import AfterValidator, Field

from catix.common.dates import ClockTime, next_start
from catix.innohassle.identifiers import validate_outlook_id, validate_room_id
from catix.innohassle.mcp_declarations import (
    invalid_arguments, metadata, optional_sport, require_account, require_innohassle, result_boundary,
)
from catix.settings import settings

MAX_ITEMS = 40
_timeout_log = logging.getLogger("catix.mcp.schedule_sources")


DEFAULT_DAYS = 7
AgendaService = Literal["classes", "sport", "events", "bookings", "ai", "moodle"]
AGENDA_SERVICES: tuple[str, ...] = get_args(AgendaService)
_FEEDS = (("classes", "class"), ("sport", "sport"), ("events", "event"))  # service -> `kind` of _calendar


def _now() -> datetime:
    return datetime.now(settings.tz)


def _at(day: date, clock: time) -> datetime:
    return datetime.combine(day, clock, settings.tz)


def _local(value: str) -> datetime:
    """A time a service gave: with an offset or without one (then local time)."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(settings.tz) if parsed.tzinfo else parsed.replace(tzinfo=settings.tz)


def _span(start: datetime, end: datetime) -> dict:
    return {"date": start.strftime("%Y-%m-%d %a"), "time": f"{start:%H:%M}-{end:%H:%M}",
            "starts_at": start.isoformat(), "ends_at": end.isoformat()}


def _why(e: innohassle.ServiceError, what: str) -> str:
    if e.status == 401:
        return "InNoHassle did not accept the asker's sign-in: ask them to sign in on the site again."
    return f"{what} refused: {e.detail}"


def _refused(e: innohassle.ServiceError, what: str) -> dict:
    """The result of an action a service refused: nothing was done."""
    return {"done": False, "error": _why(e, what)}


def _read_source(operation: str, read, *args):
    """Measure inside the worker, not after waiting for unrelated parallel feeds."""
    started = perf_counter()
    try:
        return read(*args)
    except httpx.TimeoutException as error:
        _timeout_log.warning("Schedule source timed out operation=%s exception=%s elapsed_ms=%.1f",
                             operation, type(error).__name__, (perf_counter() - started) * 1000)
        raise


def _calendar_items(text: str, kind: str, start: date, end: date) -> list[dict]:
    calendar = icalendar.Calendar.from_ical(text)
    now, seen, out = (_now(), set(), [])
    first, last = _at(start, time.min), _at(end + timedelta(days=1), time.min)
    originals = calendar.walk("VEVENT")
    recurring_uids = {str(ev.get("UID", "")) for ev in originals
                      if any(key in ev for key in ("RRULE", "RDATE", "EXRULE", "EXDATE", "RECURRENCE-ID"))}
    unknown = [ev for ev in originals if isinstance(ev.decoded("DTSTART", None), datetime)
               and "DTEND" not in ev and "DURATION" not in ev]
    if any(str(ev.get("UID", "")) in recurring_uids for ev in unknown):
        # A bounded expansion cannot prove that earlier occurrences ended;
        # raw masters are not occurrences (EXDATE, detached/RANGE exceptions).
        # Let the existing caller report this feed as incomplete instead.
        raise ValueError("Coverage of recurring timed events with unknown ends cannot be verified.")
    events = recurring_ical_events.of(calendar).between(first, last)
    # Expansion treats a missing timed end as zero duration. In our agenda it
    # remains unknown, so even an old start can overlap this query: no lookback
    # or midnight boundary can establish that the event has finished.
    for ev in unknown:
        begin = ev.decoded("DTSTART")
        if begin.utcoffset() is None:
            raise ValueError("Coverage of timed events with unknown ends and floating starts cannot be verified.")
        if begin < first:
            events.append(ev)
    for ev in events:
        begin = ev.decoded("DTSTART")
        title, place = (str(ev.get("SUMMARY", "")), str(ev.get("LOCATION", "")) or None)
        if (key := (str(begin), title, place, str(ev.get("UID", "")),
                    str(ev.decoded("DTEND", None)), str(ev.decoded("DURATION", None)))) in seen:
            continue
        seen.add(key)
        if not isinstance(begin, datetime):
            out.append(
                {
                    k: v
                    for k, v in {
                        "kind": kind,
                        "calendar_uid": str(ev.get("UID", "")),
                        "date": begin.strftime("%Y-%m-%d %a"),
                        "all_day": True,
                        "starts_at": _at(begin, time.min).isoformat(),
                        "ends_at": _at(ev.decoded("DTEND", begin + timedelta(days=1)), time.min).isoformat(),
                        "title": title,
                        "place": place,
                    }.items()
                    if v
                }
            )
            continue
        begin = begin.astimezone(settings.tz)
        finish = ev.decoded("DTEND").astimezone(settings.tz) if "DTEND" in ev else begin
        item = {
            "kind": kind,
            "calendar_uid": str(ev.get("UID", "")),
            "starts_at": begin.isoformat(),
            **(
                _span(begin, finish)
                if finish > begin
                else {"date": begin.strftime("%Y-%m-%d %a"), "time": f"{begin:%H:%M}"}
            ),
            "title": title,
            "place": place,
            "status": "finished" if finish <= now else "now" if begin <= now else "upcoming",
        }
        out.append({k: v for k, v in item.items() if v})
    return out


def _class_calendar(token: str, start: date, end: date) -> tuple[list[dict], list[str], dict[str, str]]:
    """Mirror the site's visible calendars and source-aware English exclusion.

    Website CalendarPage/getCalendarsToShow and iCalendarPlugin/isEnglishEvent,
    revision 34dc0d59972778eb99de6b0f4b0c10f67599fdb5. Never fall back to all.ics.
    """
    from catix.innohassle import client as innohassle

    user_id, aliases = innohassle.my_calendar_groups(token)
    if not aliases:
        return [], [], {}
    catalogue = innohassle.event_groups(fresh=True)
    if not isinstance(catalogue, list) or any(not isinstance(g, dict) or not isinstance(g.get("alias"), str) for g in catalogue):
        raise ValueError("Unreadable calendar catalogue.")
    groups = {group["alias"]: group for group in catalogue}
    has_english = any(alias.startswith("english-") for alias in aliases)
    items, problems, seen = [], [], set()
    errors: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=min(8, len(aliases))) as pool:
        asked = {alias: pool.submit(_read_source, "class_calendar_feed", innohassle.my_group_calendar_ics, token, user_id, alias)
                 for alias in aliases if alias in groups}
    for alias in aliases:
        if alias not in groups:
            problems.append(f"{alias}: selected calendar is not in the catalogue")
            continue
        try:
            tags = groups[alias].get("tags")
            if tags is None:
                tags = []
            if not isinstance(tags, list) or any(not isinstance(tag, dict) for tag in tags):
                raise ValueError("Unreadable calendar tags.")
            exclude_english = has_english and any(tag.get("type") == "core-courses" for tag in tags)
            for item in _calendar_items(asked[alias].result(), "class", start, end):
                title = item.get("title", "")
                if exclude_english and any(word in title.strip().lower()
                                           for word in ("english", "foreign language", "иностранный язык")):
                    continue
                key = (item["date"], item.get("time"), title, item.get("place"))
                if key not in seen:
                    seen.add(key)
                    items.append({**item, "calendar": alias})
        except innohassle.ServiceError as error:
            if error.status == 401:
                raise
            problems.append(f"{alias}: {error.status}: {error.detail}")
        except httpx.TimeoutException as error:
            errors["class"] = "upstream_timeout"
            problems.append(f"{alias}: InNoHassle did not answer ({type(error).__name__})")
        except httpx.HTTPError as error:
            problems.append(f"{alias}: InNoHassle did not answer ({type(error).__name__})")
        except ValueError as error:
            problems.append(f"{alias}: unreadable calendar: {error}"[:200])
    return items, problems, errors


def _sport_calendar(token: str, start: date, end: date) -> list[dict]:
    """Normalize checked-in Sport rows through the shared calendar overlap reader.

    Sport all-day end dates are inclusive in its ICS export. No credential or
    upstream payload is embedded in the generated, trusted calendar.
    """
    from catix.innohassle import sport
    from catix.innohassle.mcp_sport import training_name

    rows = sport.my_trainings(token, _at(start, time.min), _at(end + timedelta(days=1), time.min))
    if not isinstance(rows, list):
        raise ValueError("Unreadable Sport schedule.")
    calendar = icalendar.Calendar()
    for row in rows:
        if not isinstance(row, dict) or type(row.get("checked_in")) is not bool:
            raise ValueError("Unreadable Sport check-in status.")
        if not row["checked_in"]:
            continue
        training = row.get("training")
        if (not isinstance(training, dict) or type(training.get("id")) is not int or training["id"] <= 0
                or type(training.get("is_all_day")) is not bool):
            raise ValueError("Unreadable Sport training.")
        names = [training.get(key) for key in ("training_custom_name", "sport_name", "display_name", "group_name")]
        if (any(name is not None and not isinstance(name, str) for name in names)
                or not any(isinstance(name, str) and name.strip() for name in names)):
            raise ValueError("Unreadable Sport training name.")
        bounds = []
        for key in ("start", "end"):
            value = training.get(key)
            if not isinstance(value, str):
                raise ValueError("Unreadable Sport training date.")
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if stamp.utcoffset() is None:
                raise ValueError("Unreadable Sport training timezone.")
            bounds.append(stamp.astimezone(settings.tz))
        begin, finish = bounds
        if training["is_all_day"]:
            begin, finish = begin.date(), finish.date()
            if finish < begin:
                raise ValueError("Unreadable Sport training interval.")
            finish += timedelta(days=1)
        elif finish <= begin:
            raise ValueError("Unreadable Sport training interval.")
        location = training.get("training_location")
        if location is not None and (not isinstance(location, dict)
                or not isinstance(location.get("name"), str) or not location["name"].strip()):
            raise ValueError("Unreadable Sport training location.")
        event = icalendar.Event()
        event.add("uid", str(training["id"]))
        event.add("summary", training_name(training))
        event.add("dtstart", begin)
        event.add("dtend", finish)
        if location:
            event.add("location", location["name"])
        calendar.add_component(event)
    # The Sport training id is the UID above: the model cancels a signup with sport_sport_checkin(training_id, cancel=true).
    return [{**{k: v for k, v in item.items() if k != "calendar_uid"}, "training_id": int(item["calendar_uid"])}
            for item in _calendar_items(calendar.to_ical(), "sport", start, end)]


def _calendar(token: str, start: date, end: date, sport_token: str | None = None,
              kinds: frozenset[str] = frozenset({"class", "sport", "event"})) -> tuple[list[dict], dict[str, str], dict[str, str]]:
    """The asker's InNoHassle calendars in the period (classes, sport, the events they enrolled in), each
    item with its `kind`; and what could not be read, by kind. Read concurrently rather than waiting on each service in turn.
    Raises ServiceError 401 when InNoHassle does not accept the token."""
    from catix.innohassle import client as innohassle

    if not kinds:
        return ([], {}, {})
    with ThreadPoolExecutor(max_workers=len(innohassle.MY_CALENDARS) + 1) as pool:
        asked: dict[str, Future] = {}
        if "class" in kinds:
            asked["class"] = pool.submit(_read_source, "class_calendar", _class_calendar, token, start, end)
        asked.update({kind: pool.submit(_read_source, f"{kind}_calendar", innohassle.my_calendar_ics, token, kind)
                      for kind in innohassle.MY_CALENDARS if kind in kinds and (kind != "sport" or not sport_token)})
        if sport_token and "sport" in kinds:
            asked["sport"] = pool.submit(_read_source, "sport_calendar", _sport_calendar, sport_token, start, end)
    items, problems, errors = ([], {}, {})
    for kind, future in asked.items():
        try:
            if kind == "class":
                classes, missing, class_errors = future.result()
                items += classes
                errors.update(class_errors)
                if missing:
                    problems[kind] = "; ".join(missing)
            elif kind == "sport" and sport_token:
                items += future.result()
            else:
                items += _calendar_items(future.result(), kind, start, end)
        except innohassle.ServiceError as e:
            if e.status == 401 and not (kind == "sport" and sport_token):
                raise
            problems[kind] = f"{e.status}: {e.detail}"
        except httpx.TimeoutException as e:
            errors[kind] = "upstream_timeout"
            problems[kind] = f"InNoHassle did not answer ({type(e).__name__})"
        except httpx.HTTPError as e:
            problems[kind] = f"InNoHassle did not answer ({type(e).__name__})"
        except ValueError as e:
            problems[kind] = f"unreadable calendar: {e}"[:200]
    return (sorted(items, key=lambda i: (i["date"], i.get("time", ""))), problems, errors)


def _bookings(token: str, start: date, end: date) -> tuple[list[dict], list[str], dict[str, str]]:
    """The asker's bookings of the music room and of rooms in the period, with the ids cancel_booking takes; and what could
    not be read."""
    from catix.innohassle import client as innohassle

    out, problems, errors = ([], [], {})
    first, last = (_at(start, time.min), _at(end + timedelta(days=1), time.min))
    try:
        for b in _read_source("music_room_bookings", innohassle.my_music_room_bookings, token):
            begin, finish = (_local(b["time_start"]), _local(b["time_end"]))
            if begin < last and first < finish:
                out.append(
                    {"service": "music_room", "booking_id": str(b["id"]), **_span(begin, finish), "title": "Music room"}
                )
    except httpx.TimeoutException as e:
        errors["music_room"] = "upstream_timeout"
        problems.append(f"music room: InNoHassle did not answer ({type(e).__name__})")
    except innohassle.ServiceError as e:
        problems.append(f"music room: {e.detail}")
    try:
        for b in _read_source("room_bookings", innohassle.my_room_bookings, token, first, last):
            begin, finish = (_local(b["start"]), _local(b["end"]))
            out.append(
                {
                    "service": "room",
                    "booking_id": b.get("outlook_booking_id"),
                    **_span(begin, finish),
                    "room": b.get("room_id"),
                    "title": b.get("title"),
                }
            )
    except httpx.TimeoutException as e:
        errors["rooms"] = "upstream_timeout"
        problems.append(f"rooms: InNoHassle did not answer ({type(e).__name__})")
    except innohassle.ServiceError as e:
        problems.append(f"rooms: {e.detail}")
    return (sorted(out, key=lambda b: (b["date"], b["time"])), problems, errors)


OVERNIGHT = timedelta(hours=12)


def _room_span(day: date, time_from: time, time_to: time) -> tuple[datetime, datetime]:
    """A room interval: an end at or before the start ends the next day (19:00-01:00), if that is at most 12 hours."""
    start, end = _at(day, time_from), _at(day, time_to)
    if end <= start and _at(day + timedelta(days=1), time_to) - start <= OVERNIGHT:
        end = _at(day + timedelta(days=1), time_to)
    return start, end


def _future_span(start: datetime, end: datetime) -> str | None:
    if end <= start:
        return "time_to must be after time_from."
    if start <= _now():
        return "That time is already past: get a time to come from the user."
    return None


SEARCH_STEP = timedelta(minutes=15)   # a search "from now" starts at the next quarter hour: Room Booking refuses a past start
DAY_START = time(8)                   # a search on another day with no start begins at 08:00
MIN_WINDOW = timedelta(minutes=60)    # shorter free windows are not shown unless the user named a duration
HORIZON = timedelta(days=14)          # Room Booking refuses a start more than two weeks ahead
STAFF_ONLY = "staff or special access only"
NIGHT_ONLY = "lecture room: bookable only 19:00-08:00 and at weekends"


def _next_step(now: datetime) -> datetime:
    base = now.replace(second=0, microsecond=0)
    return base + SEARCH_STEP - timedelta(minutes=base.minute % 15)


def _search_span(day: date | None, time_from: time | None, time_to: time | None, now: datetime) -> tuple[datetime, datetime]:
    """The searched range. Both times: the exact interval, like a booking (no day = the next such interval).
    Otherwise a scan: no start = from now (today) or 08:00 (another day), no end = until midnight. A range that has
    begun starts from the next quarter hour."""
    if time_from and time_to:
        start, end = _room_span(day or next_start(time_from, now), time_from, time_to)
    else:
        day = day or now.date()
        start = _at(day, time_from or (time(0) if day == now.date() else DAY_START))
        end = _at(day, time_to) if time_to else _at(day + timedelta(days=1), time(0))
    if start <= now < end and _next_step(now) < end:
        start = _next_step(now)
    return start, end


def _busy_by_room(bookings: list[dict], start: datetime, end: datetime) -> dict[str, list[tuple[datetime, datetime]]]:
    if not isinstance(bookings, list):
        raise ValueError("Invalid room bookings response.")
    busy: dict[str, list[tuple[datetime, datetime]]] = {}
    for booking in bookings:
        if not isinstance(booking, dict) or not all(isinstance(booking.get(k), str) for k in ("room_id", "start", "end")):
            raise ValueError("Invalid room booking.")
        room_id = validate_room_id(booking["room_id"])
        begin, finish = _local(booking["start"]), _local(booking["end"])
        if finish <= begin:
            raise ValueError("Invalid room booking interval.")
        if begin < end and start < finish:
            busy.setdefault(room_id, []).append((begin, finish))
    return busy


def _gaps(taken: list[tuple[datetime, datetime]], start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """The parts of start..end that no taken interval covers, in order."""
    gaps, cursor = [], start
    for begin, finish in sorted(taken):
        if begin > cursor:
            gaps.append((cursor, min(begin, end)))
        cursor = max(cursor, finish)
        if cursor >= end:
            break
    if cursor < end:
        gaps.append((cursor, end))
    return [(a, b) for a, b in gaps if b > a]


def _workdays(start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """Weekday 08:00-19:00 of every day in start..end: when a restrict_daytime room cannot be booked."""
    out, day = [], start.date()
    while day <= end.date():
        if day.weekday() < 5:
            out.append((_at(day, time(8)), _at(day, time(19))))
        day += timedelta(days=1)
    return out


def _moodle_agenda(token: str, uid: str, start: date, end: date) -> dict:
    """The asker's Moodle deadlines in the period: their synced courses and those their verified study groups share."""
    from catix import groups
    from catix.innohassle import agenda
    return agenda.read_moodle(uid, groups.website_groups(token), start, end)


def _external_schedule(token: str, start: date, end: date, sport_token: str | None, kinds: frozenset[str],
                       bookings: bool) -> dict:
    """The InNoHassle part of the agenda: classes, sport, event enrolments, bookings. Raises ServiceError."""
    result: dict = {"now": _now().strftime("%Y-%m-%d %H:%M"), "range": [start.isoformat(), end.isoformat()]}
    schedule, problems, errors = _calendar(token, start, end, sport_token, kinds)
    result["schedule"] = schedule[:MAX_ITEMS]
    if len(schedule) > MAX_ITEMS:
        result["note"] = f"Only the first {MAX_ITEMS} of {len(schedule)} are shown; narrow the dates."
    if bookings:
        result["bookings"], not_booked, booking_errors = _bookings(token, start, end)
    else:
        result["bookings"], not_booked, booking_errors = [], [], {}
    errors.update(booking_errors)
    if errors:
        result["source_errors"] = errors
    not_read = [f"{kind}: {problem}" for kind, problem in problems.items()] + not_booked
    if not_read:
        result["not_read"] = not_read
    return result


@tool(**metadata(usage="The asker's own agenda for one period: selected class/English calendars (classes), checked-in sport trainings (sport), event enrolments (events), room and music bookings (bookings), the AI Calendar (ai) and Moodle deadlines (moodle). Call it once. services picks sources: omit it or [] for all; [\"ai\"] reads the AI Calendar alone, [\"moodle\"] the deadlines. Report not_read, truncated and complete=false; a partial or unavailable source never establishes free time. sources.moodle status not_synced: Moodle sync is off in the InNoHassle browser extension; say so only when deadlines were asked. Moodle deadlines (kind=deadline) are due moments, not busy time. Not a public group timetable. Keep calendar_event_id, booking_id and training_id for changes."))
@result_boundary()
def account_get_my_schedule(
    date_from: date | None = None, date_to: date | None = None,
    services: Annotated[list[AgendaService] | None, Field(description=(
        "Sources to read; omit or [] for all. classes: selected class and English calendars; sport: checked-in sport "
        "trainings; events: event enrolments; bookings: room and music room bookings; ai: the AI Calendar; "
        "moodle: Moodle deadlines."))] = None,
    *, token: str = Depends(require_innohassle), sport_token: str | None = Depends(optional_sport),
    account: tuple[str, int | None] = Depends(require_account),
) -> dict:
    """The signed-in user's CURRENT PERSONAL agenda: selected/subscribed class calendars (English and course selections), sport, event enrolments, personal room/music bookings, Moodle deadlines and the local AI Calendar.
    Моё расписание, мой календарь, что у меня завтра: выбранный английский, курсы, спорт, мои бронирования, дедлайны Moodle, только AI-календарь и личные события.

    Uses the user's authenticated calendar feeds, not the public academic-group timetable, which can contain other English
    streams. No group argument. Seven days from today by default.
    """
    from catix import personal_calendar
    from catix.innohassle import agenda, client as innohassle

    start = date_from or _now().date()
    end = date_to or start + timedelta(days=DEFAULT_DAYS - 1)
    if end < start:
        return invalid_arguments("date_to must not be before date_from.")
    wanted = set(services or AGENDA_SERVICES)
    kinds = frozenset(kind for service, kind in _FEEDS if service in wanted)
    external = local = moodle = None
    if kinds or "bookings" in wanted:
        try:
            external = _external_schedule(token, start, end, sport_token, kinds, "bookings" in wanted)
        except innohassle.ServiceError as e:
            if e.status == 401:
                return {"error": _why(e, "The InNoHassle schedule")}
            external = {"error": _why(e, "The InNoHassle schedule")}
    if "ai" in wanted:
        try:
            local = agenda.read_ai_calendar(personal_calendar.account_key(*account), start, end)
        except Exception:  # noqa: BLE001 - the database being down must not hide the InNoHassle agenda
            _timeout_log.warning("AI Calendar unavailable for the agenda")
            local = {"error": "unavailable"}
    if "moodle" in wanted:
        try:
            moodle = _moodle_agenda(token, account[0], start, end)
        except Exception:  # noqa: BLE001 - the database being down must not hide the rest of the agenda
            _timeout_log.warning("Moodle deadlines unavailable for the agenda")
            moodle = {"error": "unavailable"}
    result = agenda.merge_schedule([start.isoformat(), end.isoformat()], external, local, moodle)
    return {**result, "services": [s for s in AGENDA_SERVICES if s in wanted]}


@tool(**metadata(usage="The asker's own profile only, never anyone else's. Use the name only where the request needs it (signing a "
                       "letter, an application or a form; 'кто я', 'как меня зовут'); never greet by it or repeat it unasked. "
                       "is_student is absent when unknown: do not guess staff or student. Pass on what not_read says could not be read."))
@result_boundary()
def account_get_my_profile(
    *, token: str = Depends(require_innohassle), sport_token: str | None = Depends(optional_sport),
) -> dict:
    """The signed-in user's own profile: full name, Innopolis email, verified study groups, whether they are a student.
    Мой профиль: кто я, как меня зовут, моё ФИО, имя, фамилия, моя почта, email, моя группа, студент ли я.

    Read-only. Telegram name and username are not available.
    """
    from catix.innohassle import client as innohassle, sport as sport_api

    result: dict = {}
    not_read: list[str] = []
    try:
        result["name"], result["email"] = innohassle.my_name_and_email(token)
    except innohassle.ServiceError as e:
        if e.status == 401:
            return {"error": _why(e, "InNoHassle Schedule")}
        not_read.append(f"name and email: {e.detail}")
    except (httpx.HTTPError, ValueError):
        not_read.append("name and email: InNoHassle Schedule did not answer")
    try:
        result["study_groups"] = innohassle.my_student_groups(token)
    except innohassle.ServiceError as e:
        not_read.append(f"study groups: {e.detail}")
    except (httpx.HTTPError, ValueError):
        not_read.append("study groups: InNoHassle did not answer")
    student: bool | None = None
    if sport_token:
        try:
            me = sport_api.me(sport_token)
            if not isinstance(me, dict):
                raise ValueError("Unreadable Sport profile.")
            info = me.get("student_info")
            student = bool(info)
            if isinstance(info, dict) and info.get("student_status") is not None:
                result["student_status"] = info["student_status"]
            full_name = me.get("full_name")
            if not result.get("name") and isinstance(full_name, str) and full_name.strip():
                result["name"] = full_name.strip()
        except (innohassle.ServiceError, httpx.HTTPError, ValueError):
            not_read.append("student status: InNoHassle Sport did not answer")
    if student is None and result.get("study_groups"):
        student = True
    if student is not None:
        result["is_student"] = student
    if not_read:
        result["not_read"] = not_read
    return result


@tool(**metadata(usage="Free rooms the asker may book, for a range. day, time_from, time_to are optional: pass only what the user said. No end: until midnight; no start: from now (today) or 08:00 (another day); a start already past today (also with both times): from now, and range shows what was searched. tonight/вечером: time_from 18:00; утром: 08:00-12:00; днём: 12:00-18:00. Both times: that exact interval (an end before the start ends the next day). duration_minutes only for a length the user named. free lists rooms with their windows (no booking then, at least min_minutes); booked = no such window; not_bookable = by its reason. include_restricted: true only for a room for an employee (a professor, staff) or when red/staff rooms are asked about: rooms the asker cannot book (red = employees, special without access, lecture rooms on weekdays 08:00-19:00) then come in restricted_free (windows, reason) or restricted_booked instead of not_bookable; never offer to book them for the asker. A booking must fit in one window and is made only with book_room when the user asks to book; Room Booking checks the asker's rights then (students: at most 3 hours). Data may be cached; nothing is reserved."))
@result_boundary()
def rooms_get_free_rooms(
    time_from: ClockTime | None = None, time_to: ClockTime | None = None, day: date | None = None,
    duration_minutes: Annotated[int | None, Field(ge=15, le=720)] = None, include_restricted: bool = False,
    *, token: str = Depends(require_innohassle),
) -> dict:
    """Room booking availability: which rooms are free to book, and their free time, in a range (an evening, a day, an exact interval).
    Room availability for booking a room or reservation: look here first for a room to book.
    Найти свободные аудитории и комнаты для бронирования на указанное время: аудитория свободна, свободная аудитория.

    Read-only: does not book or read the personal calendar.
    """
    from catix.innohassle import client as innohassle

    now = _now()
    start, end = _search_span(day, time_from, time_to, now)
    if problem := _future_span(start, end):
        return {"error": problem}
    if start - now > HORIZON:
        return {"error": "Room Booking takes bookings at most two weeks ahead."}
    need = timedelta(minutes=duration_minutes) if duration_minutes else min(MIN_WINDOW, end - start)
    if need > end - start:
        return {"error": "duration_minutes is longer than the searched time."}
    rooms = innohassle.bookable_rooms(token)
    busy = _busy_by_room(innohassle.room_bookings(token, start, end), start, end)
    extra = {}
    try:
        access = innohassle.my_access_rooms(token)
    except (innohassle.ServiceError, httpx.HTTPError, ValueError):
        access = set()
        extra["not_read"] = "The asker's special-access rooms (309A, 108, ...) could not be read; they count as staff or special access only."
    free, restricted, minutes, booked, restricted_booked = [], [], {}, [], []
    not_bookable: dict[str, list[str]] = {STAFF_ONLY: [], NIGHT_ONLY: []}
    for room in rooms:
        rid = room["id"]
        staff = rid not in access and room.get("access_level") != "yellow"
        if staff and not include_restricted:
            not_bookable[STAFF_ONLY].append(rid)
            continue
        taken = busy.get(rid, [])
        open_ = [(a, b) for a, b in _gaps(taken, start, end) if b - a >= need]
        if not open_:
            (restricted_booked if staff else booked).append(rid)
            continue
        night = not staff and room.get("restrict_daytime") is True and rid not in access
        windows = [(a, b) for a, b in _gaps(taken + _workdays(start, end), start, end) if b - a >= need] if night else open_
        if not staff and not windows and not include_restricted:
            not_bookable[NIGHT_ONLY].append(rid)
            continue
        listed, windows = (restricted, open_) if staff or not windows else (free, windows)
        minutes[rid] = sum((b - a for a, b in windows), timedelta()) // timedelta(minutes=1)
        item = {"room_id": rid, "title": room.get("title"), "capacity": room.get("capacity"),
                "night_only": "only 19:00-08:00 and at weekends" if night and listed is free else None,
                "reason": (STAFF_ONLY if staff else NIGHT_ONLY) if listed is restricted else None}
        listed.append({**{k: v for k, v in item.items() if v}, "windows": [f"{a:%H:%M}-{b:%H:%M}" for a, b in windows],
                       "whole_range": windows == [(start, end)]})
    free.sort(key=lambda r: (-minutes[r["room_id"]], r["room_id"]))
    restricted.sort(key=lambda r: (-minutes[r["room_id"]], r["room_id"]))
    return {
        "date": start.strftime("%Y-%m-%d %a"), "range": f"{start:%H:%M}-{end:%H:%M}",
        "min_minutes": need // timedelta(minutes=1),
        "free": free, "booked": sorted(booked),
        "not_bookable": {reason: sorted(ids) for reason, ids in not_bookable.items() if ids},
        **({"restricted_free": restricted, "restricted_booked": sorted(restricted_booked),
            "restricted_note": "restricted_free and restricted_booked: rooms the asker cannot book (staff/special access, or a lecture room by day), judged by bookings only. Neither the asker nor book_room can book them; someone with that access books them in Room Booking, which checks their rights."}
           if include_restricted else {}), **extra,
        "checked_at": now.isoformat(), "timezone": str(settings.tz),
        "note": "Occupancy may be cached Outlook data and access is judged from the room list; nothing is reserved "
                "and Room Booking rechecks rights and occupancy when booking.",
    }


@tool(**metadata(write=True, usage="Book only the exact interval the user asked for, local HH:MM. If it is taken or refused, report the reason and the returned alternatives; never pick another slot or retry."))
@result_boundary(write=True)
def rooms_book_room(
    room_id: Annotated[str, Field(max_length=80), AfterValidator(validate_room_id)],
    day: date, time_from: ClockTime, time_to: ClockTime,
    title: Annotated[str, Field(max_length=100)],
    *, token: str = Depends(require_innohassle),
) -> dict:
    """Room booking: create a room booking or reservation after permission/time and occupancy checks.
    Забронировать аудиторию или комнату.

    Book a room with its actual ID, requested title and time interval.
    Missing day, times or title: ask for them all at once (on the site with the request_details form, never in text); without a room named, book a free one from rooms_get_free_rooms for that interval.
    Sign-in required; client hosts handle confirmation. Never retry an unknown outcome automatically.
    """
    from catix.innohassle import client as innohassle

    start, end = _room_span(day, time_from, time_to)
    if problem := _future_span(start, end):
        return invalid_arguments(problem)
    try:
        allowed, why = innohassle.can_book_room(token, room_id, start, end)
        if not allowed:
            return {
                "done": False,
                "error": f"The asker cannot book this room then: {why or 'the service gave no reason'}.",
            }
        bookings = innohassle.room_bookings(token, start, end, room_id=room_id)
        if room_id in _busy_by_room(bookings, start, end):
            return {"done": False, "code": "room_occupied", "error": "The room is booked then; nothing was booked."}
    except (innohassle.ServiceError, httpx.HTTPError, ValueError, TypeError, KeyError):
        return {"done": False, "code": "availability_unverified",
                "error": "Room availability could not be verified; nothing was booked."}
    if problem := _future_span(start, end):
        return invalid_arguments(problem)
    try:
        booking = innohassle.book_room(token, room_id, title, start, end)
    except innohassle.ServiceError as e:
        return _refused(e, "The room booking service")
    return {
        "done": True,
        "booked": {
            "service": "room",
            "booking_id": booking.get("outlook_booking_id"),
            "room": room_id,
            "title": title,
            **_span(start, end),
        },
        "note": "Booked: tell the asker. It is in their Outlook and InNoHassle calendars.",
    }


@tool(**metadata())
@result_boundary()
def account_get_booking(
    service: Literal["music_room", "room"],
    booking_id: Annotated[str, Field(min_length=1, max_length=200), AfterValidator(validate_outlook_id)],
    *, token: str = Depends(require_innohassle),
) -> dict:
    """Inspect an existing personal reservation by its exact opaque identifier.

    Sign-in required. Returns title, full dates, times and place for the selected service.
    Only owned reservations are returned. Does not create or cancel anything.
    """
    from catix.innohassle import client as innohassle

    if service == "room":
        booking = innohassle.room_booking(token, booking_id)
        if (not isinstance(booking, dict) or booking.get("outlook_booking_id") != booking_id
                or booking.get("related_to_me") is not True):
            raise ValueError("The exact personal booking could not be verified.")
        if any(not isinstance(booking.get(key), str) or not booking[key].strip() for key in ("room_id", "title")):
            raise ValueError("Unreadable room booking details.")
        start, end = _local(booking["start"]), _local(booking["end"])
        item = {"room": booking["room_id"], "place": booking["room_id"], "title": booking["title"]}
    else:
        bookings = innohassle.my_music_room_bookings(token)
        if not isinstance(bookings, list) or any(
            not isinstance(b, dict) or type(b.get("id")) not in (int, str) for b in bookings
        ):
            raise ValueError("Unreadable personal music bookings.")
        matches = [b for b in bookings if str(b["id"]) == booking_id]
        if len(matches) != 1:
            raise ValueError("The exact personal booking could not be verified.")
        booking = matches[0]
        start, end = _local(booking["time_start"]), _local(booking["time_end"])
        item = {"title": "Music room", "place": "Music room"}
    if end <= start:
        raise ValueError("Unreadable booking interval.")
    return {"booking": {"service": service, "booking_id": booking_id, **_span(start, end), **item,
                        "timezone": str(settings.tz), "starts_at": start.isoformat(), "ends_at": end.isoformat()}}


@tool(**metadata(write=True, usage="Room and music room bookings only (a bookings row of account_get_my_schedule). A sport training signup is cancelled with sport_sport_checkin cancel=true, an event enrolment with events_enroll_in_event leave=true. A cancellation needs no free-interval check."))
@result_boundary(write=True)
def account_cancel_booking(
    service: Literal["music_room", "room"],
    booking_id: Annotated[str, Field(max_length=200), AfterValidator(validate_outlook_id)],
    *, token: str = Depends(require_innohassle),
) -> dict:
    """Cancel the signed-in user's room or music_room booking/reservation by its exact opaque ID.
    Отменить бронь аудитории или музыкальной комнаты.

    Client hosts handle confirmation; never retry an unknown outcome automatically.
    """
    from catix.innohassle import client as innohassle

    music_id = None
    if service == "music_room":
        if not booking_id.isdigit():
            return invalid_arguments("No such music room booking: take its booking_id from account_get_my_schedule.")
        try:
            music_id = int(booking_id)
        except ValueError:
            return invalid_arguments("No such music room booking: take its booking_id from account_get_my_schedule.")
    try:
        if music_id is not None:
            innohassle.cancel_music_room(token, music_id)
        else:
            innohassle.cancel_room(token, booking_id)
    except innohassle.ServiceError as e:
        return _refused(e, "The music room" if service == "music_room" else "The room booking service")
    return {
        "done": True,
        "cancelled": {"service": service, "booking_id": booking_id},
        "note": "Cancelled: tell the asker.",
    }


# Conservative local availability rules from the published Music Room bot UI.
# Keep separate from the upstream API's permissive/buggy hour and .days checks.
_MUSIC_OPEN, _MUSIC_CLOSE = time(7), time(22, 30)
_MUSIC_STEP = timedelta(minutes=30)
_MUSIC_HORIZON = timedelta(days=7)
_MUSIC_RULES_SOURCE = (
    "https://github.com/one-zero-eight/music-room/blob/60e67e3cc3e770513a748b8cf59c0a61d687de92/"
    "src/bot/routers/booking/create_booking_routes.py"
)


def _music_windows(day: date, now: datetime, occupied: list[tuple[datetime, datetime]],
                   quota_minutes: int, duration_minutes: int | None) -> list[dict]:
    """Subtract occupied half-hours, then constrain starts and personal duration."""
    cursor, closing = _at(day, _MUSIC_OPEN), _at(day, _MUSIC_CLOSE)
    spans = []
    while cursor < closing:
        end = cursor + _MUSIC_STEP
        if cursor > now and not any(start < end and cursor < finish for start, finish in occupied):
            if spans and spans[-1][1] == cursor:
                spans[-1] = (spans[-1][0], end)
            else:
                spans.append((cursor, end))
        cursor = end
    minimum = timedelta(minutes=duration_minutes) if duration_minutes is not None else _MUSIC_STEP
    horizon, midnight = now + _MUSIC_HORIZON, _at(day, time.min)
    windows = []
    for start, end in spans:
        maximum = min(quota_minutes, int((end - start).total_seconds() // 60)) // 30 * 30
        latest = min(end - minimum, horizon)
        latest = midnight + ((latest - midnight) // _MUSIC_STEP) * _MUSIC_STEP
        if maximum < minimum.total_seconds() / 60 or latest < start:
            continue
        windows.append({"start": start.strftime("%H:%M"), "end": end.strftime("%H:%M"),
                        "latest_start": latest.strftime("%H:%M"), "max_duration_minutes": maximum})
    return windows


@tool(**metadata(usage="The music room (музкомната) is a separate service, never a classroom; free windows here, occupied intervals are music_get_music_room_schedule. Times are local HH:MM. Music room service windows for one day: bookings, access and the asker's quota, NOT their free time. For an exact interval pass both time_from and time_to (duration_minutes alone is not the same); pass duration_minutes only if the user gave a duration. Exact results concern only requested_interval; a refusal means only its own reason, never occupancy. Recommend only available windows; unverified is unknown, and complete=false is not 'no time'. Never compute extra windows from gaps. Windows follow the half-hour grid; latest_start, duration and remaining quota limit them, so a long window does not allow booking all of it. Quotas apply to the requested date."))
@result_boundary()
def music_get_available_windows(
    day: date,
    duration_minutes: Annotated[int | None, Field(ge=30, le=1440, multiple_of=30)] = None,
    time_from: ClockTime | None = None,
    time_to: ClockTime | None = None,
    *, token: str = Depends(require_innohassle),
) -> dict:
    """Music Room service availability: bookable intervals and free windows for one day, NOT the user's personal free time.
    Свободные окна музыкальной комнаты (музкомната): музыкальная комната свободна, без проверки личного расписания.

    Default for ordinary Music Room availability, including "find a music room" or "can I book".
    Does not read classes, Sport or AI Calendar; service access and personal booking quotas still apply.

    Requires InNoHassle sign-in and Music Room registration. Calculates from fresh occupied
    intervals and daily/weekly quotas using local bot-derived 07:00–22:30 / 30-minute rules
    and a conservative rolling seven-day start horizon; not an upstream availability promise.
    For a requested time interval pass both time_from and time_to exactly as stated by the
    user, not duration alone. The pair must be ordered on the same day and on the half-hour
    grid; duration is derived from it and any supplied duration must match. Exact mode
    returns only that interval or an explicit exclusion, never alternatives elsewhere that day.
    Omit both times for day-wide windows. Omit duration to avoid inventing it. latest_start
    is for duration_minutes, or 30 minutes if omitted. max_duration_minutes is a limit at
    the window's start, not permission to book the whole window. No reservation is made.
    """
    return _music_availability(day, duration_minutes, token, time_from=time_from, time_to=time_to)


def _music_availability(day: date, duration_minutes: int | None, token: str, *,
                        time_from: time | None = None, time_to: time | None = None) -> dict:
    """Shared fresh personal checks for the availability read and booking write."""
    from catix.innohassle import client as innohassle

    if (time_from is None) != (time_to is None):
        return invalid_arguments("Pass both time_from and time_to for an exact Music Room interval.")
    start = end = None
    if time_from is not None and time_to is not None:
        if any(clock.tzinfo is not None or clock.second or clock.microsecond or clock.minute % 30
               for clock in (time_from, time_to)):
            return invalid_arguments("Music Room intervals must use the local 30-minute grid.")
        if time_to <= time_from:
            return invalid_arguments("Music Room interval must end after it starts on the same day.")
        start, end = _at(day, time_from), _at(day, time_to)
        canonical_duration = int((end - start).total_seconds() // 60)
        if duration_minutes is not None and duration_minutes != canonical_duration:
            return invalid_arguments("duration_minutes must match the requested Music Room interval.")
        duration_minutes = canonical_duration
    now = _now()
    result = {
        "date": day.isoformat(), "timezone": str(settings.tz), "checked_at": now.isoformat(),
        "availability": "calculated", "duration_minutes": duration_minutes,
        "rules": {"opens_at": "07:00", "closes_at": "22:30", "step_minutes": 30,
                  "latest_booking_start": (now + _MUSIC_HORIZON).isoformat(), "source": _MUSIC_RULES_SOURCE},
        "remaining_daily_minutes": None, "remaining_weekly_minutes": None,
        "windows": [], "reason": None,
        "note": "Calculated from fresh bookings and personal limits using conservative local, bot-derived rules, "
                "not live upstream policy, a reservation or guaranteed physical access. "
                "Windows are alternatives sharing the same quota. Availability may change before confirmation.",
    }
    if start is not None:
        result["requested_interval"] = {"starts_at": start.isoformat(), "ends_at": end.isoformat()}
        if start <= now:
            return {**result, "reason": "past"}
        if start > now + _MUSIC_HORIZON:
            return {**result, "reason": "outside_booking_horizon"}
        if time_from < _MUSIC_OPEN or time_to > _MUSIC_CLOSE:
            return {**result, "reason": "outside_opening_hours"}
    if not now.date() <= day <= (now + _MUSIC_HORIZON).date():
        return {**result, "reason": "outside_booking_horizon"}
    try:
        profile = innohassle.my_music_room_profile(token)
    except innohassle.ServiceError as error:
        if error.status in {403, 404}:
            return {**(result if start is not None else {}),
                    "error": "Music Room registration/access could not be verified. "
                             "Check your registration in @InnoMusicRoomBot.", "code": "access_unverified"}
        raise
    status = profile.get("status") if isinstance(profile, dict) else None
    if status == "banned":
        return {**result, "reason": "access_denied"}
    if status not in {"free", "middle", "senior", "lord", "admin"}:
        raise ValueError("Unknown Music Room access status.")
    daily, weekly = innohassle.music_room_hours_left(token, day)
    bookings = innohassle.music_room_bookings(day, fresh=True)
    if not isinstance(bookings, list):
        raise ValueError("Invalid Music Room bookings response.")
    occupied = []
    for booking in bookings:
        booking_start, booking_end = _local(booking["time_start"]), _local(booking["time_end"])
        if booking_end <= booking_start:
            raise ValueError("Invalid Music Room booking interval.")
        occupied.append((booking_start, booking_end))
    now = _now()
    result["checked_at"] = now.isoformat()
    result["rules"]["latest_booking_start"] = (now + _MUSIC_HORIZON).isoformat()
    daily_minutes, weekly_minutes = max(0, int(daily * 60)), max(0, int(weekly * 60))
    result["remaining_daily_minutes"], result["remaining_weekly_minutes"] = daily_minutes, weekly_minutes
    quota = min(daily_minutes, weekly_minutes)
    if start is not None:
        if start <= now:
            result["reason"] = "past"
        elif start > now + _MUSIC_HORIZON:
            result["reason"] = "outside_booking_horizon"
        elif quota < duration_minutes:
            result["reason"] = "insufficient_quota"
        elif any(begin < end and start < finish for begin, finish in occupied):
            result["reason"] = "room_occupied"
            overlaps = []
            for begin, finish in sorted((max(start, begin), min(end, finish))
                                        for begin, finish in occupied if begin < end and start < finish):
                if overlaps and begin <= overlaps[-1][1]:
                    overlaps[-1] = (overlaps[-1][0], max(overlaps[-1][1], finish))
                else:
                    overlaps.append((begin, finish))
            result["occupied_intervals"] = [{"starts_at": begin.isoformat(), "ends_at": finish.isoformat()}
                                            for begin, finish in overlaps]
        else:
            result["windows"] = [{"start": time_from.strftime("%H:%M"), "end": time_to.strftime("%H:%M"),
                                  "latest_start": time_from.strftime("%H:%M"),
                                  "max_duration_minutes": duration_minutes}]
        return result
    result["windows"] = _music_windows(day, now, occupied, quota, duration_minutes)
    if not result["windows"]:
        result["reason"] = "insufficient_quota" if quota < (duration_minutes or 30) else "no_matching_window"
    return result


@tool(**metadata(write=True, usage="The music room is a separate service, never a classroom (rooms_book_room books classrooms). Times are local HH:MM. Book only the exact interval the user asked for. The host rechecks the asker's agenda before approval and again before execution. If it is taken or refused, report the reason and the returned alternatives; never pick another slot or retry."))
@result_boundary(write=True)
def music_book_music_room(
    day: date, time_from: ClockTime, time_to: ClockTime,
    *, token: str = Depends(require_innohassle),
) -> dict:
    """Book the music room after fresh personal access, quota and occupancy checks.

    Enforces the same conservative local 07:00–22:30 opening, half-hour grid and rolling
    seven-day start horizon as music_get_available_windows, including direct MCP calls.
    These are local bot-derived constraints, not a live upstream policy guarantee.
    Sign-in required; client hosts handle confirmation. Never retry unknown outcomes automatically.
    """
    from catix.innohassle import client as innohassle

    if problem := _future_span(_at(day, time_from), _at(day, time_to)):
        return invalid_arguments(problem)
    if time_from.minute % 30 or time_to.minute % 30:
        return invalid_arguments("Music Room bookings must start and end on the conservative local 30-minute grid.")
    start, end = (_at(day, time_from), _at(day, time_to))
    duration = int((end - start).total_seconds() // 60)
    try:
        available = _music_availability(day, duration, token)
    except Exception:
        # This block is read-only: unlike a POST/readback failure, nothing was written.
        return {"done": False, "code": "availability_unverified",
                "error": "Music Room access, quotas or occupancy could not be verified; nothing was booked."}
    if "error" in available:
        return {"done": False, **available}
    if not any(
        window["start"] <= time_from.strftime("%H:%M") <= window["latest_start"]
        and time_to.strftime("%H:%M") <= window["end"]
        and duration <= window["max_duration_minutes"]
        for window in available["windows"]
    ):
        return {"done": False, "code": available["reason"] or "no_matching_window",
                "error": "The requested interval is not available under the Music Room personal limits "
                         "and conservative local booking rules; nothing was booked."}
    try:
        booking = innohassle.book_music_room(token, start, end)
    except innohassle.ServiceError as e:
        return _refused(e, "The music room")
    return {
        "done": True,
        "booked": {"service": "music_room", "booking_id": str(booking.get("id")), **_span(start, end)},
        "note": "Booked: tell the asker. The booking is in their InNoHassle calendar.",
    }


@tool(**metadata(write=True, usage="Use an event id from events_get_university_events."))
@result_boundary(write=True)
def events_enroll_in_event(
    event_id: Annotated[str, Field(pattern="^[0-9a-f]{24}$")], leave: bool = False,
    *, token: str = Depends(require_innohassle),
) -> dict:
    """Enroll in or leave an InNoHassle event; external registrations return their link instead.

    Sign-in required; client hosts handle confirmation. Never retry unknown outcomes automatically.
    """
    from catix.innohassle import client as innohassle
    from catix.innohassle.mcp_public import _event_details

    try:
        event = innohassle.my_event(token, event_id)
        enrollment = (event.get("data") or {}).get("enrollment") or {}
        if not leave and enrollment.get("type") == "external":
            return {"done": False, "error": "This event uses external registration; open the organisers' page."}
        if not leave:
            start = datetime.fromisoformat(event['data']['starts_at'])
            capacity, count = enrollment.get('capacity'), event.get('enrolled_count')
            if (enrollment.get('type') != 'internal' or start.utcoffset() is None or start <= datetime.now(settings.tz)
                    or type(count) is not int or count < 0
                    or capacity is not None and (type(capacity) is not int or capacity < 0)):
                return {'done': False, 'error': 'Event enrollment is not available or could not be verified.'}
            if event['enrolled'] is not True and capacity is not None and count >= capacity:
                return {'done': False, 'error': 'Event is at capacity.'}
    except Exception:  # noqa: BLE001 - this check is read-only, so no write happened
        return {'done': False, 'error': 'The fresh enrollment check failed; nothing was written.'}
    if event['enrolled'] is not (not leave):
        try:
            (innohassle.unenroll if leave else innohassle.enroll)(token, event_id)
        except innohassle.ServiceError as e:
            return _refused(e, "InNoHassle Events")
        # Outside the definite-refusal handler: readback failure after POST is unknown.
        event = innohassle.my_event(token, event_id)
    if event['enrolled'] is not (not leave):
        return {'done': None, 'outcome': 'unknown', 'error': 'Enrollment could not be confirmed. Do not retry automatically.'}
    return {
        "done": True,
        "event_id": event_id,
        "enrolled": not leave,
        "enrollment_verified": True,
        "event": _event_details(event, event_id),
        "note": "Done: tell the asker. Their enrolments are in their InNoHassle calendar.",
    }
