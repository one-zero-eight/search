"""The sites of the university's services (sources/sites.py): what code reads from a page, which links it follows, which documents it hands on."""

import dataclasses
import re
from datetime import timedelta

import httpx
import pytest

from catix.docs import frontier, notes
from catix.docs.sources import crawl, regulations, sites
from catix.docs.sources.sites import canonical, read
from tests import crawl_helpers as h
from tests.crawl_helpers import WORDS


@pytest.fixture(autouse=True)
def fresh_caches(monkeypatch):
    """What sites.py remembers of a site (the lines its pages repeat, its robots.txt) is not carried from a test to the next."""
    monkeypatch.setattr(sites, "_common", {})
    monkeypatch.setattr(sites, "_robots", {})


PAGE = """<html><head><title>Проживание студентов</title><script>var x = "<p>not text</p>";</script></head><body>
<nav><a href="/roomfund/">Номерной фонд</a></nav>
<h1>Проживание студентов</h1>
<div class="t-text">Студенты размещаются в номерах кампуса.<br>Заселение в корпусе №5.</div>
<div class="t-text">Студенты размещаются в номерах кампуса.<br>Заселение в корпусе №5.</div>
<div>1</div><div>Final exams are scheduled within the exam period.</div>
<ul><li>WiFi zone</li><li>24-hour laundry room</li></ul>
<a href="/upload/docs-hotel/Правила проживания.pdf">Правила</a>
<a href="https://hotel.innopolis.university/upload/docs-hotel/%D0%9F%D1%80%D0%B0%D0%B2%D0%B8%D0%BB%D0%B0%20%D0%BF%D1%80%D0%BE%D0%B6%D0%B8%D0%B2%D0%B0%D0%BD%D0%B8%D1%8F.pdf">Правила проживания</a>
</body></html>"""


def test_a_page_becomes_markdown_without_its_scripts_and_repeats():
    title, text, _ = read(PAGE, "https://hotel.innopolis.university/studentaccommodation/")
    assert title == "Проживание студентов"
    assert "not text" not in text
    assert text.count("Студенты размещаются в номерах кампуса.") == 1  # (Tilda repeats a block for phones)
    assert "## Проживание студентов" in text.splitlines()
    assert "- WiFi zone" in text.splitlines()


def test_a_counter_is_not_an_item():
    html = ("<html><body><p>110</p><p>бюджетных мест в бакалавриате</p><p>50</p><p>бюджетных мест в магистратуре</p>"
            "<p>1</p><p>Apply online.</p><p>2</p><h2>Pass the exams</h2></body></html>")
    lines = read(html, "https://new.innopolis.university/en/grant/")[1].splitlines()
    assert "50" in lines and "бюджетных мест в магистратуре" in lines  # (new.innopolis.university: a count of places, not item 50)
    assert "**1.** Apply online." in lines and "## **2.** Pass the exams" in lines


def test_one_file_written_three_ways_is_one_document_with_its_fullest_name():
    _, _, links = read(PAGE, "https://hotel.innopolis.university/studentaccommodation/")
    files = {canonical(url) for url, _ in links if url.endswith(".pdf")}
    assert len(files) == 1
    assert max((a for u, a in links if u.endswith(".pdf")), key=len) == "Правила проживания"


def test_past_events_old_copies_and_the_other_language_are_not_followed():
    campus, hotel = sites.SITES["campuslife"], sites.SITES["hotel"]
    assert sites._taken(campus, "https://campuslife.innopolis.ru/handbook")
    assert sites._taken(campus, "https://campuslife.innopolis.ru/springball2022")  # (past events are the wiki's record)
    assert sites._taken(campus, "https://campuslife.innopolis.ru/innobootcamp2022") and sites._taken(campus, "https://campuslife.innopolis.ru/ibc")
    assert not sites._taken(campus, "https://campuslife.innopolis.ru/handbook_old")
    assert sites._taken(hotel, "https://hotel.innopolis.university/en/contacts/")  # (its English copy is a text of its own)
    assert sites.language_of(hotel, "en-contacts") == "en" and sites.language_of(hotel, "contacts") == "ru"
    assert not sites._taken(hotel, "https://hotel.innopolis.university/zayavkanabronirovanie/")
    assert not sites._taken(hotel, "https://example.com/")
    assert not sites._taken(hotel, "https://hotel.innopolis.university/upload/docs-hotel/x.pdf")  # (a document, not a page)


def test_the_documents_of_a_site_go_to_the_regulations_with_a_readable_key(docs_db):
    url = canonical("https://hotel.innopolis.university/upload/docs-hotel/Приложение к приказу_Правила _размещения 2025 год (2).pdf")
    h.document(url, "hotel", "Правила", linked_by="hotel")
    (key, doc), = sites.docs().items()
    assert key.startswith("site-hotel-") and "-prilozhenie-k-prikazu-pravila" in key
    assert doc["title"] == "Приложение к приказу Правила размещения 2025 год"  # the link text says too little: the file's name
    assert doc["section"] == "site/hotel" and doc["ext"] == "pdf" and "audience" not in doc  # (the hotel names no readers: everyone)


def test_a_table_row_is_one_line_with_its_header_marked_whatever_breaks_its_cells_hold():
    html = ("<table><tr><th>ФИО</th><th>Образование</th></tr>"
            "<tr><td>Бегишева А. А.</td><td><p>Высшее: учитель географии</p><p>Высшее: инженер</p></td></tr></table><p>После</p>")
    _, text, _ = read(html, "https://innopolis.university/sveden/employees")
    assert text.splitlines() == ["| ФИО | Образование |", "| --- | --- |", "| Бегишева А. А. | Высшее: учитель географии Высшее: инженер |", "После"]


