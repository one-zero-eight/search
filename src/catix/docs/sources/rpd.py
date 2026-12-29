"""Course programmes (РПД, рабочие программы дисциплин) from the archives of innopolis.university/sveden/education.

    catix-docs rpd fetch [--all-years] [--limit N]   # the archives of every cohort (or the latest, see below) (the text and the note of every PDF go to the table course_programmes)
    catix-docs rpd refresh               # ask the site (HEAD) whether an archive read before changed; fetch reads a changed one again
    catix-docs rpd status                # archives found and taken, programmes read

The site keeps one 7z archive per programme, cohort and semester in the table of sveden/education, a page of the university's
site as any other (sites.py reads it; the cell of the table says which: sites.contexts_of).
Every PDF inside is one course: its text is kept as it is (as for the regulations, the program only turns the layout into
markdown), no model is asked, the title and the description are made by code from the header of the programme and the
place of the archive. Section 6 (the classrooms and equipment of the university) is the same in every programme and is left out.
Every cohort is taken (DOCS_RPD_ALL_YEARS, on by default): a student studies by the programme of their own cohort. With it off
only the latest cohort of a programme is taken (the applicants ask about it), and --all-years takes every one for one run.
"""

import hashlib
import re
import subprocess
import tempfile
import time
from argparse import Namespace
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import httpx

from psycopg.types.json import Jsonb

from catix.db import pg
from catix.settings import settings
from catix.docs.sources import network, regulations
from catix.docs.store import PRODUCER, Document

FOLDER = "course-programmes"
DISCLOSURE = "https://innopolis.university/sveden/education"
CELL = re.compile(r"(?P<programme>.*?) — (?P<year>\d{4}) — (?P<kind>Рабочие программы дисциплин.*)$")
HEADING = re.compile(r"^(?:(?:РАБОЧАЯ\s+)?ПРОГРАММА|ФОНД ОЦЕНОЧНЫХ СРЕДСТВ)\b.*$", re.M)
CODE = re.compile(r"^([А-ЯA-Z]{1,4}\d?(?:\.[А-ЯA-Zа-я\d]+)+)[\s_]+(.*)$")
KINDS = {"ФОНД": "Фонд оценочных средств", "ФОС": "Фонд оценочных средств"}  # what else than a programme an archive of the column holds
SECTION = re.compile(r"^\s*(\d{1,2})\.\s*([А-ЯЁ][А-ЯЁ ,()«»-]{7,})\s*$", re.M)  # '2. ПЕРЕЧЕНЬ ПЛАНИРУЕМЫХ РЕЗУЛЬТАТОВ ОБУЧЕНИЯ'
FACILITIES = re.compile(r"^\s*6\.\s*МАТЕРИАЛЬНО-ТЕХНИЧЕСКОЕ ОБЕСПЕЧЕНИЕ.*?(?=^\s*7\.\s*[А-ЯЁ]{4})", re.M | re.S)
LEVELS = {"бакалавриата": "бакалавриат", "магистратуры": "магистратура", "подготовки кадров высшей квалификации": "аспирантура",
          "подготовки специалистов среднего звена": "СПО"}
AUDIENCE = {"аспирантура": ["postgraduate", "teacher"], "СПО": ["student", "teacher", "applicant"]}
TRANSLIT = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя", "a b v g d e e zh z i y k l m n o p r s t u f kh ts ch sh shch - y - e yu ya".split()))


def latin(text: str) -> str:
    out = "".join(TRANSLIT.get(c, c) for c in text.lower()).replace("-", "")
    return re.sub(r"[^a-z0-9]+", "-", out).strip("-")


def disclosure_page(url: str) -> bool:
    return url in (DISCLOSURE, DISCLOSURE + "/")


def programme_origin(url: str) -> bool:
    return network.authority(url) == ("https", "innopolis.university")


