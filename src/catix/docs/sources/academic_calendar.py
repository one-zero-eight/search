"""The academic calendar (КУГ, календарный учебный график): the periods of every programme and year of study.

The eduwiki page AcademicCalendar links three PDFs on Yandex Disk (BS, MS, PhD of one academic year). Each is a grid: one
programme and year of study per block, 52 weeks (columns) × 7 weekdays (rows), one code per cell. The job reads the page from
the eduwiki snapshot (sources/eduwiki.py), asks Yandex Disk for the hash of each file, and parses the files that changed into
the table academic_calendar (db/academic_calendar.py reads it for the agent's get_academic_calendar).

Codes (CODES): Т теоретическое обучение, Н дисциплины и научный компонент, Э промежуточная аттестация (сессия), К каникулы,
У учебная практика, П производственная практика (PhD: практика), Д ГИА, ИА итоговая аттестация, `*` a public holiday.
"""

import hashlib
import io
import re
from datetime import date, timedelta

from psycopg.types.json import Jsonb

from catix.db import pg
from catix.docs.sources import network

PAGE = "AcademicCalendar"  # the title in eduwiki_pages
LINK = re.compile(r"\[(https://disk\.yandex\.\w+/\S+)\s+(BS|MS|PhD)\s+(\d{4})/(\d{4})\]", re.IGNORECASE)
LEVELS = {"bs": "bachelor", "ms": "master", "phd": "phd"}
YANDEX = "https://cloud-api.yandex.net/v1/disk/public/resources"
DOWNLOAD_HOSTS = frozenset({"downloader.disk.yandex.ru", "downloader.disk.yandex.net", "downloader.disk.yandex.com"})
MAX_PDF_BYTES = 25_000_000
HEADERS = {"User-Agent": "catix-docs/0.1 (Innopolis University assistant)"}
WEEKS = 52
ROMAN = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6}
CODES = {
    "Т": ("study", "теоретическое обучение"),
    "Н": ("study", "дисциплины (модули) и научный компонент"),
    "Э": ("exams", "промежуточная аттестация"),
    "К": ("vacation", "каникулы"),
    "У": ("practice", "учебная практика"),
    "П": ("practice", "производственная практика"),
    "Д": ("final_attestation", "ГИА (защита ВКР)"),
    "ИА": ("final_attestation", "итоговая аттестация"),
}
PHD_NAMES = {"П": "практика"}
HOLIDAY = "*"


def first_day(year: int) -> date:
    """The Monday on or before September 1: the first day of week 1."""
    d = date(year, 9, 1)
    return d - timedelta(days=d.weekday())


def tables_of(pdf: bytes) -> list[list[list[str | None]]]:
    import pdfplumber  # only the docs image has it

    out = []
    with pdfplumber.open(io.BytesIO(pdf)) as doc:
        for page in doc.pages:
            out.extend(page.extract_tables())
    return out


def periods_of(days: list[tuple[date, str]], level: str) -> tuple[list[dict], list[date]]:
    """The runs of one code (holidays and empty days do not split a run) and the public holidays; `days` is in date order."""
    holidays = [d for d, code in days if code == HOLIDAY]
    runs: list[dict] = []
    for d, code in days:
        if code in ("", HOLIDAY):
            continue
        if runs and runs[-1]["code"] == code:
            runs[-1]["to"] = d.isoformat()
            continue
        kind, name = CODES[code]
        if level == "phd":
            name = PHD_NAMES.get(code, name)
        runs.append({"code": code, "kind": kind, "name": name, "from": d.isoformat(), "to": d.isoformat()})
    return runs, holidays


def week_start(cell: str, year: int) -> date | None:
    """The Monday a week-date header cell ('31-06') names: pdfplumber yields the rotated text reversed ('60-13'), so both ways
    are tried; a range is valid when its end is 6 days after its start. Senior years start earlier (24-30 August)."""
    for text in (cell, cell[::-1]):
        a, b = (int(x) for x in text.split("-"))
        if not (1 <= a <= 31 and 1 <= b <= 31 and a + 6 - b in (0, 28, 29, 30, 31)):
            continue
        for month in (8, 9):
            try:
                d = date(year, month, a)
            except ValueError:
                continue
            if d.weekday() == 0 and abs((d - first_day(year)).days) <= 14:
                return d
    return None