MEDIA = """<html><head><title>Бакалавриат</title></head><body>
<h1>Бакалавриат</h1>
<p>Подробнее о <a href="/bachelors/ds-ai/">Data Science</a> и <a href="https://example.org/a b(1)">внешней странице</a>, <a href="#top">наверх</a>, <a href="mailto:a@b.ru">почта</a>.</p>
<a href="/grant/"><div>Подать заявку на грант</div></a>
<a href="/photo/"><img src="/i/small.jpg" data-original="https://cdn.example/big/campus.jpg" alt="Кампус [летом]"></a>
<img src="data:image/gif;base64,AAAA"><img src="/img/logo.png" alt="logo"><img src="/i/px.jpg" width="1" height="1"><img src="/a/menu.svg">
<iframe src="https://www.youtube.com/embed/abc123"></iframe><iframe src="https://maps.example/embed?x=1"></iframe>
<video><source src="/media/tour.mp4"></video>
<div data-videolazy-id="xyz" data-videolazy-type="youtube"></div>
<table><tr><th>Программа</th></tr><tr><td><a href="/p/1/">Магистратура</a></td></tr></table>
</body></html>"""


def test_links_stay_in_the_text_where_the_page_has_them():
    lines = read(MEDIA, "https://apply.innopolis.university/bachelors/")[1].splitlines()
    assert ("Подробнее о [Data Science](https://apply.innopolis.university/bachelors/ds-ai/) и "
            "[внешней странице](https://example.org/a%20b%281%29), наверх, почта.") in lines  # (a fragment and a mailto: are words)
    assert "[Подать заявку на грант](https://apply.innopolis.university/grant/)" in lines  # (a block inside the link)
    assert "| [Магистратура](https://apply.innopolis.university/p/1/) |" in lines  # (a link in a table cell)


def test_pictures_and_videos_are_links_and_the_decorations_are_not():
    text = read(MEDIA, "https://apply.innopolis.university/bachelors/")[1]
    assert "[![Кампус летом](https://cdn.example/big/campus.jpg)](https://apply.innopolis.university/photo/)" in text  # (the picture of Tilda, in a link)
    assert text.count("![") == 2 and "![logo](https://apply.innopolis.university/img/logo.png)" in text  # (a data: picture, a pixel and an svg are not content; a logo is: a partner's)
    assert "[▶ video](https://www.youtube.com/watch?v=abc123)" in text and "maps.example" not in text
    assert "[▶ video](https://apply.innopolis.university/media/tour.mp4)" in text
    assert "[▶ video](https://www.youtube.com/watch?v=xyz)" in text


def _site_root(monkeypatch, pages):
    monkeypatch.setattr(sites, "SITES", {"hotel": sites.SITES["hotel"]})
    for slug, (url, text) in pages.items():
        h.page(url, "hotel", slug, text, sha256="a" * 64)


def _documents() -> dict:
    """The documents compile_all makes, by path."""
    docs, _ = sites.compile_all()
    return {d.path: d for d in docs}


def test_the_pages_of_a_site_go_to_a_folder_of_their_own_and_keep_the_addresses_of_the_site(monkeypatch, docs_db):
    _site_root(monkeypatch, {
        "home": ("https://hotel.innopolis.university/", f"{WORDS} [Номера](https://hotel.innopolis.university/rooms/) ![Фото](https://cdn.example/a.jpg)"),
        "rooms": ("https://hotel.innopolis.university/rooms/", f"{WORDS} [На главную](https://hotel.innopolis.university/) [Скрытая](https://hotel.innopolis.university/gone/)"),
    })
    docs = _documents()
    assert sorted(docs) == ["sites/hotel/home", "sites/hotel/rooms"]
    home, rooms = docs["sites/hotel/home"].body, docs["sites/hotel/rooms"].body
    assert "[Номера](https://hotel.innopolis.university/rooms/)" in home and "![Фото](https://cdn.example/a.jpg)" in home
    assert "[На главную](https://hotel.innopolis.university/)" in rooms and "[Скрытая](https://hotel.innopolis.university/gone/)" in rooms


def test_a_site_may_keep_its_sitemap_elsewhere(monkeypatch, docs_db):
    site = sites.Site("https://wp.example/", "ru", "a centre", r"^nothing$", sitemap="wp-sitemap.xml", max_pages=10)
    monkeypatch.setitem(sites.SITES, "wp", site)
    maps = {"/wp-sitemap.xml": "<sitemapindex><sitemap><loc>https://wp.example/wp-sitemap-posts-team-1.xml</loc></sitemap></sitemapindex>",
            "/wp-sitemap-posts-team-1.xml": "<urlset><url><loc>https://wp.example/team/ivanov/</loc></url></urlset>"}

    class Client(h.MockGet):
        def get(self, url):
            path = httpx.URL(url).path
            if path in maps:
                return httpx.Response(200, headers={"content-type": "application/xml"}, text=maps[path], request=httpx.Request("GET", url))
            return httpx.Response(200, headers={"content-type": "text/html"}, text=f"<html><p>{WORDS} {path}</p></html>", request=httpx.Request("GET", url))

    listing = h.put("https://wp.example/wp-sitemap.xml", "wp", kind="listing")
    assert h.crawl(Client()) == 2
    assert "team-ivanov" in h.by_slug("wp")  # (no link leads there: the sitemap does)
    assert (h.row_of(listing.url).state, h.row_of(listing.url).text) == ("ok", None)  # (the listing is read for its links, it is no page)
    assert [r["dst"] for r in docs_db.execute("SELECT dst FROM crawl_links WHERE src = %s", (listing.address,)).fetchall()] == ["https://wp.example/team/ivanov"]


WALLED = '<html><head><title>Вы не робот?</title></head><body><div class="smart-captcha">Подтвердите, что вы не робот</div></body></html>'