def archives(all_years: bool | None = None, dead: set[str] = frozenset()) -> list[dict]:
    """The РПД archives the sites link, with the programme and the cohort of their cell in the table of sveden/education
    (sites.contexts_of: '<programme> — <cohort> — Рабочие программы дисциплин'); only the latest cohort of each programme
    unless `all_years` (default: DOCS_RPD_ALL_YEARS). A cohort most of whose links are `dead` (404 on the site: every
    master's programme of 2026 once) does not count: the one before it is taken. An archive keeps the address it was read
    under (the keys of its programmes are made of it): the disclosure section's old listing wrote its spaces, the sites
    write them as %20."""
    from catix.docs import frontier
    from catix.docs.sources import crawl, sites

    if crawl.provider(DISCLOSURE, page=True) != "university":
        return []
    known = {sites.canonical(url): url for url in [*remote(), *(c["archive"] for c in load().values())] if programme_origin(url)}
    found = []
    for row in frontier.disclosed_archives(DISCLOSURE):
        url = row["url"]
        if programme_origin(url) and crawl.provider(url) == "university" and (m := CELL.match(row["context"])):
            found.append({"url": known.get(url, url), "title": re.sub(r"\s+", " ", row["anchor"]).strip(), "programme": m["programme"],
                          "year": int(m["year"]), "ext": row["ext"]})
    if settings.docs_rpd_all_years if all_years is None else all_years:
        return found
    alive, total, latest = Counter(), Counter(), Counter()
    for a in found:
        total[a["programme"], a["year"]] += 1
        alive[a["programme"], a["year"]] += a["url"] not in dead
    for (programme, year), n in total.items():
        if 2 * alive[programme, year] >= n:
            latest[programme] = max(latest[programme], year)
    return [a for a in found if a["year"] == latest[a["programme"]]]


def programme_label(cell: str) -> tuple[str, str]:
    """(level, a short label of the programme) from the cell's caption: 'бакалавриата: 09.03.01 Информатика...; Направленность
    программы (профиль) – Анализ данных*' -> ('бакалавриат', '09.03.01 Информатика..., профиль «Анализ данных»')."""
    school = "ПИШ, " if cell.startswith("Передовая инженерная школа") else ""
    cell = re.sub(r"^Передовая инженерная школа:\s*", "", cell)
    cell = re.sub(r"^Образовательная программа (?:среднего профессионального|высшего) образования\s*[-–]\s*(?:программа\s*)?", "", cell)  # ('- бакалавриата: …')
    level = next((v for k, v in LEVELS.items() if cell.startswith(k)), "")
    rest = cell.split(":", 1)[1].strip() if ":" in cell else cell
    rest = re.sub(r";\s*\S{1,3}$", "", rest)  # the caption is cut at 170 characters: '…; К' was 'Квалификация'
    rest = re.sub(r";?\s*Направленность программы \(профиль\)\s*[-–]\s*(.+?)\*?$", r", профиль «\1»", rest).replace("*", "")
    rest = re.sub(r";\s*Квалификация\s*[-–]\s*([^;]+?)\s*(?=;|$)", r", квалификация «\1»", rest)  # (СПО: the same code after 9
    rest = re.sub(r";\s*Направленность\s*[-–]\s*([^;]+?)\s*(?=;|$)", r", направленность «\1»", rest)
    rest = re.sub(r";\s*База обучения\s*[-–]\s*(\d+) класс\w*", r", после \1 классов", rest)  # classes and after 11 is two programmes)
    return level, f"{school}{level} {rest}".strip()


def semester_of(archive_title: str, file_name: str) -> int | None:
    m = re.search(r"(\d{1,2})\s*семестр", archive_title) or re.search(r"\((\d{1,2})\s*с\.?\)", file_name)
    return int(m.group(1)) if m else None


