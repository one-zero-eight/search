"""The asker's whole agenda: InNoHassle feeds and bookings merged with the local AI Calendar and Moodle deadlines; read by MCP account_get_my_schedule."""

from datetime import date, datetime, time, timedelta

from catix import moodle_sync, personal_calendar
from catix.settings import settings

MAX_EVENTS = 40


def calendar_item(event: personal_calendar.PersonalEvent) -> dict:
    """An event of the AI Calendar as the model sees it, with the id remove_from_ai_calendar takes."""
    start = event.starts_at.astimezone(settings.tz)
    item: dict = {
        "calendar_event_id": event.id, "date": start.strftime("%Y-%m-%d %a"), "title": event.title,
        "all_day": event.all_day, "starts_at": event.starts_at.isoformat(),
        "ends_at": event.ends_at.isoformat() if event.ends_at is not None else None,
    }
    if not event.all_day:
        end = event.ends_at.astimezone(settings.tz) if event.ends_at else None
        item["time"] = f"{start:%H:%M}" + (f"-{end:%H:%M}" if end else "")
    if event.room:
        item["place"] = event.room
    if event.source_url:
        item["source"] = event.source_url
    return item


def events_between(key: str, start: date, end: date) -> list[dict]:
    """The AI Calendar's events, with one extra row to detect truncation."""
    first = datetime.combine(start, time.min, settings.tz)
    found = personal_calendar.between(key, first, datetime.combine(end + timedelta(days=1), time.min, settings.tz),
                                      limit=MAX_EVENTS + 1)
    return [calendar_item(e) for e in found]


def read_ai_calendar(key: str, start: date, end: date) -> dict:
    """Read the local calendar for an explicit period."""
    events = events_between(key, start, end)
    result: dict = {"range": [start.isoformat(), end.isoformat()], "events": events[:MAX_EVENTS],
                    "truncated": len(events) > MAX_EVENTS}
    if result["truncated"]:
        result["note"] = "Only the first 40 AI Calendar events are shown; narrow the dates. Availability is not verified."
    if not events:
        result["note"] = "No event of the AI Calendar in this period. Add through an answer button or an approved AI Calendar action on the site."
    return result


_MOODLE_FIELDS = ("course", "shared", "url", "submission_status", "grading_status", "attempts_allowed", "attempts_used",
                  "best_grade", "max_grade", "event_type", "pending")


def _moodle_row(item: dict) -> dict:
    """One moodle_sync.deadlines() item as an agenda row."""
    due = item["due"].astimezone(settings.tz)
    row = {"kind": "deadline", "deadline_type": item["kind"], "title": item["name"],
           "date": f"{due:%Y-%m-%d %a}", "time": f"{due:%H:%M}", "starts_at": due.isoformat()}
    row.update({k: item[k] for k in _MOODLE_FIELDS if item.get(k) is not None})
    for k in ("cutoff", "opens"):
        if item.get(k) is not None:
            row[k] = item[k].astimezone(settings.tz).isoformat()
    return row


def read_moodle(innohassle_id: str, study_groups: list[str], start: date, end: date) -> dict:
    """Moodle deadlines for an explicit period."""
    period = [start.isoformat(), end.isoformat()]
    found = moodle_sync.scopes(innohassle_id, study_groups)
    if not found:
        return {"range": period, "not_synced": True}
    since = datetime.combine(start, time.min, settings.tz)
    until = datetime.combine(end + timedelta(days=1), time.min, settings.tz)
    rows = [_moodle_row(i) for i in sorted(moodle_sync.deadlines(innohassle_id, found, since, until),
                                           key=lambda i: i["due"])]
    return {"range": period, "events": rows[:MAX_EVENTS], "truncated": len(rows) > MAX_EVENTS}