def test_a_page_a_bot_check_answers_for_is_asked_again_and_never_kept(monkeypatch, docs_db):
    monkeypatch.setattr(sites, "BOT_PAUSE", 0)
    site = sites.Site("https://club.timepad.example/", "ru", "a club", r"^nothing$", sitemap=False, max_pages=10)
    monkeypatch.setitem(sites.SITES, "club", site)
    start = h.put("https://club.timepad.example/", "club", pinned=True)

    class Wall(h.MockGet):
        asks = 0

        def get(self, url):
            Wall.asks += 1
            body = WALLED if Wall.asks <= 2 else f"<html><head><title>Club</title></head><body><p>{WORDS}</p></body></html>"
            return httpx.Response(200, headers={"content-type": "text/html"}, text=body, request=httpx.Request("GET", url))

    assert sites.read_page(Wall(), start) is True
    assert Wall.asks == 3 and (start.state, start.slug) == ("ok", "home")  # (the wall let the third ask through, the page was read)

    class NeverLets(h.MockGet):
        def get(self, url):
            return httpx.Response(200, headers={"content-type": "text/html"}, text=WALLED, request=httpx.Request("GET", url))

    sites.read_page(NeverLets(), h.row_of(start.url))
    home = h.row_of(start.url)  # (a read that met only the wall keeps the page it read before)
    assert home.state == "ok" and "Вы не робот" not in home.text and WORDS in home.text
    new = h.put("https://club.timepad.example/other", "club")
    sites.read_page(NeverLets(), new)
    assert (new.state, new.why, new.text) == ("tried", "a bot check", None)


MENU = " ".join(f"раздел{chr(1072 + i % 26)}{chr(1072 + i // 26)}" for i in range(60))


def test_a_page_read_with_half_its_words_gone_waits_for_the_next_read_to_read_it_so(monkeypatch, docs_db):
    site = sites.Site("https://unit.example/", "ru", "a unit", r"^nothing$", sitemap=False, max_pages=10)
    monkeypatch.setitem(sites.SITES, "unit", site)
    labels = {"/": "Главная", "/a/": "Первая", "/b/": "Вторая"}
    shown = {path: f"{label} {WORDS}" for path, label in labels.items()}

    class Client(h.MockGet):
        def get(self, url):
            path = httpx.URL(url).path
            html = (f"<html><head><title>{labels[path]}</title></head><body><div><a href='/'>Главная</a> <a href='/a/'>Первая</a> "
                    f"<a href='/b/'>Вторая</a></div><p>{MENU}</p><h1>{labels[path]}</h1><p>{shown[path]}</p></body></html>")
            return httpx.Response(200, headers={"content-type": "text/html"}, text=html, request=httpx.Request("GET", url))

    def read_a() -> tuple[bool, frontier.Row]:
        row = h.row_of("https://unit.example/a/")
        changed = sites.read_page(Client(), row)
        return changed, h.row_of(row.url)

    h.put("https://unit.example/", "unit", pinned=True)
    assert h.crawl(Client()) == 3
    shown["/a/"] = "Ведутся работы"  # (the menu is most of the page still: its own words are what went)
    changed, row = read_a()
    assert not changed and WORDS in row.text and row.short_words < 10 and row.state == "ok"
    shown["/a/"] = f"Первая {WORDS}"  # (it was the read)
    changed, row = read_a()
    assert not changed and WORDS in row.text and row.short_words is None
    shown["/a/"] = "Ведутся работы"
    changed, row = read_a()
    assert not changed and WORDS in row.text and row.short_words is not None
    changed, row = read_a()  # (two reads in a row found it so: it is the page now)
    assert changed and "Ведутся работы" in row.text and WORDS not in row.text and row.short_words is None


def _unit(monkeypatch, **fields) -> sites.Site:
    """The site of a few pages at unit.example the tests of the reading crawl, its start page the row they begin with."""
    site = sites.Site("https://unit.example/", "ru", "a unit", r"^nothing$", **{"sitemap": False, "max_pages": 10, **fields})
    monkeypatch.setitem(sites.SITES, "unit", site)
    h.put("https://unit.example/", "unit", pinned=True)
    return site


def _linked_pages(links: dict[str, list[str]], status: dict[str, int]):
    labels = {"/": "Главная", "/a/": "Первая", "/b/": "Вторая"}

    class Client(h.MockGet):
        def get(self, url):
            path = httpx.URL(url).path
            menu = " ".join(f"<a href='{link}'>{labels[link]}</a>" for link in links[path])
            html = f"<html><head><title>{labels[path]}</title></head><body><div>{menu}</div><h1>{labels[path]}</h1><p>{labels[path]} {WORDS}</p></body></html>"
            return httpx.Response(status.get(path, 200), headers={"content-type": "text/html"}, text=html, request=httpx.Request("GET", url))

    return Client()


def test_a_page_not_found_is_missing_and_gone_when_the_next_read_finds_it_so_too(monkeypatch, docs_db):
    _unit(monkeypatch)
    status: dict[str, int] = {}
    client = _linked_pages({"/": ["/a/", "/b/"], "/a/": [], "/b/": []}, status)
    assert h.crawl(client) == 3
    a = "https://unit.example/a/"
    status["/a/"] = 404
    row = h.row_of(a)
    assert sites.read_page(client, row) is False and (row.state, row.why) == ("missing", "404") and WORDS in row.text  # (kept until the next read finds it so)
    assert h.by_slug("unit")["a"].state == "missing" and "a" in {r.slug for r in frontier.live_pages("unit")}
    del status["/a/"]  # (the site was down)
    row = h.row_of(a)
    assert sites.read_page(client, row) is False and (row.state, row.why) == ("ok", None)
    status["/a/"] = 404
    row = h.row_of(a)
    sites.read_page(client, row)
    assert row.state == "missing"
    assert sites.read_page(client, row) is True  # (the documents of the site may change: the page left the search)
    assert (row.state, row.why, row.text) == ("gone", "404", None) and "a" not in {r.slug for r in frontier.live_pages("unit")}


def test_a_page_no_live_page_links_any_more_leaves_the_search_when_the_sweep_finds_it_so_for_a_week(monkeypatch, docs_db):
    _unit(monkeypatch)
    links = {"/": ["/a/", "/b/"], "/a/": [], "/b/": []}
    client = _linked_pages(links, {})
    assert h.crawl(client) == 3
    links["/"] = ["/a/"]  # (the one change is the start page: its menu lost the link)
    sites.read_page(client, h.row_of("https://unit.example/"))
    assert frontier.sweep()["pages unlinked"] == 0  # (unlinked since today: kept for the week)
    b = h.row_of("https://unit.example/b/")
    assert b.state == "ok" and b.unlinked_since is not None and h.row_of("https://unit.example/a/").unlinked_since is None
    monkeypatch.setattr(frontier, "UNLINKED_GRACE", timedelta(0))
    assert frontier.sweep()["pages unlinked"] == 1
    assert sorted(r.slug for r in frontier.live_pages("unit")) == ["a", "home"]
    assert h.row_of("https://unit.example/b/") is None  # (gone and linked by nothing: dropped)


