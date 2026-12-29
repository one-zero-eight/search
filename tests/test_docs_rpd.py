"""Course programmes (РПД): what code reads from an archive's cell, a file name and the header of a programme (rpd.py)."""

import httpx
import pytest

from catix.docs.sources.rpd import name_of, programme_label


def test_course_programmes_use_the_shared_safe_archive_reader(tmp_path, monkeypatch, docs_db):
    import tempfile
    import zipfile
    from catix.docs.sources import archive_documents, archives, regulations, rpd

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(rpd.time, "sleep", lambda _: None)
    url = "https://innopolis.university/programme.zip"
    monkeypatch.setattr(rpd, "archives", lambda *a: [{"url": url, "ext": "zip", "title": "1 семестр", "year": 2026,
                                                    "programme": "бакалавриата: Информатика"}])
    name = "Б1.О.18_Численные_методы.pdf"

    def download(source, destination, *, allowed):
        with zipfile.ZipFile(destination, "w") as archive:
            archive.writestr(name, b"%PDF course")
        return {}

    monkeypatch.setattr(archive_documents, "download", download)
    called = []
    unpack = archives.unpack
    monkeypatch.setattr(archives, "unpack", lambda path, dest: called.append(path) or unpack(path, dest))
    monkeypatch.setattr(regulations, "extract", lambda *a: ("1. Цель программы " * 70, "text layer", 0))
    assert rpd.fetch() == 1 and len(called) == 1
    key, row = next(iter(rpd.load().items()))
    assert row["member"] == name and row["code"] == "Б1.О.18" and row["name"] == "Численные методы"
    assert rpd.text_of(key).startswith("1. Цель программы")
    assert list(tmp_path.iterdir()) == []  # the archive and its files are gone with their temporary folder
    (doc,) = rpd.compile_all()
    assert doc.path == f"course-programmes/{key}" and doc.meta["archive_member"] == name and len(doc.meta["archive_sha256"]) == 64


def test_course_archive_download_is_bounded(tmp_path, monkeypatch, docs_db):
    import tempfile

    from catix.docs.sources import archive_documents, archives, regulations, rpd

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(regulations, "PAUSE", 0)
    monkeypatch.setattr(rpd.time, "sleep", lambda _: None)
    monkeypatch.setattr(rpd, "archives", lambda *a: [{"url": "https://innopolis.university/a.zip", "ext": "zip", "title": "Courses"}])
    def too_large(url, destination, *, allowed):
        destination.write_bytes(b"partial")
        raise archives.ArchiveError("limit", "too large")
    monkeypatch.setattr(archive_documents, "download", too_large)
    assert rpd.fetch() == 0
    assert list(tmp_path.iterdir()) == []


def test_an_archive_that_cannot_be_unpacked_is_not_asked_again_at_once(tmp_path, monkeypatch, docs_db):
    from catix.docs.sources import archive_documents, archives, rpd

    monkeypatch.setattr(rpd.time, "sleep", lambda _: None)
    url = "https://innopolis.university/broken.zip"
    monkeypatch.setattr(rpd, "archives", lambda *a, **k: [{"url": url, "ext": "zip", "title": "Courses", "year": 2026, "programme": "бакалавриата: Информатика"}])
    downloads = []
    monkeypatch.setattr(archive_documents, "download", lambda source, destination, **_: [downloads.append(source), destination.write_bytes(b"not an archive")] and {})

    def broken(path, dest):
        raise archives.ArchiveError("corrupt", "broken")

    monkeypatch.setattr(archives, "unpack", broken)
    assert rpd.fetch() == 0 and len(downloads) == 1
    assert "failed" in rpd.remote()[url]
    assert rpd.fetch() == 0 and len(downloads) == 1  # (recent: not tried again yet)
    assert rpd.refresh() == 1  # a failed one counts as changed and is dropped from the notes
    assert url not in rpd.remote()

HEADER = """Председатель Ученого совета
А.В. Гасников
РАБОЧАЯ ПРОГРАММА ДИСЦИПЛИНЫ (МОДУЛЯ)
Б1.О.18 Современные численные методы
оптимизации в обучении
09.03.01 Информатика и вычислительная
Направление подготовки
"""


def test_the_name_comes_from_the_header_not_the_cut_file_name():
    _, code, name = name_of(HEADER, "Визуализация_Б1.О.18_МОИИ_2025_Современные численные методы (5 с.)_25.12.2025.pdf")
    assert (code, name) == ("Б1.О.18", "Современные численные методы оптимизации в обучении")