def programmes(tables: list[list[list[str | None]]], level: str, year: int) -> list[dict]:
    tag = f"КУГ {level} {year}"
    allowed = set(CODES) | {HOLIDAY, ""}
    found: list[dict] = []
    current: dict | None = None
    for table in tables:
        if not table or len(table[0]) < WEEKS + 3:
            continue
        for row in table:
            cells = [(c or "").strip() for c in row]
            weeks = cells[-WEEKS:]
            header = cells[0].isdigit()
            if header:
                no = int(cells[0])
                if current is None or current["no"] != no:
                    meta = cells[:-WEEKS]
                    course = next((ROMAN[m] for m in meta[2:] if m in ROMAN), None)
                    if course is None:
                        raise ValueError(f"{tag}: row {no} names no year of study")
                    current = {"no": no, "direction": " ".join(meta[1].split()), "start": None,
                               "profile": "" if meta[2] in ROMAN else " ".join(meta[2].split()), "course": course, "days": []}
                    found.append(current)
            if current is None:
                continue
            if re.fullmatch(r"\d\d-\d\d", weeks[0]):
                current["start"] = week_start(weeks[0], year)
                if current["start"] is None:
                    raise ValueError(f"{tag}: week 1 does not start on {first_day(year)}")
                continue
            bad = [c for c in weeks if c not in allowed]
            if len(bad) == 1 and not header:
                raise ValueError(f"{tag}: unknown code {bad[0]!r} in row {current['no']}")
            if not bad and any(weeks):
                current["days"].append(weeks)
    if not found:
        raise ValueError(f"{tag}: no programmes")
    result = []
    for p in found:
        if p["start"] is None:
            raise ValueError(f"{tag}: no week dates")
        if len(p["days"]) != 7:
            raise ValueError(f"{tag}: row {p['no']} has {len(p['days'])} weekday rows, not 7")
        days = sorted(((p["start"] + timedelta(days=7 * w + d), code) for d, row in enumerate(p["days"]) for w, code in enumerate(row)))
        periods, holidays = periods_of(days, level)
        result.append({"row_no": p["no"], "direction": p["direction"], "profile": p["profile"], "course": p["course"],
                       "first_day": p["start"], "periods": periods, "public_holidays": holidays})
    return result


def _download_allowed(url: str) -> bool:
    origin = network.authority(url)
    return origin is not None and origin[0] == "https" and origin[1] in DOWNLOAD_HOSTS


def fetch() -> int:
    """Parse the КУГ files of the eduwiki page that changed; the number of files."""
    with pg.connection() as conn:
        page = conn.execute("SELECT wikitext FROM eduwiki_pages WHERE title = %s AND NOT deleted", (PAGE,)).fetchone()
    links = LINK.findall(page["wikitext"] or "") if page else []
    if not links:
        print("AcademicCalendar: no КУГ links on the eduwiki page", flush=True)
        return 0
    changed = 0
    with network.client(timeout=60, headers=HEADERS) as client:
        for url, word, y1, _ in links:
            level, year = LEVELS[word.lower()], int(y1)
            resp = network.read(client, "GET", YANDEX, lambda u: network.authority(u) == ("https", "cloud-api.yandex.net"),
                                params={"public_key": url}, limit=1024 * 1024)
            resp.raise_for_status()
            meta = resp.json()
            file_url = meta["file"]
            if not isinstance(file_url, str) or not _download_allowed(file_url):
                raise network.DestinationDenied("calendar file URL is not on Yandex Disk's download hosts")
            with pg.connection() as conn:
                same = conn.execute("SELECT 1 FROM academic_calendar WHERE level = %s AND academic_year = %s AND file_sha256 = %s LIMIT 1",
                                    (level, year, meta["sha256"])).fetchone()
            if same:
                continue
            pdf = network.read(client, "GET", file_url, _download_allowed, limit=MAX_PDF_BYTES)
            pdf.raise_for_status()
            rows = programmes(tables_of(pdf.content), level, year)
            sha = meta.get("sha256") or hashlib.sha256(pdf.content).hexdigest()
            with pg.connection() as conn, conn.transaction():
                conn.execute("DELETE FROM academic_calendar WHERE level = %s AND academic_year = %s", (level, year))
                for r in rows:
                    conn.execute(
                        "INSERT INTO academic_calendar (level, academic_year, row_no, direction, profile, course, first_day, periods,"
                        " public_holidays, file_url, file_name, file_sha256, file_modified) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                        (level, year, r["row_no"], r["direction"], r["profile"], r["course"], r["first_day"], Jsonb(r["periods"]),
                         r["public_holidays"], url, meta.get("name"), sha, meta.get("modified")))
            changed += 1
            print(f"{level} {year}/{year + 1}: {len(rows)} programmes", flush=True)
    return changed