def test_a_document_no_page_links_any_more_is_kept_marked_as_no_longer_on_the_site_when_it_was_read(monkeypatch, docs_db):
    monkeypatch.setattr(regulations, "DOCS", {})
    monkeypatch.setattr(sites, "SITES", {"hotel": sites.Site("https://hotel.innopolis.university/", "ru", "the hotel", r"^nothing$", sitemap=False, max_pages=10)})
    files = {"/upload/a.pdf": "Правила проживания в гостинице", "/upload/b.pdf": "Положение об оплате проживания", "/upload/c.pdf": "Памятка гостю гостиницы"}

    class Client(h.MockGet):
        def get(self, url):
            links = " ".join(f"<a href='{path}'>{name}</a>" for path, name in files.items())
            html = f"<html><head><title>Гостиница</title></head><body><h1>Гостиница</h1><p>{WORDS}</p><p>Документы</p><p>{links}</p></body></html>"
            return httpx.Response(200, headers={"content-type": "text/html"}, text=html, request=httpx.Request("GET", url))

    start = h.put("https://hotel.innopolis.university/", "hotel", pinned=True)
    assert sites.read_page(Client(), start)
    urls = {name: canonical(f"https://hotel.innopolis.university/upload/{name}.pdf") for name in "abc"}
    keys = {name: sites.doc_key("hotel", url) for name, url in urls.items()}
    assert set(sites.docs()) == set(keys.values())
    notes.put_text(keys["b"], "", "Положение об оплате проживания. " + WORDS * 3)  # (b was read, c never)
    notes.put_note(keys["b"], "", {"url": urls["b"], "sha256": "ab" * 32, "method": "text layer (opendataloader)",
                                    "fetched_at": "2026-10-01T00:00:00+00:00", "section": "site/hotel"})
    del files["/upload/b.pdf"], files["/upload/c.pdf"]  # (removed from the page, or hidden in a comment: no visitor sees them)
    sites.read_page(Client(), h.row_of(start.url))
    assert frontier.sweep()["documents never read dropped"] == 1
    today = docs_db.execute("SELECT current_date AS today").fetchone()["today"].isoformat()
    assert set(sites.docs()) == {keys["a"], keys["b"]}  # (c never read: nothing to keep)
    assert sites.docs()[keys["b"]]["unlisted"] == today
    page = next(d for d in regulations.compile_all() if d.path == f"regulations/{keys['b']}")
    assert page.meta["stale_after"] == f"{today}T00:00:00+00:00" and f"> Ни одна видимая страница сайта не ссылается на этот документ (с {today})" in page.body  # (the agent: 'may be outdated')
    files["/upload/b.pdf"] = "Положение об оплате проживания"
    sites.read_page(Client(), h.row_of(start.url))
    frontier.sweep()
    assert "unlisted" not in sites.docs()[keys["b"]]  # (linked again: as any other)


class Moving(h.Web):
    """Web, where some addresses send to others ({host: {path: address}}), as httpx's client following them does."""

    def __init__(self, links, moved):
        super().__init__(links)
        self.moved = moved

    def get(self, url):
        target = self.moved.get(httpx.URL(url).host, {}).get(httpx.URL(url).path)
        if target:
            self.asked.append((httpx.URL(url).host, httpx.URL(url).path))
            return httpx.Response(302, headers={"location": target})
        return super().get(url)


class Validated(h.Web):
    """Web that gives every page an ETag and answers 304 to the request that carries it; what was sent, as {path: headers}."""

    def __init__(self, links):
        super().__init__(links)
        self.sent: dict[str, dict | None] = {}

    def get(self, url, headers=None):
        self.sent[httpx.URL(url).path] = headers
        if headers and headers.get("If-None-Match") == '"e1"':
            return httpx.Response(304, headers={"etag": '"e1"'}, request=httpx.Request("GET", url))
        page = super().get(url)
        return httpx.Response(page.status_code, headers={**page.headers, "etag": '"e1"'}, text=page.text, request=page.request)


def test_seed_makes_rows_of_the_start_pages_the_feeds_the_listings_and_the_first_regulations(monkeypatch, docs_db):
    unit = sites.Site("https://unit.example/", "ru", "a unit", r"^nothing$", sitemap=True)  # (no feed: its start page is one)
    club = sites.Site("https://club.example/", "ru", "a club", r"^nothing$", sitemap=False, feeds=("events/",))
    login = sites.Site("https://my.example/", "ru", "behind a login", r"^nothing$", sitemap=False, profile="NO_SUCH_PROFILE")
    monkeypatch.setattr(sites, "SITES", {"unit": unit, "club": club, "my": login})
    frontier.seed()
    frontier.seed()  # (again: the same rows)
    seen = {(r.address, r.kind): (r.site, r.pinned, r.every) for r in h.rows().values() if r.kind != "document"}
    assert seen == {
        ("https://unit.example", "page"): ("unit", True, frontier.FEED_EVERY),
        ("https://unit.example/sitemap.xml", "listing"): ("unit", True, frontier.PAGE_EVERY),
        ("https://club.example", "page"): ("club", True, frontier.FEED_EVERY),
        ("https://club.example/events", "page"): ("club", True, frontier.FEED_EVERY),
        ("https://my.example", "page"): ("my", True, frontier.PAGE_EVERY)}  # (a site behind a login is read as any page: its new pages are not told apart)
    documents = h.rows(kind="document")
    assert len(documents) == len(regulations.DOCS) and all(r.pinned and r.site == "university" and r.every == frontier.DOCUMENT_EVERY for r in documents.values())


