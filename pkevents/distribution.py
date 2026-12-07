"""Match a calendar period to one validated, immutable set of BCAT files."""

from concurrent.futures import CancelledError
from contextlib import contextmanager
from dataclasses import dataclass, replace
import hashlib
import io
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from threading import Lock
import time
import unicodedata
from urllib.error import HTTPError
import zipfile
from zlib import error as ZlibError

from . import activities, storage
from .helper_session import HelperUnavailable
from .storage import DATA, UserError


CITRUS = "https://citrusbolt.net/bcat/"
RAID_SUFFIXES = ("", "_1_3_0", "_2_0_0", "_3_0_0")
CACHE = DATA / "activity-distributions"
PROVIDERS = {"CitrusBolt", "EventsGallery"}
INDEX_CACHE_SECONDS = 300
_index_cache = {}
_index_cache_lock = Lock()
logger = logging.getLogger(__name__)


class InvalidCachedDistribution(UserError):
    """A previously verified cache entry needs to be checked again."""


@dataclass(frozen=True)
class Distribution:
    status: str
    provider: str = ""
    summary: str = ""
    number: str = ""
    payload: dict | None = None
    checksum: str = ""

    @property
    def ready(self):
        return self.status == "可导入"


def configure_logging():
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(DATA / "distribution.log", maxBytes=256 * 1024,
                                      backupCount=1, encoding="utf-8", delay=True)
    except OSError:
        return
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.WARNING)
    logger.propagate = False


@contextmanager
def distribution_attempt(period, source, target, *, publish_preview=None):
    try:
        yield
    except (CancelledError, HelperUnavailable):
        raise
    except Exception as error:
        logger.warning("%s · %s · %s · %s: %s", period.key, source, target, type(error).__name__, error)
    finally:
        if publish_preview is not None:
            publish_preview("")


def file_sets(kind, revision):
    if kind == "outbreak":
        if revision >= 2:
            yield {base + "_3_0_0" for base in activities.NAMES[kind]}
        if revision >= 1:
            yield {base + "_2_0_0" for base in activities.NAMES[kind] - {"zone_su2_array"}}
        return
    bases = activities.NAMES[kind] - {"event_raid_identifier"}
    for suffix in reversed(RAID_SUFFIXES[: min(revision + 2, 4)]):
        yield {base + suffix for base in bases}


def select_files(kind, revision, files):
    for names in file_sets(kind, revision):
        if not names.issubset(files):
            continue
        names = set(names)
        if kind == "raid":
            priority = next(name for name in names if name.startswith("raid_priority_array"))
            identifier = priority.replace("raid_priority_array", "event_raid_identifier")
            if identifier in files:
                names.add(identifier)
        return {name: files[name] for name in names}
    raise UserError("缺少适用于当前存档版本的一整组配信文件。")


def describe(kind, game, revision, files):
    payload = select_files(kind, revision, files)
    with storage.scratch() as temporary:
        folder = Path(temporary)
        for name, data in payload.items():
            (folder / name).write_bytes(data)
        result = storage.helper("event-summary", kind, folder, game, revision)
    if kind == "raid":
        priority = next(name for name in payload if name.startswith("raid_priority_array"))
        identifier = priority.replace("raid_priority_array", "event_raid_identifier")
        payload.setdefault(identifier, result["identifier"].to_bytes(4, "little"))
    return payload, result["encounters"]


def display_summary(kind, encounters):
    if not encounters:
        return ""
    if kind == "raid":
        entries = sorted(encounters, key=lambda entry: entry["stars"])
        names = dict.fromkeys(f'{entry["stars"]}星{entry["name"]}' for entry in entries)
        return "【帕底亚】" + "、".join(names)
    groups = {}
    for entry in encounters:
        groups.setdefault(entry["region"], {})[entry["name"]] = None
    return "；".join(f'【{region}】{"、".join(names)}' for region, names in groups.items())


def name_tokens(value):
    text = unicodedata.normalize("NFKD", value.casefold())
    text = "".join(character for character in text if not unicodedata.combining(character))
    return " " + " ".join(re.findall(r"[a-z0-9]+", text)) + " "


