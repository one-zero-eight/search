"""The assistant's reads of the asker's Moodle data (moodle_sync.py, moodle_files.py): the text of course files and course pages
(the `moodle` source of the search tool), `get_my_moodle` for deadlines, grades, announcements, exams and courses,
`find_moodle_files` to find and send a course file, `read_moodle_file` to read its pages. For a user signed in on
innohassle.ru with Moodle sync on in the InNoHassle browser extension, and for the members of a verified study group of a user who
syncs: they read the materials and dates the course's owner shares, never grades or statuses."""

import math
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from langchain.tools import ToolRuntime
from langchain_core.tools import tool
from langgraph.types import Command
from pydantic import BaseModel, ConfigDict, Field, model_validator

from catix import moodle_files, moodle_sync
from catix.agent.sources import Collector
from catix.moodle_files import MoodleFile, contents_of
from catix.settings import settings

PIECE_TEXT = 1500
LIMIT = 6
DEADLINE_DAYS = 14
ANNOUNCEMENT_DAYS = 30
MAX_ITEMS = 40
TEXT_MAX = 1000
FILE_ID = 12  # hex chars of a file's sha256 shown as `file`
MAX_FILES = 30
CONTENTS_FILES = 5  # listed files that carry contents
READ_CHARS = 12000  # one read: ~5k tokens
TIME_FORMAT = "%Y-%m-%d %a %H:%M"
MAX_VIEW_PAGES = 5
OCR_NOTE = "read from a scan by OCR: letters, numbers and formulas may be misread"

NOT_ALLOWED = (
    "Moodle data is read only for a user signed in on innohassle.ru with Moodle sync on in the InNoHassle browser extension, "
    "or whose verified study group shares it."
)


def asker(runtime: ToolRuntime) -> tuple[str | None, tuple[str, ...]]:
    """(the asker's InNoHassle id, their verified study groups) of this question."""
    context = runtime.context
    return getattr(context, "innohassle_id", None), tuple(getattr(context, "verified_study_groups", ()) or ())


def pdf_ref(url: str, page: int | None) -> str:
    """The link of a piece: a PDF opens on its page."""
    return f"{url}#page={page}" if page and urlsplit(url).path.lower().endswith(".pdf") else url


def fetch(queries: list[str], runtime: ToolRuntime, rerank: bool = True) -> list | None:
    """The pieces of the asker's Moodle courses (and those their verified study group shares) that answer the queries;
    None when the asker has no access to Moodle data."""
    innohassle_id, study_groups = asker(runtime)
    if not innohassle_id and not study_groups:
        return None
    return moodle_files.search(innohassle_id, queries, study_groups=study_groups, limit=LIMIT, rerank=rerank)


def render(hits: list, collector: Collector) -> dict:
    """Pieces with the course path, the page of a PDF and a ref to cite."""
    pieces = []
    for h in hits:
        title = f"{h.title} (p. {h.page})" if h.page else h.title
        piece = {"ref": collector.add_moodle(title, pdf_ref(h.url, h.page), {"sha256": h.sha256, "filename": h.title} if h.sha256 else None),
                 "kind": h.kind, "course": h.course, "path": h.path, "page": h.page, "shared": h.shared, "section": h.heading,
                 "text": h.text[:PIECE_TEXT]}
        if h.sha256:
            piece["file"] = h.sha256[:FILE_ID]
        pieces.append({k: v for k, v in piece.items() if k != "page" or v is not None})
    result: dict = {"total": len(hits), "pieces": pieces}
    if not hits:
        result["note"] = ("Nothing found in the asker's Moodle courses or those their study group shares (Moodle sync may be "
                          "off, or the files are not read yet).")
    return result


class GetMyMoodleArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    what: Literal["deadlines", "grades", "announcements", "exams", "courses"] = Field(
        description="exams: when and where a course's exam, midterm, test or retake is (date, time, room as the course wrote them, "
        "from its Moodle pages and announcements): use it first for any question about an exam; deadlines: assignments, quizzes "
        "and other Moodle events due in the dates; grades; announcements posted in the dates; courses: names, dates, completion"
    )
    course: str | None = Field(None, max_length=200, description="Words of the course's name, to read only its data")
    date_from: date | None = Field(
        None,
        description="YYYY-MM-DD. deadlines: default today; announcements: default 30 days ago. Not used for grades, exams and courses.",
    )
    date_to: date | None = Field(
        None, description="YYYY-MM-DD inclusive. deadlines: default date_from + 13 days; announcements: default today."
    )

    @model_validator(mode="before")
    @classmethod
    def without_injected_runtime(cls, values):
        if isinstance(values, dict) and isinstance(values.get("runtime"), ToolRuntime):
            return {key: value for key, value in values.items() if key != "runtime"}
        return values