def _event(row, source):
    item = dict(row)
    if (not item.get("starts_at") and not item.get("date")) or any(
            item.get(key) is not None and not isinstance(item[key], str) for key in ("title", "date", "time")):
        raise ValueError("Unreadable calendar event.")
    if "source" in item:
        item["source_url"] = item.pop("source")
    item["source"] = source
    item.setdefault("kind", item.get("service", "personal" if source == "ai_calendar" else "class"))
    for field in ("starts_at", "ends_at"):
        value = item.get(field)
        if value is not None:
            parsed = datetime.fromisoformat(value)
            if parsed.utcoffset() is None:
                raise ValueError("Calendar timestamp has no timezone.")
            item[field] = parsed.astimezone(settings.tz).isoformat()
        else:
            item[field] = None
    if source == "ai_calendar" and item.get("all_day") is True and item["starts_at"]:
        if item["ends_at"] and datetime.fromisoformat(item["ends_at"]) <= datetime.fromisoformat(item["starts_at"]):
            raise ValueError("Calendar end must be after its start.")
        start = datetime.combine(datetime.fromisoformat(item["starts_at"]).date(), time.min, settings.tz)
        end = datetime.combine(datetime.fromisoformat(item["ends_at"]).date(), time.min, settings.tz) if item["ends_at"] else start + timedelta(days=1)
        item.update(starts_at=start.isoformat(), ends_at=max(end, start + timedelta(days=1)).isoformat())
    return item


def merge_schedule(period, external, local, moodle=None):
    """Keep usable components when another source fails; never mistake partial for empty.

    A None part was not requested. not_synced means Moodle sync is off; it does not make the agenda incomplete."""
    events, sources, not_read, source_errors = [], {}, [], {}
    parts = [("innohassle", external, ("schedule", "bookings")), ("ai_calendar", local, ("events",)),
             ("moodle", moodle, ("events",))]
    for source, data, fields in parts:
        if data is None:
            continue
        if isinstance(data, dict) and data.get("not_synced") is True and data.get("range") == period:
            sources[source] = {"status": "not_synced", "truncated": False}
            continue
        if (not isinstance(data, dict) or "error" in data or data.get("range") != period):
            sources[source] = {"status": "unavailable", "truncated": False}
            reason = "sign_in_required" if isinstance(data, dict) and data.get("sign_in_required") is True else "unavailable"
            if isinstance(data, dict) and "error" in data and data.get("code") in ("upstream_timeout", "mcp_timeout"):
                reason = data["code"]
                source_errors[source] = reason
            not_read.append(f"{source}: {reason}")
            continue
        problems = data.get("not_read", [])
        problems = list(problems) if isinstance(problems, list) and all(isinstance(p, str) for p in problems) else ["unreadable source status"]
        if source == "innohassle" and "source_errors" in data:
            failures = data["source_errors"]
            if not isinstance(failures, dict) or any(
                    key not in ("class", "sport", "event", "music_room", "rooms") or code != "upstream_timeout"
                    for key, code in failures.items()):
                problems.append("unreadable source status")
            else:
                for component, code in failures.items():
                    source_errors[f"{source}.{component}"] = code
                    problems.append(f"{component}: {code}")
        truncated = bool(data.get("truncated") or data.get("more") or (source != "ai_calendar" and data.get("note")))
        if source == "ai_calendar" and isinstance(data.get("events"), list):
            truncated |= len(data["events"]) >= MAX_EVENTS and data.get("truncated") is not False
        if truncated:
            problems.append("truncated; narrow the dates")
        read = False
        for field in fields:
            rows = data.get(field)
            if not isinstance(rows, list):
                problems.append(f"{field}: unreadable")
                continue
            read = True
            for row in rows:
                try:
                    if not isinstance(row, dict):
                        raise ValueError
                    events.append(_event(row, source))
                except (TypeError, ValueError):
                    problems.append(f"{field}: unreadable event")
        sources[source] = {"status": "partial" if problems and read else "unavailable" if not read else "complete",
                           "truncated": truncated}
        not_read.extend(f"{source}: {problem}" for problem in dict.fromkeys(problems))
    events.sort(key=lambda item: (item.get("starts_at") or item.get("date", ""), item.get("title") or ""))
    return {"range": period, "timezone": str(settings.tz), "events": events, "total": len(events),
            "sources": sources,
            "complete": all(s["status"] == "complete" for s in sources.values() if s["status"] != "not_synced"),
            "not_read": not_read, "source_errors": source_errors,
            "truncated": any(s["truncated"] for s in sources.values()),
            "checked_at": datetime.now(settings.tz).isoformat()}