def title_matches(period, encounters):
    title = name_tokens(period.name)
    return any(name_tokens(entry["english"]) in title for entry in encounters)


def cached_source_index(key, load, *, fresh=False):
    if not fresh:
        with _index_cache_lock:
            cached = _index_cache.get(key)
            if cached is not None:
                index, updated = cached
                if time.monotonic() - updated < INDEX_CACHE_SECONDS:
                    return index
    index = load()
    with _index_cache_lock:
        _index_cache[key] = index, time.monotonic()
    return index


def gallery_index(kind, *, fresh=False):
    return cached_source_index(("EventsGallery", kind), lambda: download_gallery_index(kind), fresh=fresh)


def download_gallery_index(kind):
    commit, entries, _ = activities.discover_web(kind=kind)
    return activities.parse_index({"commit": commit, "events": entries})[0]


def live_gallery(period, game, revision, *, downloads=None, fresh=False):
    if not period.name:
        return None
    title = name_tokens(period.name).strip()
    words = set(title.split()) - {"a", "and", "appears", "battle", "black", "colored", "event", "gather",
                                  "mass", "outbreak", "outbreaks", "pokemon", "raid", "search", "shiny",
                                  "spotlight", "tera", "the", "unrivaled", "with"}
    if not words:
        return None
    index = gallery_index(period.kind, fresh=fresh)
    candidates = [event for event in index
                  if event.kind == period.kind and words.intersection(name_tokens(event.name).split())]
    candidates.sort(key=lambda entry: (len(words.intersection(name_tokens(entry.name).split())), entry.number),
                    reverse=True)
    for event in candidates:
        # Reused IDs do not establish a later occurrence. The archive date and the
        # decoded encounter must both agree before adding an unlisted gallery entry.
        with distribution_attempt(period, "EventsGallery", event.directory):
            metadata = download_once(downloads, (event.commit, event.directory, "id"),
                                     lambda: activities.fetch_files(event.commit, event.directory, ["Identifier.txt"]))
            if metadata["Identifier.txt"].decode("utf-8-sig").strip() != period.start.replace("-", ""):
                raise UserError("档案日期与所选档期不符。")
            files = download_once(downloads, (event.commit, event.directory),
                                  lambda: activities.download_activity(event))
            payload, encounters = describe(period.kind, game, revision, files)
            if not encounters or not (title_matches(period, encounters)
                                      or words.issubset(name_tokens(event.name).split())):
                raise UserError("档案内容与活动不符。")
            return Distribution("可导入", "EventsGallery", display_summary(period.kind, encounters),
                                f"{event.number:03d}", payload)
    return None


def history(edition, *, fresh=False):
    return cached_source_index(("CitrusBolt", edition), lambda: download_history(edition), fresh=fresh)


def download_history(edition):
    data = activities.request(f"{CITRUS}{edition}/history", 2 * 1024 * 1024).decode("utf-8")
    dates = {"raid": {}, "outbreak": {}}
    stamp = None
    for line in data.splitlines():
        match = re.fullmatch(r"\((\d{4}\.\d{2}\.\d{2}-\d{4})\)", line)
        if match:
            stamp = match[1]
        if not stamp or "Removed:" in line:
            continue
        for kind, path in (("raid", "raid"), ("outbreak", "encountOutbreak")):
            change = re.search(rf": {path}/files(?:/([^/]+)|\.meta)?$", line)
            if change:
                files = dates[kind].setdefault(stamp, set())
                name = change[1]
                if name and activities.file_kind(name) == kind:
                    files.add(name)
    if not dates["raid"] or not dates["outbreak"]:
        raise UserError("无法识别 CitrusBolt 配信变更记录。")
    return dates


def snapshots(period, edition, *, fresh=False):
    start_day = period.start.replace("-", ".")
    last_day = period.end.replace("-", ".")
    index = history(edition, fresh=fresh)
    entries = index[period.kind]
    stamps = sorted((s for s in entries if start_day <= s[:10] <= last_day),
                    key=lambda stamp: (stamp[:10], -int(stamp[-4:])))
    return [(stamp, entries[stamp]) for stamp in stamps]


