"""The academic calendar (КУГ) of the table academic_calendar (docs/sources/academic_calendar.py) for study groups.

Maps a group like B26-CSE-01 to the programme rows of its year of study. No LangChain or pdfplumber here: the `core` profile uses it.
"""

import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from catix.db import pg

SOURCE_PAGE = "eduwiki/calendars/academiccalendar"  # the document path
SOURCE_URL = "https://eduwiki.innopolis.university/index.php/AcademicCalendar"

# The track of a group -> a keyword of the programme's профиль in the КУГ (2026/2027). A track not listed falls back to the default
# (bachelors) or to every programme of the year (masters), with a note.
BACHELOR_TRACKS = {"RO": "Робототехника", "RO15": "Робототехника", "MFAI": "Математические основы искусственного интеллекта",
                   "AI360": "AI360"}
BACHELOR_DEFAULT = "Инженерия информационных систем"
MASTER_TRACKS = {"AIDE": "Искусственный интеллект и инженерия данных", "SE": "Программная инженерия",
                 "SNE": "Инженерия безопасности систем и сетей", "RO": "Робототехника и компьютерное зрение",
                 "TE": "Информационное технологическое предпринимательство", "GD": "Управление разработкой компьютерных игр",
                 "CBS": "Кибербезопасность"}
GROUP = re.compile(r"^([BM])(\d{2})-([A-Z0-9]+)", re.IGNORECASE)


@dataclass
class Programme:
    level: str
    academic_year: int
    row_no: int
    direction: str
    profile: str
    course: int
    first_day: date
    periods: list[dict[str, Any]]
    public_holidays: list[date]
    file_url: str


def load() -> list[Programme]:
    with pg.connection() as conn:
        return pg.rows(conn, Programme, "SELECT level, academic_year, row_no, direction, profile, course, first_day, periods, "
                                        "public_holidays, file_url FROM academic_calendar ORDER BY level, academic_year, row_no")


def _key(s: str) -> str:
    return re.sub(r"\s+", "", s).casefold()  # (line breaks of the PDF split words)


def match(group: str, rows: list[Programme], year: int) -> list[Programme] | None:
    """The programmes of the group's year of study in the academic year `year`; None: not a programme group."""
    if group.casefold().startswith("phd"):
        return [r for r in rows if r.level == "phd" and r.academic_year == year]
    m = GROUP.match(group)
    if not m:
        return None
    bachelor = m.group(1).upper() == "B"
    level = "bachelor" if bachelor else "master"
    course = year % 100 - int(m.group(2)) + 1
    candidates = [r for r in rows if r.level == level and r.academic_year == year and r.course == course]
    track = m.group(3).upper()
    keyword = (BACHELOR_TRACKS.get(track, BACHELOR_DEFAULT) if bachelor else MASTER_TRACKS.get(track))
    if not keyword:
        return candidates
    chosen = [r for r in candidates if _key(keyword) in _key(r.profile)]
    return chosen or candidates


def _course(group: str, year: int) -> int | str:
    m = GROUP.match(group)
    return year % 100 - int(m.group(2)) + 1 if m else "?"


def lookup(groups: list[str], start: date, end: date) -> dict:
    rows = load()
    if not rows:
        return {"error": "The academic calendar is not loaded yet: search the documents for «календарный учебный график»."}
    spans = {r.academic_year: r.first_day for r in rows}  # (the earliest week 1 of the year: senior years start in the last week of August)
    for r in rows:
        spans[r.academic_year] = min(spans[r.academic_year], r.first_day)
    last = {y: max(r.first_day for r in rows if r.academic_year == y) + timedelta(days=363) for y in spans}
    years = sorted(y for y, first in spans.items() if first <= end and last[y] >= start)
    if not years:
        return {"error": f"No academic calendar covers {start}…{end}; loaded: {', '.join(f'{y}/{y + 1}' for y in sorted(spans))}."}
    notes: list[str] = []
    found: dict[tuple[str, int, int], tuple[Programme, list[str]]] = {}
    recognised = False
    for group in groups:
        for y in years:
            matched = match(group, rows, y)
            if matched is None:
                continue
            recognised = True
            if not matched:
                notes.append(f"{group}: the academic calendar {y}/{y + 1} has no programme of year {_course(group, y)}")
            elif len(matched) > 1 and not group.casefold().startswith("phd"):
                notes.append(f"{group}: several programmes of year {_course(group, y)} match; the asker's own one is not known: give each, named")
            for r in matched:
                found.setdefault((r.level, r.academic_year, r.row_no), (r, []))[1].append(group)
    if not recognised:
        return {"error": f"{', '.join(groups)}: not the study group of a programme (like B26-CSE-01); ask the asker for theirs."}
    calendars = []
    for r, matched_groups in found.values():
        y = r.academic_year
        calendars.append({
            "academic_year": f"{y}/{y + 1}",
            "programme": f"{r.direction} — {r.profile}" if r.profile else r.direction,
            "course": r.course,
            "groups": list(dict.fromkeys(matched_groups)),
            "file": r.file_url,
            "periods": [{k: p[k] for k in ("kind", "name", "from", "to")} for p in r.periods
                        if p["to"] >= start.isoformat() and p["from"] <= end.isoformat()],
            "public_holidays": [d.isoformat() for d in r.public_holidays if start <= d <= end],
        })
    if not calendars:
        return {"error": "; ".join(notes)}
    return {"calendars": calendars, **({"notes": notes} if notes else {})}
