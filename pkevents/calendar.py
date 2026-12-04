"""Day-level Poké Portal News calendar and its bundled historical edition."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass, replace
from datetime import date, datetime
import calendar
from html import unescape
from http.client import HTTPException
from pathlib import Path
import re
from urllib.parse import unquote, urljoin, urlsplit
from zlib import error as ZlibError

from .activities import check_cancelled
from .storage import DATA, UserError, read_json, write_json


WIKI = "https://bulbapedia.bulbagarden.net/wiki/Pok%C3%A9_Portal_News"
SEED = Path(__file__).with_name("calendar_seed.json")
CACHE = DATA / "activity-calendar.json"
PAGE_LIMIT = 4 * 1024 * 1024
WIKI_URL = urlsplit(WIKI)
ARCHIVE_PATH = re.compile(re.escape(unquote(WIKI_URL.path)) + r"/(20\d{2})")
ARCHIVE_YEAR = re.compile(r"20\d{2}")
LINK = re.compile(r"""<a\b[^>]*\shref\s*=\s*(["'])(.*?)\1""", re.I | re.S)
PAGE_ERRORS = (OSError, ValueError, EOFError, HTTPException, ZlibError, UserError)
# The headings on these archive pages use the Americas date. The release
# notices give midnight UTC on the following dates.
UTC_STARTS = {
    ("2024-12-19", "2025-01-05"): "2024-12-20",  # Poké Portal News 253
    ("2024-11-28", "2025-01-05"): "2024-11-29",  # Poké Portal News 287
}
MONTHS = {name: index for index, name in enumerate(calendar.month_name) if name}
MONTH = "|".join(MONTHS)
POINT = re.compile(rf"(?:(?P<month>{MONTH}) )?(?P<day>\d{{1,2}})(?:,? (?P<year>20\d{{2}}))?")
HEADING = re.compile(r"<h([2-6])\b[^>]*>(.*?)</h\1>", re.S)
CAPTION = re.compile(r"<figcaption\b[^>]*>(.*?)</figcaption>", re.S)
KINDS = {"List of Tera Raid Battle events": "raid", "List of Mass Outbreak events": "outbreak"}


@dataclass(frozen=True)
class Period:
    kind: str
    start: str
    end: str
    name: str = ""
    gallery: tuple = ()
    note: str = ""

    @property
    def key(self):
        return f"{self.kind}:{self.start}:{self.end}"


@dataclass(frozen=True)
class RefreshResult:
    periods: list[Period]
    updated: str
    failures: dict[str, str]
    any_page_updated: bool


@dataclass(frozen=True)
class CalendarCache:
    pages: dict[str, list[Period]]
    years: list[str]
    annotations: list[Period]
    updated: str


def text(fragment):
    clean = unescape(re.sub(r"<[^>]+>", " ", fragment))
    return " ".join(clean.replace("[ edit ]", "").split())


def date_ranges(title):
    # Date headings can share the final year (and sometimes the month).
    title = re.sub(r",? \d{2}:\d{2} to \d{2}:\d{2} UTC,?", ",", title)
    default_year = re.search(r"20\d{2}", title)
    if not default_year:
        return []
    year, month = int(default_year[0]), None
    result = []
    for part in re.split(r",?\s+&\s+", title):
        pieces = part.strip(" ,").split(" to ")
        if len(pieces) > 2:
            return []
        points = []
        for piece in pieces:
            match = POINT.fullmatch(piece.strip(" ,"))
            if match is None:
                return []
            explicit_month, day, explicit_year = match.groups()
            month = MONTHS.get(explicit_month, month)
            year = int(explicit_year or year)
            try:
                points.append(date(year, month, int(day)))
            except (TypeError, ValueError):
                return []
        if len(points) == 2 and points[1] < points[0]:
            return []
        result.append((points[0].isoformat(), points[-1].isoformat()))
    return result


def parse_page(html, year=None):
    headings = list(HEADING.finditer(html))
    kind = "raid" if year == 2022 else None
    periods = []
    for index, heading in enumerate(headings):
        label = text(heading[2])
        level = int(heading[1])
        if level == 2 and year != 2022:
            kind = KINDS.get(label)
        if kind is None or not re.match(rf"^(?:{MONTH}) ", label):
            continue
        ranges = date_ranges(label)
        if not ranges:
            raise UserError(f"无法读取活动档期：{label}")
        end = next((other.start() for other in headings[index + 1:] if int(other[1]) <= level), len(html))
        section = html[heading.end():end]
        captions = CAPTION.findall(section)
        name = text(captions[0]) if captions else ""
        name = re.sub(r"\s+(?:event\s+)?banner$", "", name, flags=re.I)
        for start, end_date in ranges:
            periods.append(Period(kind, UTC_STARTS.get((start, end_date), start), end_date, name))
    return periods


def parse_rows(entries):
    periods = []
    for row in entries if isinstance(entries, list) else []:
        if not isinstance(row, list) or len(row) != 6:
            continue
        kind, start, end, name, gallery, note = row
        if kind not in KINDS.values() or not isinstance(name, str) or not isinstance(note, str):
            continue
        if not isinstance(gallery, list) or not all(
            isinstance(entry, list) and len(entry) == 2 and isinstance(entry[0], str)
            and isinstance(entry[1], list) and all(isinstance(file, str) for file in entry[1])
            for entry in gallery
        ):
            continue
        try:
            first, last = date.fromisoformat(start), date.fromisoformat(end)
        except (ValueError, TypeError):
            continue
        if first <= last and first.isoformat() == start and last.isoformat() == end:
            periods.append(Period(kind, UTC_STARTS.get((start, end), start), end, name, tuple(gallery), note))
    return periods


def read_periods(path):
    saved = read_cache(path)
    if saved is None:
        return [], ""
    return merge_active_pages(saved.pages, saved.years, saved.annotations), saved.updated


def seed_periods():
    seed = read_json(SEED, {})
    return parse_rows(seed.get("periods")) if isinstance(seed, dict) else []


def merge(*editions):
    result = {}
    for edition in editions:
        for period in edition:
            previous = result.get(period.key)
            if previous:
                period = Period(period.kind, period.start, period.end, period.name or previous.name,
                                period.gallery or previous.gallery, period.note or previous.note)
            result[period.key] = period
    return sorted(result.values(), key=lambda period: (period.start, period.end, period.kind))


def rows(periods):
    return [[p.kind, p.start, p.end, p.name, list(p.gallery), p.note] for p in periods]


def has_both_kinds(periods):
    return {period.kind for period in periods} == set(KINDS.values())


def read_cache(path):
    data = read_json(path, {})
    if not isinstance(data, dict):
        return None
    years = data.get("archive_links")
    sources = data.get("source_pages")
    if not isinstance(years, list) or not all(
        isinstance(year, str) and ARCHIVE_YEAR.fullmatch(year) for year in years
    ) or not isinstance(sources, dict):
        return None

    pages = {}
    for key, entries in sources.items():
        if key != "current" and not ARCHIVE_YEAR.fullmatch(key):
            continue
        parsed = parse_rows(entries)
        if parsed and len(parsed) == len(entries):
            pages[key] = parsed
    if not has_both_kinds(pages.get("current", ())):
        return None

    updated = data.get("updated", "")
    return CalendarCache(pages, sorted(set(years)), parse_rows(data.get("periods")),
                         updated if isinstance(updated, str) else "")


def merge_active_pages(pages, years, annotations):
    periods = merge(*(pages.get(year, ()) for year in years), pages.get("current", ()))
    keys = {period.key for period in periods}
    # Keep verified archive references and notes only for dates still listed.
    return merge((replace(period, name="") for period in annotations if period.key in keys), periods)


def cached():
    return read_periods(CACHE)


def archive_links(html):
    years = set()
    for _, href in LINK.findall(html):
        try:
            target = urlsplit(urljoin(WIKI, unescape(href)))
        except ValueError:
            continue
        if (target.scheme, target.netloc) != (WIKI_URL.scheme, WIKI_URL.netloc):
            continue
        match = ARCHIVE_PATH.fullmatch(unquote(target.path))
        if match:
            years.add(match[1])
    return sorted(years)


def refresh(request):
    saved = read_cache(CACHE) or CalendarCache({}, [], [], "")
    pages, years, updated = saved.pages, saved.years, saved.updated
    failures = {}

    def download(url):
        return request(url, PAGE_LIMIT, accept_gzip=True).decode("utf-8")

    try:
        html = download(WIKI)
        current = parse_page(html)
        if not has_both_kinds(current):
            raise UserError("无法确认活动年表的分类。")
        years = archive_links(html)
        pages["current"] = current
    except PAGE_ERRORS as error:
        failures["当前页"] = str(error)

    def read_archive(year):
        archive = parse_page(download(f"{WIKI}/{year}"), int(year))
        if not archive:
            raise UserError(f"无法读取 {year} 年的活动档案。")
        return archive

    if years:
        with ThreadPoolExecutor(max_workers=4) as workers:
            pending = {year: workers.submit(copy_context().run, read_archive, year) for year in years}
            for year, future in pending.items():
                try:
                    pages[year] = future.result()
                except PAGE_ERRORS as error:
                    failures[f"{year} 年"] = str(error)

    periods = merge_active_pages(pages, years, merge(seed_periods(), saved.annotations))
    if len(failures) == len(years) + 1:
        return RefreshResult(periods, updated, failures, any_page_updated=False)
    if not failures:
        updated = datetime.now().strftime("%Y-%m-%d %H:%M")
    check_cancelled()
    write_json(CACHE, {"periods": rows(periods), "updated": updated,
                       "archive_links": years, "source_pages": {key: rows(entries) for key, entries in pages.items()}})
    return RefreshResult(periods, updated, failures, any_page_updated=True)