def citrus_files(period, edition, stamp, revision, *, known_files=(), preview=None):
    part = "raid" if period.kind == "raid" else "encountOutbreak"
    url = f"{CITRUS}{edition}/{stamp}/{part}/files/"
    if known_files:
        try:
            selected = select_files(period.kind, revision, dict.fromkeys(known_files))
            return activities.fetch_named_files(url, selected, preview=preview)
        except HTTPError as error:
            if error.code != 404:
                raise
        except UserError:
            pass
    listing = activities.request(url, 128 * 1024).decode("utf-8")
    names = {name: None for name in re.findall(r'href="([^"/]+)"', listing)
             if activities.file_kind(name) == period.kind}
    selected = select_files(period.kind, revision, names)
    return activities.fetch_named_files(url, selected, preview=preview)


def gallery_files(period, archive, revision, *, preview=None):
    directory, listed = archive
    root = activities.ROOTS[period.kind] + "/"
    if not directory.startswith(root) or any(part in ("..", ".") for part in directory.split("/")):
        raise UserError("活动档案路径无效。")
    files = {name: None for name in listed if activities.file_kind(name) == period.kind}
    selected = select_files(period.kind, revision, files)
    return activities.fetch_files(activities.GALLERY_REVISION, directory, selected, preview=preview)


def raid_preview(period, game, publish, *, known_occurrence=False):
    if publish is None or period.kind != "raid":
        return None

    def preview(name, data):
        try:
            with storage.scratch() as temporary:
                path = Path(temporary) / name
                path.write_bytes(data)
                encounters = storage.helper("raid-preview", path, game)["encounters"]
        except (OSError, UserError):
            return
        if known_occurrence or title_matches(period, encounters):
            publish(display_summary(period.kind, encounters))

    return preview


def digest(files):
    return hashlib.sha256(b"".join(name.encode("ascii") + hashlib.sha256(data).digest()
                                   for name, data in sorted(files.items()))).hexdigest()


def cache_path(period, game, revision):
    token = hashlib.sha256(f"{period.key}:{game}:{revision}".encode()).hexdigest()
    return CACHE / (token + ".zip")


def cache_metadata(archive):
    entry = archive.getinfo("source.json")
    if entry.file_size > 32 * 1024:
        raise ValueError("Invalid cache metadata length.")
    meta = json.loads(archive.read(entry))
    if (not isinstance(meta, dict) or not isinstance(meta.get("provider"), str)
            or meta["provider"] not in PROVIDERS or not isinstance(meta.get("digest"), str)
            or re.fullmatch(r"[0-9a-f]{64}", meta["digest"]) is None
            or not isinstance(meta.get("number", ""), str)
            or not isinstance(meta.get("summary", ""), str)):
        raise ValueError("Invalid cache metadata.")
    return meta


CACHE_ERRORS = (OSError, ValueError, KeyError, EOFError, RuntimeError, zipfile.BadZipFile, ZlibError, UserError)


def read_cache(period, game, revision):
    with zipfile.ZipFile(cache_path(period, game, revision)) as archive:
        if sum(member.file_size for member in archive.infolist()) > 512000:
            raise ValueError("Invalid cache archive length.")
        meta = cache_metadata(archive)
        files = {name: archive.read(name) for name in archive.namelist()
                 if activities.file_kind(name) == period.kind}
    if meta["digest"] != digest(files):
        raise ValueError("Invalid cache checksum.")
    return meta, files


def cache_get(period, game, revision, *, upgrade=False):
    try:
        meta, files = read_cache(period, game, revision)
        payload, encounters = describe(period.kind, game, revision, files)
        result = Distribution("可导入", meta["provider"], display_summary(period.kind, encounters),
                              meta.get("number", ""), payload, meta["digest"])
        if upgrade and result.summary != meta.get("summary"):
            return cache_put(period, game, revision, result)
        return result
    except CACHE_ERRORS:
        return None


