"""The academic calendar (КУГ): the parser on synthetic pdfplumber tables, the group -> programme map, and the agent's tool."""

import json
import types
from datetime import date, datetime

import pytest

from catix.agent import tools
from catix.db import academic_calendar as cal
from catix.docs.sources import academic_calendar as parser
from catix.settings import settings
from tests.test_docs_search import hit


def day_rows(*, monday_empty=True):
    rows = []
    for d in range(7):
        w = [""] * 52
        for i in range(52):
            n = i + 1
            w[i] = "Т" if n <= 15 else "Э" if n <= 17 else "К" if n == 18 else "*" if n == 19 else "К" if n == 20 else ""
        if d == 0 and monday_empty:
            w[0] = ""
        rows.append(["", "", "", "", *w])
    return rows


def table(*, week1="60-13", days=None, no="3"):
    head = [no, "09.03.01 Информатика и\nвычислительная техника", "Инженерия информационных систем", "I", *[""] * 52]
    dates = ["", "", "", "", week1, *[""] * 51]
    numbers = ["", "", "", "", *map(str, range(1, 53))]
    return [head, dates, numbers, *(days if days is not None else day_rows())]


def test_programmes_reads_periods_across_holiday_week():
    [p] = parser.programmes([table()], "bachelor", 2026)
    assert p["course"] == 1 and p["row_no"] == 3 and p["direction"] == "09.03.01 Информатика и вычислительная техника"
    assert p["periods"][0]["from"] == "2026-09-01"  # the empty Monday 08-31 is skipped
    exams = next(x for x in p["periods"] if x["kind"] == "exams")
    assert (exams["from"], exams["to"]) == ("2026-12-14", "2026-12-27")
    vacation = [x for x in p["periods"] if x["kind"] == "vacation"]
    assert len(vacation) == 1 and (vacation[0]["from"], vacation[0]["to"]) == ("2026-12-28", "2027-01-17")
    assert p["public_holidays"] == [date(2027, 1, 4 + i) for i in range(7)]


@pytest.mark.parametrize("bad", ["week1", "code", "rows"])
def test_programmes_refuses_what_it_cannot_read(bad):
    if bad == "week1":
        t = table(week1="07-14")
    elif bad == "code":
        days = day_rows()
        days[2][10] = "X"
        t = table(days=days)
    else:
        t = table(days=day_rows()[:6])
    with pytest.raises(ValueError):
        parser.programmes([t], "bachelor", 2026)


def row(level, year, no, direction, profile, course):
    return cal.Programme(level, year, no, direction, profile, course, date(year, 8, 31), [], [], "https://disk")


ROWS = [
    row("bachelor", 2026, 2, "09.03.01", "Математические основы\nискусственного интеллекта", 1),
    row("bachelor", 2026, 3, "09.03.01", "Инженерия информационных систем", 1),
    row("bachelor", 2026, 6, "09.03.01", "Инженерия информационных систем", 2),
    row("bachelor", 2026, 8, "15.03.06", "Робототехника", 3),
    row("bachelor", 2026, 9, "09.03.01", "Инженерия информационных систем", 3),
    row("bachelor", 2026, 10, "09.03.01", "AI360", 3),
    row("bachelor", 2026, 11, "09.03.01", "Инженерия информационных систем", 4),
    row("bachelor", 2026, 12, "09.03.01", "Инженерия информационных систем", 4),
    row("master", 2026, 1, "09.04.01", "Программная инженерия", 1),
    row("master", 2026, 3, "09.04.01", "Информационное технологическое предпринимательство", 1),
    row("phd", 2026, 1, "1.2", "", 1),
    row("phd", 2026, 2, "1.2", "", 2),
]


@pytest.mark.parametrize("group,expected", [
    ("B26-CSE-01", [3]), ("B26-MFAI-01", [2]), ("B25-DSAI-01", [6]), ("B24-CBS-01", [9]), ("B24-RO-01", [8]),
    ("B24-AI360-01", [10]), ("M26-SE-01", [1]), ("M26-TE-01", [3]),
])
def test_a_group_maps_to_its_programme(group, expected):
    level = "master" if group.startswith("M") else "bachelor"
    assert [r.row_no for r in (cal.match(group, ROWS, 2026) or []) if r.level == level] == expected


def test_unmatched_tracks_and_non_programme_groups():
    assert [r.row_no for r in cal.match("B23-RO-01", ROWS, 2026) or []] == [11, 12]  # no robotics row in year 4: all year-4 rows
    assert cal.match("AWA-I-1", ROWS, 2026) is None
    assert len(cal.match("PhD-1", ROWS, 2026) or []) == 2


def runtime():
    ctx = types.SimpleNamespace(verified_study_groups=("B26-CSE-01",), study_group="B26-CSE-01",
                                asked_at=datetime(2026, 12, 1, tzinfo=settings.tz))
    return types.SimpleNamespace(state={"messages": [], "sources": {}}, config={"configurable": {"thread_id": "t"}},
                                 tool_call_id="x", context=ctx)


def call(monkeypatch, pages, **kw):
    r = cal.Programme("bachelor", 2026, 3, "09.03.01", "Инженерия информационных систем", 1, date(2026, 8, 31), [
        {"code": "Т", "kind": "study", "name": "study", "from": "2026-09-01", "to": "2026-11-29"},
        {"code": "К", "kind": "vacation", "name": "каникулы", "from": "2026-12-27", "to": "2027-01-17"}], [], "https://disk")
    monkeypatch.setattr(tools.academic_calendar, "load", lambda: [r])
    monkeypatch.setattr(tools.doc_store, "page", lambda path: pages)
    out = tools.get_academic_calendar.func(runtime=runtime(), **kw)
    return json.loads(out.update["messages"][0].content)


def test_the_tool_answers_with_a_ref_and_only_the_coming_periods(monkeypatch):
    payload = call(monkeypatch, [hit()])
    assert payload["ref"] == "m0"
    periods = payload["calendars"][0]["periods"]
    assert [p["kind"] for p in periods] == ["vacation"]


def test_the_tool_refuses_a_group_the_question_does_not_name(monkeypatch):
    assert call(monkeypatch, [hit()], group="B25-CSE-01") == {"error": tools.GROUP_UNKNOWN}


def test_without_the_document_the_source_url_is_given(monkeypatch):
    payload = call(monkeypatch, [])
    assert "ref" not in payload and payload["source"] == cal.SOURCE_URL