def name_of(text: str, file_name: str) -> tuple[str, str, str]:
    """(kind, code, name) of the course from the header of its programme: 'Б1.О.15 Вычислительная математика' after 'РАБОЧАЯ
    ПРОГРАММА ДИСЦИПЛИНЫ (МОДУЛЯ)' or 'ФОНД ОЦЕНОЧНЫХ СРЕДСТВ ПО ДИСЦИПЛИНЕ' (the assessment materials, which some programmes
    publish in the same column), up to the line of the field of study or the first section. The file name cuts long names
    and joins words with '_', so it is the fallback."""
    stem = re.sub(r"^Визуализация_", "", Path(file_name).stem)
    kind = next((v for k, v in KINDS.items() if stem.upper().startswith(k + "_")), "Рабочая программа")
    if heading := HEADING.search(text[:6000]):
        kind = KINDS.get(heading.group(0).split()[0], "Рабочая программа")
        lines = []
        for line in text[heading.end():heading.end() + 600].strip().splitlines():
            # (the cycle of a СПО course and its programme follow the name: 'социально-гуманитарного цикла', 'Программа подготовки…')
            if re.match(r"\s*(\d\d\.\d\d\.\d\d|\d\.\d\.\d|\d\.\s|Направление|Специальность|Научная|Квалификация|Программа подготовки|Подготовка специалистов|Среднее общее)", line) \
                    or re.search(r"\bцикла\b", line) or not line.strip():
                break
            lines.append(line.strip())
        if (m := CODE.match(" ".join(lines))) and m.group(2):
            return kind, m.group(1), m.group(2)[:200]
    stem = re.sub(r"^ФОС_", "", stem)
    code, rest = (m.group(1), m.group(2)) if (m := CODE.match(stem)) else ("", stem)
    # The short name of the programme, the cohort and the date between the parts ('МОИИ_2025_…_25.12.2025') are not the name.
    words = [w for w in rest.split("_") if w and not re.fullmatch(r"[\d.]+|[А-ЯA-Z]{2,6}", w)]
    name = re.sub(r"\s*\(\d+\s*с\.?\)\s*$|\b\d\d\.\d\d\.\d{4}\b|^\d\d\s+|\s+Программист$", "", " ".join(words))
    name = re.sub(r"\s+", " ", name).strip()
    return kind, code, name or stem


def to_markdown(text: str) -> str:
    """The text as markdown, every section of the programme a heading. A programme numbers its sections 1-8 and has no
    clauses '2.1', so regulations.to_markdown would read the sections as clauses of a flat list."""
    text = text.replace("\f", "\n")  # a new page often starts with a heading: 'д.ф.-м.н.\f1. КРАТКАЯ ХАРАКТЕРИСТИКА…'
    parts = SECTION.split(text)
    out = [regulations.to_markdown(parts[0])]
    for number, heading, body in zip(parts[1::3], parts[2::3], parts[3::3]):
        out.append(f"## {number}. {heading.strip().capitalize()}\n\n{regulations.to_markdown(body)}")
    return "\n\n".join(p for p in out if p.strip())


def key_of(archive_url: str, member: str, code: str, name: str) -> str:
    return "rpd-" + hashlib.sha1(f"{archive_url}/{member}".encode()).hexdigest()[:8] + "-" + (latin(f"{code} {name}")[:40].strip("-") or "course")


def dead_links(index: dict) -> set[str]:
    return {c["archive"] for c in index.values() if c.get("skipped") == "404 on the site"}


ENTRY = ("archive", "archive_title", "member", "programme", "level", "year", "semester", "kind", "code", "name", "fetched_at", "sha256", "method", "chars", "skipped")


def _entry(row: dict) -> dict:
    """An entry of the index from a row: the columns that are set (the time as an ISO string)."""
    return {c: (row[c].astimezone(timezone.utc).isoformat(timespec="seconds") if c == "fetched_at" else row[c]) for c in ENTRY if row[c] is not None}


def load() -> dict:
    """course key -> where it comes from and how it was read (without the text)."""
    with pg.connection() as conn:
        rows = conn.execute(f"SELECT key, {', '.join(ENTRY)} FROM course_programmes").fetchall()
    return {r["key"]: _entry(r) for r in rows}