def cache_put(period, game, revision, result):
    activities.check_cancelled()
    path = cache_path(period, game, revision)
    try:
        payload = result.payload
        checksum = digest(payload)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("source.json", json.dumps({
                "provider": result.provider, "number": result.number, "digest": checksum,
                "summary": result.summary,
            }, ensure_ascii=False))
            for name, data in payload.items():
                archive.writestr(name, data)
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False, suffix=".tmp") as stream:
            temporary = Path(stream.name)
        try:
            with temporary.open("wb") as stream:
                stream.write(buffer.getvalue())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    except OSError:
        return result
    return replace(result, checksum=checksum)


def prepare_payload(period, game, revision, package):
    if package.checksum:
        cached = cache_get(period, game, revision)
        if (cached and cached.checksum == package.checksum and cached.provider == package.provider
                and (not package.summary or cached.summary == package.summary) and cached.number == package.number):
            return cached.payload
        raise InvalidCachedDistribution("活动配信缓存有变化或暂不可读取，请查看该期配信状态后重试。")
    payload, _ = describe(period.kind, game, revision, package.payload)
    return payload


def download_once(downloads, key, fetch):
    if downloads is None:
        return fetch()
    if key not in downloads:
        downloads[key] = fetch()
    return downloads[key]


def resolve(period, game, revision, *, online=True, force_refresh=False, publish_preview=None, downloads=None):
    if not force_refresh:
        cached = cache_get(period, game, revision, upgrade=True)
        if cached:
            return cached
    if not online:
        return Distribution("")

    def save(result):
        saved = cache_put(period, game, revision, result)
        return saved if saved.checksum else Distribution("暂不可用")

    own = "s" if game == "scarlet" else "v"
    for edition in (own, "v" if own == "s" else "s"):
        candidates = ()
        with distribution_attempt(period, "CitrusBolt", f"{edition}/history"):
            candidates = snapshots(period, edition, fresh=force_refresh)
        for stamp, known_files in candidates:
            with distribution_attempt(period, "CitrusBolt", f"{edition}/{stamp}", publish_preview=publish_preview):
                files = download_once(downloads, (period.kind, edition, stamp, revision),
                                      lambda: citrus_files(period, edition, stamp, revision, known_files=known_files,
                                                           preview=raid_preview(period, game, publish_preview)))
                payload, encounters = describe(period.kind, game, revision, files)
                if not title_matches(period, encounters):
                    # Some archives share a theme without using a species name. A byte-for-byte
                    # match to a verified same-period gallery case also establishes identity.
                    if not any(same_gallery(period, game, revision, entry, payload, downloads=downloads)
                               for entry in period.gallery):
                        raise UserError("快照内容与活动不符。")
                result = Distribution("可导入", "CitrusBolt", display_summary(period.kind, encounters), "", payload)
                return save(result)
    if force_refresh or not period.gallery:
        with distribution_attempt(period, "EventsGallery", f"{period.kind} 在线目录"):
            result = live_gallery(period, game, revision, downloads=downloads, fresh=force_refresh)
            if result:
                return save(result)
    for position, entry in enumerate(period.gallery, start=1):
        with distribution_attempt(period, "EventsGallery", f"关联档案 {position}", publish_preview=publish_preview):
            directory = entry[0]
            files = download_once(downloads, (directory, revision), lambda: gallery_files(
                period, entry, revision, preview=raid_preview(period, game, publish_preview, known_occurrence=True)))
            payload, encounters = describe(period.kind, game, revision, files)
            number = directory.removeprefix(activities.ROOTS[period.kind] + "/").split(" ", 1)[0]
            result = Distribution("可导入", "EventsGallery", display_summary(period.kind, encounters),
                                  number if number.isdigit() else "", payload)
            return save(result)
    return Distribution("暂不可用")


def same_gallery(period, game, revision, archive, payload, *, downloads=None):
    with distribution_attempt(period, "EventsGallery", "关联档案内容核对"):
        files = download_once(downloads, (archive[0], revision), lambda: gallery_files(period, archive, revision))
        expected, _ = describe(period.kind, game, revision, files)
        return expected == payload
    return False
