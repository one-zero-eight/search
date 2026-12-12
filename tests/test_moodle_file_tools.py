"""The table of contents of a Moodle file (moodle_files.contents_of), the outline the reader sandbox parses, and the tools that
find and read a file by pages (agent/moodle_tools.py). Offline: the database reads are replaced."""

import dataclasses
import json
from types import SimpleNamespace

import pytest

from catix import moodle_files, moodle_sync
from catix.agent import moodle_tools
from catix.moodle_files import MoodleFile, contents_of


def entry(title, page, level=0):
    return {"level": level, "title": title, "page": page}


def test_contents_drop_generic_entries_and_merge_repeated_titles():
    outline = [entry("Slide 1: Intro", 1), entry("Slide 2: Strings", 2), entry("Slide 3: Strings", 3), entry("Slide 4", 4),
               entry("p0445", 5), entry("Arrays", 6)]
    assert contents_of(outline, [], 8) == {
        "contents": [{"title": "Intro", "pages": "1"}, {"title": "Strings", "pages": "2–5"}, {"title": "Arrays", "pages": "6–8"}],
        "contents_from": "outline",
    }


def test_a_level_zero_range_spans_its_children():
    outline = [entry("A", 1), entry("A.1", 2, 1), entry("A.2", 4, 1), entry("B", 6)]
    assert contents_of(outline, [], 7)["contents"] == [
        {"title": "A", "pages": "1–5"}, {"title": "A.1", "pages": "2–3", "level": 1},
        {"title": "A.2", "pages": "4–5", "level": 1}, {"title": "B", "pages": "6–7"},
    ]


def test_a_generic_outline_falls_back_to_page_titles():
    outline = [entry("Слайд 1", 1), entry("Слайд 2", 2), entry("Слайд 3", 3)]
    heads = [(1, "Intro\nx"), (2, "3/34\nAgenda"), (3, "Structures\n…"), (4, "Structures\n…"), (5, "Packed\n…")]
    found = contents_of(outline, heads, 5)
    assert found["contents_from"] == "page titles"
    assert [(c["title"], c["pages"]) for c in found["contents"]] == [
        ("Intro", "1"), ("Agenda", "2"), ("Structures", "3–4"), ("Packed", "5")]


def test_no_contents_when_nothing_tells_the_parts_apart():
    assert contents_of(None, [(p, "Same\nx") for p in range(1, 6)], 5) == {}


def test_contents_are_capped_and_children_go_first():
    many = [entry(f"T{i}", i + 1) for i in range(50)]
    found = contents_of(many, [], 50)
    assert len(found["contents"]) == 40 and found["contents_cut"] is True
    nested = [entry(f"T{i}", i + 1) for i in range(30)] + [entry(f"U{i}", 31 + i, 1) for i in range(20)]
    found = contents_of(nested, [], 60)
    assert len(found["contents"]) == 30 and all("level" not in c for c in found["contents"]) and "contents_cut" not in found


def pdf_with_outline(titles: list[tuple[str, int]], pages: int = 3) -> bytes:
    """A minimal PDF with `pages` blank pages and one top-level bookmark per (title, 0-based page)."""
    first_page = 4
    first_item = first_page + pages
    objects = {
        1: "<< /Type /Catalog /Pages 3 0 R /Outlines 2 0 R >>",
        2: f"<< /Type /Outlines /First {first_item} 0 R /Last {first_item + len(titles) - 1} 0 R /Count {len(titles)} >>",
        3: "<< /Type /Pages /Kids [" + " ".join(f"{first_page + i} 0 R" for i in range(pages)) + f"] /Count {pages} >>",
    }
    for i in range(pages):
        objects[first_page + i] = "<< /Type /Page /Parent 3 0 R /MediaBox [0 0 200 200] >>"
    for i, (title, page) in enumerate(titles):
        number = first_item + i
        links = (f" /Prev {number - 1} 0 R" if i else "") + (f" /Next {number + 1} 0 R" if i < len(titles) - 1 else "")
        objects[number] = f"<< /Title ({title}) /Parent 2 0 R{links} /Dest [{first_page + page} 0 R /Fit] >>"
    body = b"%PDF-1.4\n"
    offsets = {}
    for number, text in objects.items():
        offsets[number] = len(body)
        body += f"{number} 0 obj\n{text}\nendobj\n".encode()
    xref = len(body)
    body += f"xref\n0 {len(objects) + 1}\n".encode() + b"0000000000 65535 f \n"
    body += b"".join(f"{offsets[n]:010d} 00000 n \n".encode() for n in objects)
    return body + f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()