def local(moment: datetime | None) -> str | None:
    return moment.astimezone(settings.tz).strftime(TIME_FORMAT) if moment else None


def local_day(moment: datetime | None) -> str | None:
    return moment.astimezone(settings.tz).strftime("%Y-%m-%d") if moment else None


def _scope(runtime: ToolRuntime, course: str | None) -> tuple[list[moodle_sync.Scope], str | None]:
    """The courses the asker reads (narrowed to `course`), or the error to tell the model."""
    innohassle_id, study_groups = asker(runtime)
    if not innohassle_id and not study_groups:
        return [], NOT_ALLOWED
    everything = moodle_sync.scopes(innohassle_id, study_groups)
    if not everything:
        return [], ("No Moodle data: the asker turns on Moodle sync in the InNoHassle browser extension, or a member of "
                    "their verified study group shares course materials.")
    if course:
        ids = moodle_sync.matching_course_ids(everything, course)
        if not ids:
            return [], "No course of the user matches that name: read without `course`, or with what=\"courses\" for the names."
        return [s for s in everything if s.course_id in ids], None
    return everything, None


@tool(args_schema=GetMyMoodleArgs)
def get_my_moodle(
    runtime: ToolRuntime,
    what: Literal["deadlines", "grades", "announcements", "exams", "courses"],
    course: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> dict:
    """The asker's Moodle data as the InNoHassle browser extension last synced it: deadlines, grades, announcements, exams (dates,
    times and rooms of exams, midterms and tests from the course pages), courses.
    Also the courses a member of the asker's verified study group shares (`shared: true`): their dates and announcements, never
    anyone else's grades or status. For questions about course material use search with sources=["moodle"]."""
    found, error = _scope(runtime, course)
    if error:
        return {"error": error}
    innohassle_id, _ = asker(runtime)
    today = datetime.now(settings.tz).date()
    result: dict = {"what": what}
    if what in ("deadlines", "announcements"):
        if what == "deadlines":
            start = date_from or today
            end = date_to or start + timedelta(days=DEADLINE_DAYS - 1)
        else:
            end = date_to or today
            start = date_from or end - timedelta(days=ANNOUNCEMENT_DAYS - 1)
        if end < start:
            return {"error": "date_to must not be before date_from."}
        since = datetime.combine(start, time.min, settings.tz)
        until = datetime.combine(end + timedelta(days=1), time.min, settings.tz)
        result["range"] = [start.isoformat(), end.isoformat()]
        if what == "deadlines":
            raw = sorted(moodle_sync.deadlines(innohassle_id, found, since, until, filtered=bool(course)), key=lambda i: i["due"])
            items = [{**i, **{k: local(i[k]) for k in ("due", "cutoff", "opens") if k in i}} for i in raw]
        else:
            items = [{**i, "posted": local(i["posted"]), "text": i["text"][:TEXT_MAX]} for i in moodle_sync.announcements(found, since, until)]
    elif what == "grades":
        items = grades(innohassle_id, found)
    elif what == "exams":
        items = [{**i, "posted": local(i["posted"])} if i["kind"] == "announcement" else i for i in moodle_sync.exams(found, TEXT_MAX)]
    else:
        items = [{**i, "starts": local_day(i["starts"]), "ends": local_day(i["ends"])} for i in moodle_sync.courses(found)]
    result |= {"items": items[:MAX_ITEMS], "total": len(items), "truncated": len(items) > MAX_ITEMS}
    if not items:
        result["note"] = "Nothing of that kind in the asker's Moodle data or what their study group shares, as of the last sync."
    elif result["truncated"]:
        result["note"] = f"Only the first {MAX_ITEMS} are shown: narrow by course or dates."
    return result


def grades(innohassle_id: str | None, found: list[moodle_sync.Scope]) -> list[dict]:
    """The asker's own grades (never a shared owner's) in the courses in scope."""
    own = {s.course_id for s in found if s.own}
    data = moodle_sync.overview(innohassle_id) if innohassle_id and own else None
    if data is None:
        return []
    names = {c.course_id: c.fullname for c in data.courses}
    return [
        {"course": names.get(g.course_id, ""), "shared": False, "name": g.name, "grade": g.grade_text,
         "percentage": g.percentage_text, "max": g.grade_max, "feedback": (g.feedback or "")[:TEXT_MAX] or None,
         "graded_at": local(g.graded_at)}
        for g in data.grades
        if g.item_type != "category" and g.course_id in own
    ]


class FindMoodleFilesArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(
        None,
        max_length=200,
        description="Words of the file's name or of its module or section, as Moodle writes them (mostly English: 'lecture 5', "
        "'lab 3', 'syllabus'). Omit to list all the files (of `course`).",
    )
    course: str | None = Field(None, max_length=200, description="Words of the course's name, to look only in it")

    @model_validator(mode="before")
    @classmethod
    def without_injected_runtime(cls, values):
        if isinstance(values, dict) and isinstance(values.get("runtime"), ToolRuntime):
            return {key: value for key, value in values.items() if key != "runtime"}
        return values


class ReadMoodleFileArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file: str = Field(
        pattern=r"^[0-9a-f]{12,64}$", description="The `file` of a find_moodle_files result or of a moodle piece of search"
    )
    page_from: int = Field(1, ge=1, description="The first page (slide) to read: the start of a contents entry")
    page_to: int | None = Field(
        None, ge=1, description="The last page to read (inclusive): the end of a contents entry; omit to read on"
    )

    @model_validator(mode="before")
    @classmethod
    def without_injected_runtime(cls, values):
        if isinstance(values, dict) and isinstance(values.get("runtime"), ToolRuntime):
            return {key: value for key, value in values.items() if key != "runtime"}
        return values


def _ref(f: MoodleFile, collector: Collector) -> str:
    return collector.add_moodle(f.filename, f.url, {"sha256": f.sha256, "filename": f.filename} if f.stored else None)


def _file_item(f: MoodleFile, collector: Collector) -> dict:
    item: dict = {"ref": _ref(f, collector), "name": f.filename, "path": f.path, "course": f.course, "shared": f.shared, "text": f.status}
    if f.sha256:
        item["file"] = f.sha256[:FILE_ID]
    if f.pages:
        item["pages"] = f.pages
    if f.size_bytes:
        item["size_kb"] = math.ceil(f.size_bytes / 1024)
    if f.modified_at:
        item["modified"] = local_day(f.modified_at)
    return item


@tool(args_schema=FindMoodleFilesArgs)
def find_moodle_files(runtime: ToolRuntime, name: str | None = None, course: str | None = None) -> Command:
    """The files of the asker's Moodle courses, and of those their verified study group shares, by the name of the file, its
    module or section, or the course. Each has a `ref`: cite it to send the file (the source list under the answer lets the user
    download it); and a `file` to read it with read_moodle_file. The first files that can be read come with their `contents`
    (sections and their pages, from the file's outline or its page titles). `text` says if it can be read: read, queued (not read
    yet), not_uploaded or not_offered (only its Moodle link), skipped or failed. For what the files say use search with
    sources=["moodle"]."""
    collector = Collector(runtime)
    found, error = _scope(runtime, course)
    if error:
        return collector.result({"error": error}, "find_moodle_files")
    listed = moodle_files.files(found, words=name)
    shown = listed[:MAX_FILES]
    items = [_file_item(f, collector) for f in shown]
    readable = [(f, item) for f, item in zip(shown, items) if f.status == "read" and f.pages]
    with_contents = readable[:CONTENTS_FILES]
    found_heads = moodle_files.heads([f.sha256 for f, _ in with_contents])
    for f, item in with_contents:
        item |= contents_of(f.outline, found_heads.get(f.sha256, []), f.pages)
    result: dict = {"total": len(listed), "files": items}
    notes = []
    if not listed:
        notes.append("No file of the asker's courses matches: try other words (Moodle names are mostly English), list the "
                     "course's files without name, or search their content with search(sources=[\"moodle\"]).")
    if len(listed) > MAX_FILES:
        notes.append(f"Only the first {MAX_FILES} are shown: narrow by name or course.")
    if len(readable) > CONTENTS_FILES:
        notes.append(f"Contents are given for the first {CONTENTS_FILES} files; read_moodle_file gives another file's contents.")
    if notes:
        result["note"] = " ".join(notes)
    return collector.result(result, "find_moodle_files")


UNREAD = {
    "queued": "The file is not read yet (it waits in the queue): it can be sent, its text is not available yet.",
    "not_uploaded": "The browser extension has not uploaded this file: only its Moodle link can be sent, its text is not available.",
    "not_offered": "Files of this type or size are not read: only its Moodle link can be sent.",
    "skipped": "This file was not read ({note}): it can be sent, its text is not available.",
    "failed": "Reading this file failed ({note}): it can be sent, its text is not available.",
}


def _text(pages: list[tuple[int, str]]) -> dict:
    """As many whole pages as fit in READ_CHARS (at least one, cut if longer), and where to go on."""
    taken: list[tuple[int, str]] = []
    total = 0
    cut = None
    for number, text in pages:
        if taken and total + len(text) > READ_CHARS:
            break
        if len(text) > READ_CHARS:
            text, cut = text[:READ_CHARS], number
        taken.append((number, text))
        total += len(text)
    result: dict = {
        "read": [taken[0][0], taken[-1][0]],
        "text": "\n\n".join(f"--- page {p} ---\n{t}" for p, t in taken),
    }
    if len(taken) < len(pages):
        result["next_page"] = pages[len(taken)][0]
    if cut is not None:
        result["cut"] = f"Page {cut} is longer than one read; its end is cut."
    return result


def _find_file(
    innohassle_id: str | None, study_groups: tuple[str, ...], file: str
) -> tuple[MoodleFile | None, str | None]:
    """One of the asker's files by its `file` (a sha256 prefix), or the error to tell the model."""
    found = moodle_sync.scopes(innohassle_id, study_groups)
    listed = moodle_files.files(found, sha256=file) if found else []
    if not listed:
        return None, "No such file among the asker's Moodle files: use the `file` of a find_moodle_files or search result."
    if len(listed) > 1:
        return None, "Several files start with that `file`: give the whole id from the result."
    return listed[0], None


@tool(args_schema=ReadMoodleFileArgs)
def read_moodle_file(runtime: ToolRuntime, file: str, page_from: int = 1, page_to: int | None = None) -> Command:
    """Read pages of one of the asker's Moodle files (a contents entry, or from the start); `next_page` goes on. A file longer
    than one read comes with its `contents`: read only the entries the question needs and say which pages you read. Cite its
    `ref`; name the pages in the answer."""
    collector = Collector(runtime)

    def done(payload: dict) -> Command:
        return collector.result(payload, "read_moodle_file")

    innohassle_id, study_groups = asker(runtime)
    if not innohassle_id and not study_groups:
        return done({"error": NOT_ALLOWED})
    if page_to is not None and page_to < page_from:
        return done({"error": "page_to must not be before page_from."})
    f, error = _find_file(innohassle_id, study_groups, file)
    if f is None:
        return done({"error": error})
    head: dict = {"ref": _ref(f, collector), "name": f.filename, "path": f.path, "course": f.course, "shared": f.shared}
    if f.status != "read":
        return done({**head, "error": UNREAD[f.status].format(note=f.note or "no reason given")})
    if f.ocr:
        head["ocr"] = OCR_NOTE
    pages, paged = moodle_files.file_pages(f.sha256)
    if not pages:
        return done({**head, "error": "No text was found in this file (pictures only, or a scan that could not be read): it can still be sent."})
    last = max(f.pages or 0, pages[-1][0]) if paged else pages[-1][0]
    head["pages"] = last
    if not paged:
        head["note"] = "This file has no pages: its parts are numbered as pages."
    end = page_to or last
    wanted = [(p, t) for p, t in pages if page_from <= p <= end]
    if not wanted:
        return done({**head, "error": f"No text on pages {page_from}–{end}; the file has {last} pages."})
    if paged and page_from == 1 and page_to is None and sum(len(t) for _, t in pages) > READ_CHARS:
        head |= contents_of(f.outline, [(p, t[:300]) for p, t in pages], last)
    return done({**head, **_text(wanted)})


def view_pages(
    innohassle_id: str | None, study_groups: tuple[str, ...], file: str, page_from: int, page_to: int | None
) -> tuple[dict, list[bytes]]:
    """Pages page_from..page_to (page_from alone without page_to) of one of the asker's Moodle files as JPEG images, and what
    they are; ({"error": ...}, []) when they cannot be shown."""
    if not innohassle_id and not study_groups:
        return {"error": NOT_ALLOWED}, []
    end = page_to or page_from
    if end < page_from:
        return {"error": "page_to must not be before page_from."}, []
    if end - page_from + 1 > MAX_VIEW_PAGES:
        return {"error": f"At most {MAX_VIEW_PAGES} pages a call: narrow page_from–page_to."}, []
    f, error = _find_file(innohassle_id, study_groups, file)
    if f is None:
        return {"error": error}, []
    head: dict = {"name": f.filename, "path": f.path, "course": f.course, "shared": f.shared, "url": f.url}
    not_held = "The server does not hold this file: only its Moodle `url` can be opened."
    if not f.stored:
        return {**head, "error": not_held}, []
    if Path(f.filename).suffix.lower() in (".txt", ".md"):
        return {**head, "error": "A text file has no page images: read_moodle_file gives its exact text."}, []
    try:
        rendered = moodle_files.page_images(f.sha256, page_from, end)
    except (moodle_files.ReadFailed, moodle_files.OcrAway):
        return {**head, "error": "The pages of this file could not be rendered."}, []
    if rendered is None:
        return {**head, "error": not_held}, []
    count, images = rendered
    head["pages"] = count
    if not images:
        return {**head, "error": f"No page {page_from}: the file has {count} pages."}, []
    head["shown"] = [page_from, page_from + len(images) - 1]
    if f.ocr:
        head["ocr"] = OCR_NOTE
    return head, images


MOODLE_TOOLS = [get_my_moodle, find_moodle_files, read_moodle_file]