def test_the_cell_gives_the_level_and_a_short_programme():
    level, label = programme_label("Передовая инженерная школа: бакалавриата: 09.03.01 Информатика и вычислительная техника; "
                                   "Направленность программы (профиль) – Инженерия информационных систем*")
    assert level == "бакалавриат"
    assert label == "ПИШ, бакалавриат 09.03.01 Информатика и вычислительная техника, профиль «Инженерия информационных систем»"
    assert programme_label("подготовки кадров высшей квалификации: 1.2.2. Математическое моделирование")[0] == "аспирантура"
    assert programme_label("Образовательная программа высшего образования - бакалавриата: 09.03.01 Информатика и вычислительная техника; "
                           "Направленность программы (профиль) – AI360: Инженерия данных") == (
        "бакалавриат", "бакалавриат 09.03.01 Информатика и вычислительная техника, профиль «AI360: Инженерия данных»")  # (no 'программа')
    assert programme_label("Образовательная программа среднего профессионального образования - программа подготовки специалистов среднего звена: "
                           "09.02.07 Информационные системы и программирование; Квалификация – Программист; База обучения - 9 классов") == (
        "СПО", "СПО 09.02.07 Информационные системы и программирование, квалификация «Программист», после 9 классов")
    assert programme_label("Образовательная программа среднего профессионального образования - программа подготовки специалистов среднего звена: "
                           "09.02.11 Разработка и управление программным обеспечением; Квалификация – Программист; Направленность - Разработка "
                           "информационных систем; База обучения - 9 классов")[1] == (
        "СПО 09.02.11 Разработка и управление программным обеспечением, квалификация «Программист», направленность «Разработка информационных систем», после 9 классов")


def _listed(db, listed, *, page="https://innopolis.university/sveden/education", verified=True):
    """The archives as the university's site links them: document rows linked from a live page with the text of the link
    (the title) and the cell of the table (contexts_of) of each."""
    from catix.docs.sources import sites

    db.execute("INSERT INTO crawl_urls (address, url, site, kind, every, state, validators) VALUES (%s, %s, 'university', 'page', '7 days', 'ok', %s::jsonb)",
               (sites.address(page), page, '{"disclosure_verified": true}' if verified else '{}'))
    for i, d in enumerate(listed):
        db.execute("INSERT INTO crawl_urls (address, url, site, kind, every, state, doc_key, ext) VALUES (%s, %s, 'university', 'document', '7 days', 'ok', %s, %s)",
                   (sites.address(d["url"]), d["url"], d.get("key", f"site-university-{i}"), d.get("ext", "7z")))
        db.execute("INSERT INTO crawl_links (src, dst, anchor, context) VALUES (%s, %s, %s, %s)", (sites.address(page), sites.address(d["url"]), d["title"], d["context"]))


@pytest.mark.parametrize("source_ok, origin_ok", [(False, True), (True, False), (True, True)])
def test_programme_selection_requires_disclosure_page_and_archive_origin(docs_db, source_ok, origin_ok):
    """DOCS-PROGRAMME-PROVENANCE: normal crawling never promotes a third-party caption."""
    from catix.docs.sources import rpd, sites
    from tests.crawl_helpers import WORDS, put

    page = rpd.DISCLOSURE if source_ok else "https://innopolis.university/other"
    archive = ("https://innopolis.university" if origin_ok else "https://apply.innopolis.university") + "/upload/programme.zip"
    html = f"""<html><title>Education</title><p>{WORDS}</p>
    <p>бакалавриата: Информатика</p>
    <table><tr><th>Год</th><th>Рабочие программы дисциплин</th></tr>
    <tr><td>2025</td><td><a href="{archive}">Семестр</a></td></tr></table></html>"""
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=html, headers={"content-type": "text/html"}))) as client:
        assert sites.read_page(client, put(page, "university"))
    actual = [a["url"] for a in rpd.pending()]
    assert actual == ([archive] if source_ok and origin_ok else [])


def test_an_archive_keeps_the_address_it_was_read_under(monkeypatch, docs_db):
    from catix.docs.sources import rpd

    cell = "бакалавриата: 09.03.01 Информатика — 2025 — Рабочие программы дисциплин (модулей)"
    _listed(docs_db, [{"url": "https://innopolis.university/%D0%A0%D0%9F%D0%94%201.7z", "ext": "7z", "title": "1 семестр", "context": cell}])
    monkeypatch.setattr(rpd, "load", lambda: {"rpd-1-x": {"archive": "https://innopolis.university/РПД 1.7z"}})
    (archive,) = rpd.archives()
    assert archive["url"] == "https://innopolis.university/РПД 1.7z" and archive["year"] == 2025 and archive["programme"] == "бакалавриата: 09.03.01 Информатика"