def test_the_reader_sandbox_reads_the_outline_of_a_pdf_only():
    data = pdf_with_outline([("Intro", 0), ("Planes", 2)])
    assert moodle_files.read_outline(data, ".pdf") == [entry("Intro", 1), entry("Planes", 3)]
    assert moodle_files.read_outline(b"hello", ".txt") == []


def test_the_reader_sandbox_renders_pdf_pages_as_jpeg():
    count, images = moodle_files.render_pages(pdf_with_outline([("Intro", 0)], pages=3), ".pdf", 2, 5)
    assert count == 3 and len(images) == 2 and all(image.startswith(b"\xff\xd8") for image in images)


# ---- the tools

PAGES = [(1, "a" * 600), (2, "b" * 600), (3, "c" * 600), (4, "d" * 600)]
SHA = "ab" * 32


def a_file(status="read"):
    return MoodleFile(SHA, "Lecture 5.pdf", "Course one", "Course one › Week 1 › Lecture 5 › Lecture 5.pdf", "https://m/x.pdf", 2048, None,
                      status, 4, None, [entry("Intro", 1), entry("Planes", 3)], False)


@pytest.fixture
def rt(monkeypatch):
    monkeypatch.setattr(moodle_tools, "READ_CHARS", 1000)
    monkeypatch.setattr(moodle_sync, "scopes", lambda uid, groups, ids=None: [moodle_sync.Scope("u", 1, True)])
    monkeypatch.setattr(moodle_files, "files", lambda found, words=None, sha256=None: [a_file()])
    monkeypatch.setattr(moodle_files, "file_pages", lambda sha: (PAGES, True))
    monkeypatch.setattr(moodle_files, "heads", lambda shas: {})
    return SimpleNamespace(state={"messages": [], "sources": {}}, config={"configurable": {"thread_id": "t"}}, tool_call_id="x",
                           context=SimpleNamespace(innohassle_id="u", verified_study_groups=()))


def payload(cmd):
    return json.loads(cmd.update["messages"][0].content)


def test_a_long_file_is_read_by_pages_with_its_contents(rt):
    first = payload(moodle_tools.read_moodle_file.func(runtime=rt, file="ab" * 6))
    assert (first["read"], first["next_page"]) == ([1, 1], 2)
    assert first["contents_from"] == "outline"
    assert [(c["title"], c["pages"]) for c in first["contents"]] == [("Intro", "1–2"), ("Planes", "3–4")]
    part = payload(moodle_tools.read_moodle_file.func(runtime=rt, file="ab" * 6, page_from=3, page_to=4))
    assert (part["read"], part["next_page"]) == ([3, 3], 4)
    assert "contents" not in part
    assert "ocr" not in first


def test_a_file_read_by_ocr_is_marked(rt, monkeypatch):
    monkeypatch.setattr(moodle_files, "files", lambda found, words=None, sha256=None: [dataclasses.replace(a_file(), ocr=True)])
    assert "ocr" in payload(moodle_tools.read_moodle_file.func(runtime=rt, file="ab" * 6))


def test_a_backwards_range_is_refused(rt):
    assert payload(moodle_tools.read_moodle_file.func(runtime=rt, file="ab" * 6, page_from=3, page_to=2))["error"].startswith(
        "page_to must not be before page_from")


def test_find_lists_files_with_contents(rt):
    found = payload(moodle_tools.find_moodle_files.func(runtime=rt))
    [item] = found["files"]
    assert item["file"] == SHA[:12] and item["contents"]


def test_a_file_not_read_yet_can_still_be_cited(rt, monkeypatch):
    monkeypatch.setattr(moodle_files, "files", lambda found, words=None, sha256=None: [a_file("queued")])
    result = payload(moodle_tools.read_moodle_file.func(runtime=rt, file="ab" * 6))
    assert "not read yet" in result["error"] and result["ref"]