def _put(conn, key: str, entry: dict, text: str | None) -> None:
    values = [datetime.fromisoformat(entry[c]) if c == "fetched_at" and c in entry else entry.get(c) for c in ENTRY]
    marks = ", ".join(["%s"] * (len(ENTRY) + 2))
    sets = ", ".join(f"{c} = excluded.{c}" for c in ENTRY)
    conn.execute(f"INSERT INTO course_programmes (key, {', '.join(ENTRY)}, text) VALUES ({marks}) ON CONFLICT (key) DO UPDATE SET {sets}, "
                 "text = coalesce(excluded.text, course_programmes.text)", (key, *values, text))


def put(key: str, entry: dict, text: str | None = None) -> None:
    """One course: its entry, and its text when it is given (else the text stays)."""
    with pg.connection() as conn:
        _put(conn, key, entry, text)


def text_of(key: str) -> str | None:
    with pg.connection() as conn:
        row = conn.execute("SELECT text FROM course_programmes WHERE key = %s", (key,)).fetchone()
    return row["text"] if row else None


def remote() -> dict[str, dict]:
    """archive URL -> what the site said about the file when it was read (regulations.signature), or why it could not be read
    (`failed`, `tried_at`)."""
    with pg.connection() as conn:
        rows = conn.execute("SELECT url, remote, failed, tried_at FROM rpd_archives").fetchall()
    return {r["url"]: {"failed": r["failed"], "tried_at": r["tried_at"].astimezone(timezone.utc).isoformat(timespec="seconds")} if r["failed"] else r["remote"] for r in rows}


def put_remote(url: str, value: dict) -> None:
    failed = value.get("failed")
    with pg.connection() as conn:
        conn.execute("INSERT INTO rpd_archives (url, remote, failed, tried_at) VALUES (%s, %s, %s, %s) ON CONFLICT (url) DO UPDATE SET "
                     "remote = excluded.remote, failed = excluded.failed, tried_at = excluded.tried_at",
                     (url, Jsonb({} if failed else value), failed, datetime.fromisoformat(value["tried_at"]) if failed else None))


def drop_remote(url: str) -> None:
    with pg.connection() as conn:
        conn.execute("DELETE FROM rpd_archives WHERE url = %s", (url,))


def pending(all_years: bool | None = None) -> list[dict]:
    """The archives of archives() that fetch reads now: none of their programmes, skips or 404 is noted (load()), and they
    did not fail to unpack lately (rpd_archives `failed`, sites.RETRY)."""
    from catix.docs.sources import sites

    index = load()
    tried = remote()
    read = {c["archive"] for c in index.values() if tried.get(c["archive"], {}).get("origin_verified")}
    return [a for a in archives(all_years, dead_links(index) & read) if a["url"] not in read
            and not ((old := tried.get(a["url"], {})).get("failed") and sites.recent(old.get("tried_at")))]