def test_a_new_site_is_read_alone_and_says_what_it_could_not_read(monkeypatch, docs_db):
    name = sites.add_site("https://new.example/x")
    assert name == "new-example" and sites.SITES[name].base == "https://new.example/"
    assert sites.SITES[name].about == "new.example, added by a request"
    frontier.seed()
    frontier.request([name])
    web = h.Web({"new.example": {"/": ["/a/", "/gone/", "https://hotel.innopolis.university/rules/"], "/a/": []}})
    while frontier.requested([name]):  # (what the runner does for a request: its rows, nothing of the others)
        h.read(web, frontier.next_due(documents=False))
    assert {host for host, _ in web.asked} == {"new.example"}
    assert h.row_of("https://hotel.innopolis.university/rules/").priority == frontier.NEW  # (hotel's page waits for the crawl)
    found = sites.new_site_report(name)
    assert found.name == "new-example" and found.pages == 2
    assert "404" in found.report() and "0 documents" in found.report()
    assert sites.SITES[name].about == "new.example, added by a request: new.example/"  # (and the title of its start page)
    with pytest.raises(ValueError, match="in the catalog already: new-example"):
        sites.new_site_record("https://new.example/")


def test_a_new_address_follows_only_redirects_within_its_own_provider(monkeypatch, docs_db):
    """DOCS-CRAWLER-EGRESS: no connection to a different configured provider."""
    unit = sites.Site("https://unit.example/", "ru", "a unit", r"^nothing$", sitemap=False)
    media = sites.Site("https://media.example/", "ru", "the news", r"^nothing$", sitemap=False)
    monkeypatch.setattr(sites, "SITES", {"unit": unit, "media": media})
    web = Moving({"unit.example": {"/": ["/news/x/", "/bachelor/"], "/bachelors/": []}, "media.example": {"/news/x/": []}},
                 {"unit.example": {"/news/x/": "https://media.example/news/x/", "/bachelor/": "https://unit.example/bachelors/"}})
    h.put("https://unit.example/", "unit", pinned=True)
    h.crawl(web, ("unit",))
    assert {a: (r.site, r.state, r.why) for a, r in h.rows("unit").items()} == {
        "https://unit.example": ("unit", "ok", None), "https://unit.example/bachelors": ("unit", "ok", None),
        "https://unit.example/news/x": ("unit", "tried", "DestinationDenied: untrusted crawl URL: https://media.example/news/x/"),
        "https://unit.example/bachelor": ("unit", "tried", "sent to https://unit.example/bachelors/")}
    assert not h.rows("media")
    assert ("media.example", "/news/x/") not in web.asked


def test_a_page_answered_304_keeps_its_text_and_its_links_and_only_its_read_time_changes(monkeypatch, docs_db):
    _unit(monkeypatch)
    web = Validated({"unit.example": {"/": ["/a/", "/doc.pdf"], "/a/": []}})
    assert h.crawl(web) == 2  # (the document is no page: the documents' read takes it)
    assert web.sent["/"] is None
    home, a = "https://unit.example/", "https://unit.example/a/"
    before = {url: dataclasses.asdict(h.row_of(url)) for url in (home, a)}
    links = docs_db.execute("SELECT src, dst, anchor FROM crawl_links ORDER BY src, dst").fetchall()
    assert {r["dst"] for r in links} == {"https://unit.example/a", "https://unit.example/doc.pdf"}
    web.sent.clear()
    h.make_due(home, a)
    h.crawl(web)
    assert web.sent["/"] == {"If-None-Match": '"e1"'} and web.sent["/a/"] == {"If-None-Match": '"e1"'}
    for url in (home, a):
        after = dataclasses.asdict(h.row_of(url))
        assert after["read_at"] > before[url]["read_at"] and after["state"] == "ok"
        for column in ("text", "sha256", "title", "slug", "fetched_at", "validators", "why"):
            assert after[column] == before[url][column], column
    assert docs_db.execute("SELECT src, dst, anchor FROM crawl_links ORDER BY src, dst").fetchall() == links  # (not read again: nothing written)
    assert h.row_of("https://unit.example/doc.pdf").kind == "document" and h.row_of(a).unlinked_since is None
    docs_db.execute("UPDATE crawl_urls SET read_at = now() - interval '29 days' WHERE address = %s", (sites.address(a),))  # (REVALIDATE: read whole again)
    h.make_due(home, a)
    web.sent.clear()
    h.crawl(web)
    assert web.sent["/a/"] is None and web.sent["/"] == {"If-None-Match": '"e1"'}


def test_a_document_in_a_table_or_under_a_heading_is_told_by_them_not_by_its_own_words(docs_db):
    text = """## Высшее образование
Образовательная программа высшего образования - программа магистратуры: 38.04.05 Бизнес-информатика
| Год | Учебные планы | Рабочие программы дисциплин (модулей) |
| --- | --- | --- |
| 2025 | [Учебный план](https://innopolis.university/upload/x/УП.pdf) | [1 семестр](https://innopolis.university/upload/x/РПД%201.7z) |
Программа бакалавриата 09.03.01
- [Результаты опросов](https://innopolis.university/upload/c/Результаты.pdf)
[Положение](https://innopolis.university/upload/a/Положение.pdf)
*в процессе лицензирования.
Программа дополнительного профессионального образования [«Инженерия искусственного интеллекта»](https://innopolis.university/upload/d/ОП.pdf)
[Учебный план](https://innopolis.university/upload/d/УП.pdf)
—
[Оценочные материалы](https://innopolis.university/upload/d/ОМ.pdf)"""
    contexts = sites.contexts_of(text)
    further = "Программа дополнительного профессионального образования «Инженерия искусственного интеллекта»"
    assert contexts[canonical("https://innopolis.university/upload/d/ОП.pdf")] == "в процессе лицензирования."  # (its own line names it)
    assert contexts[canonical("https://innopolis.university/upload/d/УП.pdf")] == further
    assert contexts[canonical("https://innopolis.university/upload/d/ОМ.pdf")] == further  # (a dash, an empty cell, is no caption)
    caption = "Образовательная программа высшего образования - программа магистратуры: 38.04.05 Бизнес-информатика"
    assert contexts[canonical("https://innopolis.university/upload/x/УП.pdf")] == f"{caption} — 2025 — Учебные планы"
    assert contexts[canonical("https://innopolis.university/upload/x/РПД 1.7z")] == f"{caption} — 2025 — Рабочие программы дисциплин (модулей)"
    assert contexts[canonical("https://innopolis.university/upload/c/Результаты.pdf")] == "Программа бакалавриата 09.03.01"  # (the header of a panel)
    assert contexts[canonical("https://innopolis.university/upload/a/Положение.pdf")] == "Программа бакалавриата 09.03.01"
    url = canonical("https://innopolis.university/upload/x/УП.pdf")
    h.document(url, "university", "Учебный план (документ подписан ПЭП)", context=contexts[url], linked_by="university")
    (doc,) = sites.docs().values()
    assert doc["title"] == f"{caption} — 2025 — Учебные планы — Учебный план" and doc["context"] == contexts[url]