def test_the_files_of_an_archive_stay_documents_until_rpd_has_read_it(monkeypatch, docs_db):
    from catix.docs.sources import regulations, rpd

    cell = "бакалавриата: 09.03.01 Информатика — 2025 — Рабочие программы дисциплин (модулей)"
    url = "https://innopolis.university/upload/x/РПД%201.7z"
    key = "site-university-x-rpd-1"
    _listed(docs_db, [{"url": url, "title": "1 семестр", "context": cell, "key": key}])
    monkeypatch.setattr(regulations, "DOCS", {})
    monkeypatch.setattr(rpd, "load", lambda: {})
    assert key not in regulations.all_docs()  # (new: rpd reads it, not the documents' reader too)
    docs_db.execute("INSERT INTO archives (key, url, status, members) VALUES (%s, %s, 'ready', '[]')", (key, url))
    assert key in regulations.all_docs()  # (read as documents before rpd took it: its files are not lost meanwhile)
    monkeypatch.setattr(rpd, "load", lambda: {"rpd-1-x": {"archive": url, "sha256": "ab"}})
    assert key in regulations.all_docs()  # legacy extraction is not verified
    rpd.put_remote(url, {"origin_verified": True})
    assert key not in regulations.all_docs()  # (its courses are rpd's pages now)


def test_a_cohort_whose_links_are_dead_gives_way_to_the_one_before(monkeypatch, docs_db):
    from catix.docs.sources import rpd

    cell = "магистратуры: 09.04.01 Информатика; Направленность программы (профиль) – Кибербезопасность* — {} — Рабочие программы дисциплин"
    listed = [{"url": f"https://innopolis.university/{y}-{s}.7z", "ext": "7z", "title": f"{s} семестр", "context": cell.format(y)}
              for y, n in ((2025, 3), (2026, 4)) for s in range(1, n + 1)]
    _listed(docs_db, listed)
    assert {a["year"] for a in rpd.archives()} == {2025, 2026}  # every cohort by default (WIKI_RPD_ALL_YEARS)
    assert {a["year"] for a in rpd.archives(all_years=False)} == {2026}
    dead = {f"https://innopolis.university/2026-{s}.7z" for s in (1, 2, 3)}
    assert {a["year"] for a in rpd.archives(all_years=False, dead=dead)} == {2025}


def test_a_programme_of_a_cohort_no_longer_taken_has_no_document(monkeypatch, docs_db):
    from catix.docs.sources import rpd

    cell = "магистратуры: 09.04.01 Информатика; Направленность программы (профиль) – Кибербезопасность* — 2026 — Рабочие программы дисциплин"
    url = "https://innopolis.university/a.7z"
    gone = "https://innopolis.university/gone.7z"
    _listed(docs_db, [{"url": url, "ext": "7z", "title": "1 семестр", "context": cell}])
    note = {"archive": url, "sha256": "0" * 64, "member": "a.pdf", "programme": "магистратура", "level": "", "year": 2026,
            "code": "", "name": "A", "fetched_at": "2026-01-01T00:00:00+00:00", "method": "text layer"}
    rpd.put("rpd-1-x", note, "1. Цель программы\nтекст")
    rpd.put("rpd-2-y", {**note, "archive": gone}, "1. Цель программы\nтекст")
    assert not rpd.compile_all()  # legacy archive bytes are not evidence of origin
    rpd.put_remote(url, {"origin_verified": True})
    rpd.put_remote(gone, {"origin_verified": True})
    assert [d.path for d in rpd.compile_all()] == ["course-programmes/rpd-1-x"]


def test_the_programmes_and_their_texts_live_in_the_table(docs_db):
    from catix.docs.sources import rpd

    entry = {"archive": "https://x/a.7z", "sha256": "0" * 64, "name": "A", "year": 2026, "fetched_at": "2026-01-01T00:00:00+00:00"}
    rpd.put("rpd-1-x", entry, "text")
    rpd.put("rpd-2-y", {"archive": "https://x/b.7z", "skipped": "404 on the site"})
    assert rpd.load() == {"rpd-1-x": entry, "rpd-2-y": {"archive": "https://x/b.7z", "skipped": "404 on the site"}}
    assert rpd.text_of("rpd-1-x") == "text" and rpd.text_of("rpd-2-y") is None and rpd.text_of("nope") is None
    rpd.put("rpd-1-x", {**entry, "name": "B"})  # (a put without a text keeps the text)
    assert rpd.text_of("rpd-1-x") == "text" and rpd.load()["rpd-1-x"]["name"] == "B"
    assert rpd.dead_links({"a": {"archive": "u", "skipped": "404 on the site"}}) == {"u"}


def test_what_the_site_said_of_an_archive_is_kept_by_its_address(docs_db):
    from catix.docs.sources import rpd

    signature = {"etag": "abc", "length": 12}
    rpd.put_remote("https://x/a.7z", signature)
    rpd.put_remote("https://x/b.7z", {"failed": "corrupt", "tried_at": "2026-01-01T00:00:00+00:00"})
    assert rpd.remote() == {"https://x/a.7z": signature, "https://x/b.7z": {"failed": "corrupt", "tried_at": "2026-01-01T00:00:00+00:00"}}
    rpd.drop_remote("https://x/b.7z")
    assert list(rpd.remote()) == ["https://x/a.7z"]