def fetch(all_years: bool | None = None, limit: int | None = None) -> int:
    """Download the archives not read yet, unpack them and keep the text of every programme inside (the archives themselves
    live only in a temporary folder). Polite: one archive every `regulations.PAUSE` seconds, stop after
    `regulations.MAX_FAILURES` network errors in a row. An archive that cannot be unpacked is asked again after sites.RETRY."""
    from catix.docs.sources import archives as containers
    from catix.docs.sources import archive_documents

    todo = pending(all_years)[:limit]
    print(f"{len(todo)} archives to read")
    failures, total = 0, 0
    for n, a in enumerate(todo, 1):
        akey = hashlib.sha1(a["url"].encode()).hexdigest()[:10]
        with tempfile.TemporaryDirectory(prefix="catix-docs-") as tmp:
            path = Path(tmp) / f"{akey}.{a['ext']}"
            try:
                signature = archive_documents.download(a["url"], path, allowed=programme_origin)
            except (httpx.HTTPError, containers.ArchiveError) as e:
                print(f"  FAILED {a['url']}: {e}")
                if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 404:  # a dead link on the site itself: not asked again
                    with pg.connection() as conn, conn.transaction():
                        conn.execute("DELETE FROM course_programmes WHERE archive = %s", (a["url"],))
                        _put(conn, f"archive-{akey}", {"archive": a["url"], "archive_title": a["title"], "skipped": "404 on the site"}, None)
                    put_remote(a["url"], {"origin_verified": True})
                    time.sleep(regulations.PAUSE)
                    continue
                failures += 1
                if failures >= regulations.MAX_FAILURES:
                    print(f"{failures} failures in a row: the site is not answering, stopped (the rest is read by the next run)")
                    break
                time.sleep(regulations.PAUSE + 5 * failures)
                continue
            failures = 0
            time.sleep(regulations.PAUSE)
            unpacked = Path(tmp) / akey
            try:
                members = containers.unpack(path, unpacked)
            except containers.ArchiveError as e:
                print(f"  cannot unpack {a['url']}: {e.status}")
                put_remote(a["url"], {"failed": str(e), "tried_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
                continue
            # Legacy rows may have been collected through an unconstrained redirect.
            # Remove them (including obsolete members) before recording the new fetch.
            with pg.connection() as conn:
                conn.execute("DELETE FROM course_programmes WHERE archive = %s", (a["url"],))
            level, label = programme_label(a["programme"])
            found = 0
            for item in members:
                if item["status"] != "ready":
                    continue
                member, rel = unpacked / item["file"], item["member"]
                try:
                    text, method, _ = regulations.extract(regulations.to_pdf(member), 0)  # no OCR: the programmes have a text layer
                except (ValueError, subprocess.SubprocessError, AttributeError) as e:
                    text, method = None, f"cannot read: {e}"
                kind, code, name = name_of(text or "", Path(rel).name)
                key = key_of(a["url"], rel, code, name)
                entry = {"archive": a["url"], "archive_title": a["title"], "member": rel, "programme": label, "level": level, "year": a["year"],
                         "semester": semester_of(a["title"], Path(rel).name), "kind": kind, "code": code, "name": name,
                         "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
                if text is None or not regulations.readable(text):
                    put(key, {**entry, "skipped": method if text is None else "no readable text"})
                    continue
                put(key, {**entry, "sha256": hashlib.sha256(member.read_bytes()).hexdigest(), "method": method, "chars": len(text)}, text)
                found += 1
        total += found
        put_remote(a["url"], {**signature, "origin_verified": True})
        print(f"{n}/{len(todo)} {label[:70]}, {a['year']}, {a['title'][:30]}: {found} programmes", flush=True)
    return total


def refresh() -> int:
    """HEAD every archive read before (one request every PAUSE seconds); a changed one loses its programmes from the index, so that
    the next `fetch` reads it again (their documents stay until then); an archive that could not be unpacked counts as changed
    and is asked again. The number of changed archives."""
    from catix.docs.sources import crawl

    index, tried = load(), remote()
    failed = [url for url, r in tried.items() if r.get("failed")]
    for url in failed:
        drop_remote(url)
        del tried[url]
        print(f"could not be read, asked again: {url}")
    taken = {a["url"] for a in archives(all_years=True)}
    urls = sorted({c["archive"] for c in index.values() if "sha256" in c
                   and c["archive"] in taken and tried.get(c["archive"], {}).get("origin_verified")})
    found, failures = len(failed), 0
    with network.client(headers=regulations.HEADERS, timeout=60) as client:
        for url in urls:
            try:
                resp = network.read(client, "HEAD", url, lambda u: programme_origin(u) and crawl.provider(u) == "university")
            except httpx.HTTPError as e:
                failures += 1
                print(f"{url}: {e}")
                if failures >= regulations.MAX_FAILURES:
                    print(f"{failures} failures in a row: the site is not answering, stopped")
                    break
                time.sleep(regulations.PAUSE + 5 * failures)
                continue
            failures = 0
            time.sleep(regulations.PAUSE)
            if resp.status_code != 200:
                continue
            now = regulations.signature(resp.headers)
            previous = {k: v for k, v in tried[url].items() if k != "origin_verified"}
            if regulations.changed(previous, now):
                with pg.connection() as conn:
                    conn.execute("DELETE FROM course_programmes WHERE archive = %s", (url,))
                found += 1
                print(f"changed on the site: {url}")
            if not previous:
                put_remote(url, {**now, "origin_verified": True})
    print(f"{found} archives changed on the site")
    return found


def compile_all(all_years: bool | None = None) -> list[Document]:
    """Every read programme of the archives taken now -> a Document 'course-programmes/<key>', by code only (no model). A cohort
    that is no longer taken (a newer one came, or the one before replaced dead links) has no documents."""
    index, out = load(), []
    verified = {url for url, note in remote().items() if note.get("origin_verified")}
    taken = {a["url"] for a in archives(all_years, dead_links(index) & verified)} & verified
    for key, c in sorted(index.items()):
        if "sha256" not in c or c["archive"] not in taken:
            continue
        text = text_of(key)
        if text is None:
            continue
        text = text.replace("\f", "\n")  # (a section often opens a page)
        kind, code, name = name_of(text, Path(c["member"]).name)  # by code on every run: a better reading reaches the pages
        c = {**c, "kind": kind, "code": code, "name": name}
        body = to_markdown(FACILITIES.sub("6. МАТЕРИАЛЬНО-ТЕХНИЧЕСКОЕ ОБЕСПЕЧЕНИЕ\n\nТиповой раздел (аудитории, оборудование, программное обеспечение университета), одинаковый во всех рабочих программах: см. PDF.\n\n", text, count=1))
        semester = f", {c['semester']} семестр" if c.get("semester") else ""
        title = f"{c.get('kind', 'Рабочая программа')} «{c['name']}»" + (f" ({c['code']})" if c["code"] else "") + f" — {c['programme']}, набор {c['year']}{semester}"
        what = "Assessment materials (ФОС)" if c.get("kind", "").startswith("Фонд") else "Course programme (РПД)"
        desc = (f"{what} of «{c['name']}», {c['level'] or 'programme'} cohort {c['year']}{', semester ' + str(c['semester']) if c.get('semester') else ''}: "
                "learning outcomes, hours and topics, reading list, assessment and grading.")
        issued = regulations.issued_of(text, c["fetched_at"])
        resource = c["archive"]
        meta = {"type": "course-programme", "title": title[:300], "description": desc[:300], "resource": resource,
                "archive_member": c["member"], "archive_sha256": c["sha256"],
                "tags": ["course-programme", "rpd", *([latin(c["level"])] if c["level"] else [])],
                "audience": AUDIENCE.get(c["level"], ["student", "teacher", "applicant"]),
                "source_kind": "official-document", "language": "ru", "section": "sveden/education",
                "course_code": c["code"], "programme": c["programme"], "cohort": c["year"],
                **({"semester": c["semester"]} if c.get("semester") else {}),
                "sources": [{"resource": resource, "id": c["sha256"][:12], "title": title[:300], "last_modified": issued}],
                "generated": {"by": f"{PRODUCER} rpd (code only, no model)", "at": c["fetched_at"]},
                "extraction": c["method"], "status": "draft"}
        out.append(Document(f"{FOLDER}/{key}", meta, f"# {title}\n\n{body}\n\n# Citations\n\n1. [{title}]({resource}), file «{c['member']}» in the archive, {c['sha256'][:12]}\n"))
    return out


def status() -> None:
    index = load()
    taken = archives(dead=dead_links(index))
    print(f"{len(archives(all_years=True))} archives of course programmes on the site, {len(taken)} taken "
          f"({'every cohort' if settings.docs_rpd_all_years else 'the latest cohorts'})")
    print(f"{len({c['archive'] for c in index.values()})} archives read: {sum('sha256' in c for c in index.values())} programmes, "
          f"{sum('skipped' in c for c in index.values())} files skipped")
    for programme, n in Counter(c["programme"] for c in index.values() if "sha256" in c).most_common():
        print(f"  {n:>4}  {programme[:110]}")


def main(args: Namespace) -> None:
    cmd = args.action
    if cmd == "fetch":
        fetch(all_years=args.all_years, limit=args.limit)
    elif cmd == "refresh":
        refresh()
    elif cmd == "status":
        status()