def test_the_lines_every_page_repeats_are_a_page_of_their_own_which_each_page_names(monkeypatch, docs_db):
    menu = "- [Меню](https://hotel.innopolis.university/menu/)\nТелефон: +7 967 462 82 39"
    pages = {slug: (f"https://hotel.innopolis.university/{slug}/", f"{WORDS} {slug}\n{menu}") for slug in ("a", "b", "c", "d")}
    _site_root(monkeypatch, pages)
    docs = _documents()
    shared = docs["sites/hotel/_shared"]
    assert "Телефон: +7 967 462 82 39" in shared.body and "- [Меню](https://hotel.innopolis.university/menu/)" in shared.body
    page = docs["sites/hotel/a"].body
    assert "Телефон" not in page and "[sites/hotel/_shared](sites/hotel/_shared)" in page
    assert shared.meta["type"] == "page" and shared.meta["source_kind"] == "website"


def test_a_page_of_a_past_year_says_so_and_the_search_gets_its_date_and_its_review_date(monkeypatch, docs_db):
    _site_root(monkeypatch, {"ball2022": ("https://hotel.innopolis.university/ball2022/", WORDS),
                             "now": ("https://hotel.innopolis.university/now/", WORDS + " now")})
    monkeypatch.setitem(sites.SITES, "hotel", dataclasses.replace(sites.SITES["hotel"], dated=True))
    docs = _documents()
    past, current = docs["sites/hotel/ball2022"], docs["sites/hotel/now"]
    assert past.meta["stale_after"] == "2023-01-01T00:00:00+00:00" and past.meta["sources"][0]["last_modified"] == "2022-01-01T00:00:00+00:00"
    assert "> Страница относится к 2022 году" in past.body
    assert "stale_after" not in current.meta and "Страница относится" not in current.body and current.meta["sources"][0]["last_modified"].startswith("2026")


def test_a_site_that_is_an_app_is_read_through_the_browser_and_the_others_through_http(monkeypatch):
    seen = []
    monkeypatch.setattr(sites, "render_page", lambda url, site: (url, seen.append(url) or "<html><title>Clubs</title><h1>Clubs</h1></html>"))

    class Client(h.MockGet):
        def get(self, url):
            raise AssertionError("an app is not asked over http")

    app = sites.SITES["innohassle"]
    resp = sites.get_page(Client(), app, "https://innohassle.ru/clubs")
    assert resp.status_code == 200 and "Clubs" in resp.text and resp.headers["content-type"].startswith("text/html") and seen == ["https://innohassle.ru/clubs"]
    monkeypatch.setattr(sites, "render_page", lambda url, site: (url, ""))
    assert sites.get_page(Client(), app, "https://innohassle.ru/nothing").status_code == 404  # (the browser gave nothing: a page that is not there)
    assert not sites._taken(app, "https://innohassle.ru/admin/users") and sites._taken(app, "https://innohassle.ru/clubs/league")


def test_a_file_a_page_links_is_not_read_as_a_page_and_one_kept_as_a_page_leaves(monkeypatch, docs_db):
    """lyceuminnopolis.ru (render: true) links its sitemap.xml and a video: the browser showed them as pages, and the addresses
    of the sitemap reached the wiki as a page. A file is not asked for, an address the browser finds a file at is not kept, and
    a file kept as a page before leaves as a page that is not taken."""
    site = _unit(monkeypatch, render=True)
    links, asked = {"/": ["/a/", "/sitemap.xml", "/media/Promo.MP4", "/feed"], "/a/": []}, []

    def render(url, site):
        path = httpx.URL(url).path
        asked.append(path)
        if path == "/feed":
            raise sites.NotAPage(url, "application/rss+xml")  # (no extension says so: the answer does)
        menu = " ".join(f"<a href='{link}'>{link}</a>" for link in links[path])
        return url, f"<html><head><title>{path}</title></head><body><div>{menu}</div><h1>Страница {path}</h1><p>{WORDS}</p></body></html>"

    class Client(h.MockGet):
        def get(self, url):
            raise AssertionError("an app is not asked over http")

    monkeypatch.setattr(sites, "render_page", render)
    assert not sites._taken(site, "https://unit.example/sitemap.xml") and not sites._taken(site, "https://unit.example/media/Promo.MP4")
    assert sites._taken(site, "https://unit.example/a/") and sites._taken(site, "https://unit.example/page12.html")
    assert sites.get_page(Client(), site, "https://unit.example/feed").headers["content-type"] == "application/rss+xml"
    asked.clear()
    old = h.page("https://unit.example/sitemap.xml", "unit", "sitemap-xml", f"{WORDS} the sitemap")  # (kept as a page before)
    h.crawl(Client())
    assert asked == ["/", "/a/", "/feed"] and set(h.by_slug("unit")) == {"home", "a", "sitemap-xml"}
    feed = h.row_of("https://unit.example/feed")
    assert (feed.state, feed.why) == ("tried", "not a page (application/rss+xml)")
    h.make_due(old.url)
    assert sites.read_page(Client(), h.row_of(old.url)) is True  # (it leaves: the documents of the site may change)
    assert (h.row_of(old.url).state, h.row_of(old.url).why) == ("gone", "not taken") and asked == ["/", "/a/", "/feed"]


ASKS_FOR_SCRIPTS = (f"<html><head><title>Физмат</title></head><body><noscript>You need to enable JavaScript to run this app.</noscript>"
                    f"<div id='root'><p>{WORDS}</p></div></body></html>")


def _answers(html: str):
    class Client(h.MockGet):
        def get(self, url):
            return httpx.Response(200, text=html, headers={"content-type": "text/html; charset=utf-8", "last-modified": "Mon, 02 Nov 2026 10:00:00 GMT"},
                                  request=httpx.Request("GET", url))
    return Client()


def test_a_page_that_asks_for_javascript_or_has_no_words_is_read_in_the_browser_on_any_site(monkeypatch):
    shown = f"<html><head><title>Физмат прорыв</title></head><body><h1>Физмат прорыв</h1><p>{WORDS}</p></body></html>"
    seen = []
    monkeypatch.setattr(sites, "render_page", lambda url, site: (url, seen.append(url) or shown))
    hotel, url = sites.SITES["hotel"], "https://hotel.innopolis.university/app/"
    assert not hotel.render
    for html in (ASKS_FOR_SCRIPTS, "<html><body><div id='app'></div><script src='/app.js'></script></body></html>"):  # (its <noscript> says so; an empty shell)
        resp = sites.get_page(_answers(html), hotel, url)
        assert resp.text == shown and resp.status_code == 200 and resp.headers["last-modified"] == "Mon, 02 Nov 2026 10:00:00 GMT"
        assert sites.read(resp.text, str(resp.url))[0] == "Физмат прорыв" and "You need to enable" not in sites.read(html, url)[1]
    assert seen == [url, url]
    page = f"<html><body><noscript><img src='https://mc.yandex.ru/watch/1'></noscript><p>{WORDS}</p></body></html>"  # (a counter's <noscript>: no word of scripts)
    assert sites.get_page(_answers(page), hotel, url).text == page and len(seen) == 2
    wall = "<html><head><title>Вы не робот?</title></head><body><noscript>У вас отключено исполнение JavaScript</noscript>smart-captcha</body></html>"
    monkeypatch.setattr(sites, "BOT_TRIES", 1)
    assert sites.get_page(_answers(wall), hotel, url).text == wall and len(seen) == 2  # (the browser does not pass a bot check either)


JS = ("x={url:`https://moodle.innopolis.university/my/`,resource:`Moodle`,resourceRu:`Moodle`,title:null,titleRu:null,description:`Access official course "
      "materials and tests.`,descriptionRu:`Материалы курсов.`,icon:`icon-[a]`,category:`Academic`,frequency:9},"
      "{url:`https://telegram.me/hoteluni`,resource:`Dormitory`,resourceRu:`Общежитие`,title:`Administration`,titleRu:`Администрация`,"
      "description:`Contact the hotel administration.`,descriptionRu:`Связь с администрацией.`,category:`Housing`,frequency:2}")  # (no icon in the second)


def test_the_whole_catalog_of_services_is_taken_from_the_script_of_the_dashboard():
    services = sites.service_catalog(JS)
    assert [s["name"] for s in services] == ["Moodle", "Dormitory"]
    text = sites.catalog_markdown(services)
    assert "### Academic" in text and "- [Moodle](https://moodle.innopolis.university/my/): Access official course materials and tests. / Материалы курсов." in text
    assert "- [Dormitory: Administration](https://telegram.me/hoteluni) (Общежитие: Администрация): Contact the hotel administration. / Связь с администрацией." in text

    class Client(h.MockGet):
        def get(self, url):
            assert url == "https://innohassle.ru/assets/app.js"
            return httpx.Response(200, text=JS)

    page = '<script type="module" crossorigin src="/assets/app.js"></script>'
    out = sites.dashboard_with_catalog(Client(), page, "https://innohassle.ru/dashboard", "## Dashboard\n\n## All University Services\n\nAll\n\n## Filter\n\n[Sport](u)\n")
    assert out.startswith("## Dashboard") and "### Housing" in out and "[Sport](u)" not in out  # (the six cards the page shows give way to the catalog)


def test_a_page_under_two_addresses_is_kept_once(monkeypatch, docs_db):
    monkeypatch.setitem(sites.SITES, "courses", sites.Site("https://courses.example/", "ru", "courses", "^nothing$", sitemap=False, max_pages=10))
    h.put("https://courses.example/", "courses", pinned=True)
    home = '<html><title>Курсы</title><p>Курсы для взрослых и детей.</p><a href="/vue">Vue</a> <a href="/Vue">Vue</a></html>'
    vue = "<html><title>Vue</title><p>Курс по фреймворку Vue для тех, кто пишет интерфейсы.</p></html>"

    class Client(h.MockGet):
        def get(self, url):
            html = home if url.rstrip("/").endswith("example") else vue
            return httpx.Response(200, headers={"content-type": "text/html"}, text=html, request=httpx.Request("GET", url))

    assert h.crawl(Client()) == 3
    assert sorted(h.by_slug("courses")) == ["home", "vue"]  # (Tilda answers '/Vue' with '/vue')
    other = h.row_of("https://courses.example/Vue")
    assert (other.state, other.slug) == ("tried", None) and other.why == "the words of https://courses.example/vue"


def test_the_pages_of_a_list_lead_to_its_news_and_a_link_without_a_language_is_in_the_page_s_one(monkeypatch, docs_db):
    site = sites.Site("https://city.example/ru/", "ru", "the city", r"^(?!(ru|en)(/|$))", sitemap=False, max_pages=20, bare=True, listing="page")
    monkeypatch.setitem(sites.SITES, "city", site)
    pages = {"/ru/": '<p>Город.</p><a href="/ru/news">Новости</a>',
             "/ru/news": '<p>Новости города.</p><a href="/news/a">Первая</a> <a href="/ru/news?page=2&per-page=10">2</a>',
             "/ru/news?page=2": '<p>Новости города.</p><a href="/news/b">Вторая</a> <a href="/ru/news?page=1&per-page=10">1</a>',
             "/ru/news/a": '<p>Первая новость.</p><a href="/services">Услуги</a>', "/ru/news/b": "<p>Вторая новость.</p>",
             "/ru/services": "<p>Услуги города.</p>"}
    asked = []

    class Client(h.MockGet):
        def get(self, url):
            parts = httpx.URL(url)
            asked.append(path := parts.raw_path.decode())
            found = path in pages
            return httpx.Response(200 if found else 500, headers={"content-type": "text/html"}, text=f"<html>{pages.get(path, '')}</html>", request=httpx.Request("GET", url))

    h.put("https://city.example/ru/", "city", pinned=True)
    h.crawl(Client())
    assert sorted(h.by_slug("city")) == ["ru", "ru-news", "ru-news-a", "ru-news-b", "ru-services"]  # (the second page of the list is not a page)
    assert asked.count("/ru/news") == 1 and "/services" not in asked  # (its first page is the list itself)
    assert "[Услуги](https://city.example/ru/services)" in h.by_slug("city")["ru-news-a"].text
    second = h.row_of("https://city.example/ru/news?page=2")
    assert (second.state, second.text, second.slug) == ("ok", None, None)  # (read for its links, not kept)


def test_a_site_behind_a_login_shows_nothing_of_the_person_and_stops_when_the_session_ends(tmp_path, monkeypatch):
    my = sites.SITES["my"]
    shown = "RU\n### Иван Иванов\nivan@innopolis.university\n## Меню\n[Магазин](https://my.innopolis.university/store)\n## Магазин\n## Носки\n200\nБаланс:\n15\n## Привет, Иван Иванов!\n## Уведомления\nУ вас 2 новых\nсообщения\n"
    kept = re.sub(my.private, "", shown, flags=re.M)
    assert "Иван" not in kept and "ivan@" not in kept and "Баланс" not in kept and "сообщения" not in kept
    assert "## Носки\n200" in kept and "## Меню" in kept
    taken = lambda path: sites._taken(my, f"https://my.innopolis.university/{path}")  # noqa: E731
    assert taken("store") and taken("event/details/abc") and not taken("store/purchases") and not taken("event/my") and not taken("event/history") and not taken("personal")
    monkeypatch.setenv(my.profile, str(tmp_path))
    browser = object.__new__(sites.LiveBrowser)
    browser.profile, browser.site = str(tmp_path), my
    monkeypatch.setattr(browser, "_load", lambda url: (url, '<h1 class="x"><span>Авторизация</span></h1>'))
    monkeypatch.setattr(sites, "LIVE", {str(tmp_path): (my, browser)})
    with pytest.raises(RuntimeError, match="session"):
        sites.get_page(None, my, "https://my.innopolis.university/store")


def test_authenticated_page_does_not_retain_text_or_links_from_a_denied_final_url(monkeypatch, docs_db, tmp_path):
    """DOCS-LIVE-PATH-POLICY: an allowed requested URL is not the final URL."""
    my = sites.SITES["my"]
    monkeypatch.setenv(my.profile, str(tmp_path))
    url, denied = my.base + "store", my.base + "event/my"
    cached = h.page(url, "my", "store", f"{WORDS} prior text", validators={"live_path_verified": True})
    frontier.set_links(cached.address, [frontier.Link(my.base + "event/old")])
    body = f'<html><title>Private</title><p>{WORDS}</p><a href="{my.base}event/new">new</a></html>'
    monkeypatch.setattr(sites, "render_live", lambda url, profile, site: (denied, body))
    assert sites.read_page(None, cached)
    assert cached.text is None and not sites.compile_site("my")
    assert not docs_db.execute("SELECT dst FROM crawl_links WHERE src = %s", (cached.address,)).fetchall()


def test_a_page_that_does_not_exist_is_a_404_even_when_the_site_answers_200(tmp_path, monkeypatch):
    help_ = sites.SITES["help"]
    monkeypatch.setenv(help_.profile, str(tmp_path))
    monkeypatch.setattr(sites, "render_live", lambda url, profile, site: (url, "<h1>Не найдено</h1><p>Эта страница не существует.</p>"))
    assert sites.get_page(None, help_, "https://help.university.innopolis.ru/ru/VPN/x").status_code == 404
    monkeypatch.setattr(sites, "render_live", lambda url, profile, site: (url, "<h1>VPN</h1>"))
    assert sites.get_page(None, help_, "https://help.university.innopolis.ru/ru/VPN").status_code == 200


def test_catalog_reloads_after_another_process_changes_the_catalog():
    sites.save_catalog({"sites": {}, "blocked": []})
    assert crawl.provider("https://lab.example/") is None
    sites.save_catalog({"sites": {"lab": {"base": "https://lab.example/", "language": "en", "about": "Lab", "skip": ""}}})
    assert crawl.provider("https://lab.example/") == "lab"
    sites.save_catalog({"sites": {}, "blocked": ["lab.example"]})
    assert crawl.provider("https://lab.example/") is None
    assert "lab" not in sites.SITES


def test_a_site_added_while_another_thread_walks_the_catalog_does_not_break_its_loop():
    walking = iter(sites.SITES.items())
    next(walking)
    sites.save_catalog({"sites": {**sites.load_config()["sites"], "lab": {"base": "https://lab.example/", "language": "en", "about": "Lab", "skip": ""}}})
    sites.reload_catalog()
    assert "lab" in sites.SITES
    assert list(walking)  # (the walk goes on over the catalog it started in: no "dictionary changed size during iteration")


def test_a_site_is_added_and_removed_from_the_command_line():
    from argparse import Namespace

    add = Namespace(catalog_action="add", name="lab", fields=["base=https://lab.example/", "language=en", "about=Lab", "aliases=[old.lab.example]"])
    sites.catalog_main(add)
    sites.reload_catalog()
    assert sites.SITES["lab"].aliases == ("old.lab.example",)
    sites.catalog_main(Namespace(catalog_action="remove", name="lab"))
    sites.reload_catalog()
    assert "lab" not in sites.SITES
