"""EventsGallery catalog, commit-pinned package downloads and local ZIP support."""

from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from datetime import datetime
import gzip
from hashlib import sha256
from http.client import HTTPException
import json
from pathlib import Path, PurePosixPath
import re
from tempfile import NamedTemporaryFile
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from .storage import DATA, UserError, read_json, write_json


GALLERY = "https://github.com/projectpokemon/EventsGallery"
API = "https://api.github.com/repos/projectpokemon/EventsGallery"
RAW = "https://raw.githubusercontent.com/projectpokemon/EventsGallery/"
GALLERY_REVISION = "f1f3095183ee54dca63216164adb1f278714ec55"
TYPE_LABELS = {"raid": "团体战", "outbreak": "大量出现"}
ROOTS = {"raid": "Released/Gen 9/SV/Raid Events", "outbreak": "Released/Gen 9/SV/Outbreak Events"}
NAMES = {
    "raid": {"event_raid_identifier", "fixed_reward_item_array", "lottery_reward_item_array",
             "raid_enemy_array", "raid_priority_array"},
    "outbreak": {"pokedata_array", "zone_main_array", "zone_su1_array", "zone_su2_array"},
}
CLEAR = {
    "raid": "Released/Gen 9/SV/Raid Events/000 Base Data/Files",
    "outbreak2": "Released/Gen 9/SV/Outbreak Events/000 Null Outbreak Event/2.0.0/Files",
    "outbreak3": "Released/Gen 9/SV/Outbreak Events/000 Null Outbreak Event/3.0.0/Files",
}
# SHA-256 of the clear files in GALLERY_REVISION.
CLEAR_CHECKSUMS = {
    "raid": {
        "event_raid_identifier": "df3f619804a92fdb4057192dc43dd748ea778adc52bc498ce80524c014b81119",
        "fixed_reward_item_array": "ebf1bd9f668cee6441b1fa762f600b133458b9bc6213fd8e598ab8bb6c24c1f0",
        "lottery_reward_item_array": "6a60a50dd4cfb68af59f4d904652492413ec8eb98c46d93b7779778a7bbc0c77",
        "raid_enemy_array": "f8efaf796ff77251df1aeaa23e030ac93a6e1412a5dcbf713db85199be4151f3",
        "raid_priority_array": "c560924c95237b07755207eaed87fb2d96b852359ba1c9c50c459829cfe8d4d2",
    },
    "outbreak2": {
        "pokedata_array_2_0_0": "62e3fd478a592b2d2f99fde5cfdfe36f31fb73410e31d562bf62baa3ba095b54",
        "zone_main_array_2_0_0": "649aa2594a107e719caa31cbc1f1a7871a93d2ac5c02dae07f7268630a19c67c",
        "zone_su1_array_2_0_0": "649aa2594a107e719caa31cbc1f1a7871a93d2ac5c02dae07f7268630a19c67c",
    },
    "outbreak3": {
        "pokedata_array_3_0_0": "62e3fd478a592b2d2f99fde5cfdfe36f31fb73410e31d562bf62baa3ba095b54",
        "zone_main_array_3_0_0": "649aa2594a107e719caa31cbc1f1a7871a93d2ac5c02dae07f7268630a19c67c",
        "zone_su1_array_3_0_0": "649aa2594a107e719caa31cbc1f1a7871a93d2ac5c02dae07f7268630a19c67c",
        "zone_su2_array_3_0_0": "649aa2594a107e719caa31cbc1f1a7871a93d2ac5c02dae07f7268630a19c67c",
    },
}
CACHE = DATA / "catalog.json"
SHA = re.compile(r"[0-9a-f]{40}\Z")
FILE_DOWNLOADS = ThreadPoolExecutor(max_workers=4)
_cancel_requests = ContextVar("cancel_requests", default=None)


@dataclass(frozen=True)
class Activity:
    kind: str
    number: int
    name: str
    directory: str
    files: tuple[str, ...]
    commit: str


@contextmanager
def cancel_requests_when(event):
    token = _cancel_requests.set(event)
    try:
        yield
    finally:
        _cancel_requests.reset(token)


def check_cancelled():
    cancelled = _cancel_requests.get()
    if cancelled is not None and cancelled.is_set():
        raise CancelledError()


def request(url, limit, *, accept_gzip=False):
    check_cancelled()
    headers = {"User-Agent": "PKEvents/1.0"}
    if accept_gzip:
        headers["Accept-Encoding"] = "gzip"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=12) as response:
            if accept_gzip and response.headers.get("Content-Encoding", "").strip().lower() == "gzip":
                with gzip.GzipFile(fileobj=response) as decompressed:
                    data = decompressed.read(limit + 1)
            else:
                length = getattr(response, "length", None)
                data = response.read(limit + 1)
                if length is not None and len(data) < length and len(data) <= limit:
                    raise OSError("活动来源响应未完整接收。")
    except HTTPException as error:
        raise OSError(f"活动来源的 HTTP 响应异常：{error}") from error
    check_cancelled()
    if len(data) > limit:
        raise UserError("活动来源返回的数据超出预期大小。")
    return data


def read_api(endpoint):
    return json.loads(request(API + endpoint, 16 * 1024 * 1024))


def file_kind(name):
    base = re.sub(r"_(?:1_3_0|2_0_0|3_0_0)$", "", name)
    return next((kind for kind, names in NAMES.items() if base in names), None)


def validate_names(kind, names, *, allow_derived_identifier=False):
    bases = {re.sub(r"_(?:1_3_0|2_0_0|3_0_0)$", "", name) for name in names}
    required = NAMES[kind] - {"zone_su2_array"}
    if allow_derived_identifier:
        required.discard("event_raid_identifier")
    if not required.issubset(bases):
        raise UserError("活动包缺少所需文件：" + "、".join(sorted(required - bases)))


def parse_index(data):
    commit = data.get("commit")
    if not isinstance(commit, str) or not SHA.fullmatch(commit):
        raise UserError("活动列表没有有效的提交版本。")
    events = []
    for row in data["events"]:
        event = Activity(row["kind"], row["number"], row["name"], row["directory"], tuple(row["files"]), commit)
        root = ROOTS.get(event.kind)
        if (not root or not event.directory.startswith(root + "/")
                or "/" in event.directory[len(root) + 1:]
                or any(file_kind(name) != event.kind or "/" in name or "\\" in name for name in event.files)):
            raise UserError("活动列表含有无效路径。")
        events.append(event)
    return events, data.get("updated", "")


def cached_index():
    try:
        return parse_index(read_json(CACHE, {}))
    except (KeyError, TypeError, ValueError, UserError):
        return [], ""


def refresh_index():
    try:
        commit, events, clear_names = discover_api()
    except urllib.error.HTTPError as error:
        if error.code not in (403, 429):
            raise
        commit, events, clear_names = discover_web()
    if {row["kind"] for row in events} != set(ROOTS):
        raise UserError("未能读到完整的团体战和大量出现档案。")
    data = {"commit": commit, "updated": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "events": sorted(events, key=lambda row: (row["kind"], row["number"]))}
    parsed = parse_index(data)
    write_json(CACHE, data)

    clear_error = False
    for key, names in clear_names.items():
        try:
            kind = "raid" if key == "raid" else "outbreak"
            validate_names(kind, names)
            payload = fetch_files(commit, CLEAR[key], names)
            write_cached_clear(key, payload)
        except (OSError, ValueError, UserError):
            clear_error = True
    return *parsed, clear_error


def discover_api():
    revision = read_api("/commits/master")
    commit = revision["sha"]
    tree = revision["commit"]["tree"]["sha"]
    if not SHA.fullmatch(commit) or not SHA.fullmatch(tree):
        raise UserError("无法确认活动档案的提交。")
    listing = read_api(f"/git/trees/{tree}?recursive=1")
    if listing.get("truncated"):
        raise UserError("活动档案列表不完整。")
    events = {}
    clear_names = {key: [] for key in CLEAR}
    for entry in listing["tree"]:
        if entry["type"] != "blob":
            continue
        path = PurePosixPath(entry["path"])
        kind = file_kind(path.name)
        if not kind or path.parent.name != "Files":
            continue
        directory = str(path.parent.parent)
        if str(path.parent) in CLEAR.values():
            key = next(key for key, value in CLEAR.items() if str(path.parent) == value)
            clear_names[key].append(path.name)
        if str(path.parent.parent.parent) != ROOTS[kind]:
            continue
        match = re.fullmatch(r"(\d+) (.+)", path.parent.parent.name)
        if not match or int(match[1]) == 0:
            continue
        row = events.setdefault(directory, {
            "kind": kind, "number": int(match[1]), "name": match[2],
            "directory": directory, "files": [],
        })
        row["files"].append(path.name)
    return commit, list(events.values()), clear_names


def web_directory(revision, directory):
    url = f"{GALLERY}/tree/{revision}/{urllib.parse.quote(directory, safe='/')}"
    html = request(url, 5 * 1024 * 1024).decode("utf-8")
    oid = re.search(r'"currentOid"\s*:\s*"([0-9a-f]{40})"', html)
    items = re.search(r'"tree"\s*:\s*\{\s*"items"\s*:\s*', html)
    if oid is None or items is None:
        raise UserError("GitHub 档案目录格式无法识别。")
    entries, _ = json.JSONDecoder().raw_decode(html, items.end())
    return oid[1], entries


def discover_web(*, kind=None):
    if kind is None:
        commit, raids = web_directory("master", ROOTS["raid"])
        _, outbreaks = web_directory(commit, ROOTS["outbreak"])
        directories = (("raid", raids), ("outbreak", outbreaks))
    else:
        commit, entries = web_directory("master", ROOTS[kind])
        directories = ((kind, entries),)
    events = []
    for event_kind, entries in directories:
        for entry in entries:
            match = re.fullmatch(r"(\d+) (.+)", entry["name"])
            if entry["contentType"] == "directory" and match and int(match[1]) != 0:
                events.append({"kind": event_kind, "number": int(match[1]), "name": match[2],
                               "directory": entry["path"], "files": []})
    names = {
        "raid": NAMES["raid"],
        "outbreak2": [name + "_2_0_0" for name in NAMES["outbreak"] - {"zone_su2_array"}],
        "outbreak3": [name + "_3_0_0" for name in NAMES["outbreak"]],
    }
    return commit, events, names


def fetch_files(commit, directory, names, *, preview=None):
    if not SHA.fullmatch(commit):
        raise UserError("活动版本无效。")
    base = RAW + commit + "/" + urllib.parse.quote(directory, safe="/") + "/"
    return fetch_named_files(base, names, preview=preview)


def fetch_named_files(base, names, *, preview=None):
    def fetch(name):
        return name, request(base + urllib.parse.quote(name, safe=""), 512000)

    first = next((name for name in names if name.startswith("raid_enemy_array")), None) if preview else None
    names = sorted(names, key=lambda name: (name != first, name))
    tasks = [FILE_DOWNLOADS.submit(copy_context().run, fetch, name) for name in names]
    try:
        if first is not None:
            name, data = tasks[0].result()
            if any(not task.done() for task in tasks[1:]):
                preview(name, data)
        return dict(task.result() for task in tasks)
    finally:
        for task in tasks:
            task.cancel()


def write_cached_clear(key, payload):
    directory = DATA / "clear" / key
    directory.mkdir(parents=True, exist_ok=True)
    for name, data in payload.items():
        with NamedTemporaryFile(dir=directory, delete=False, suffix=".tmp") as stream:
            draft = Path(stream.name)
        try:
            draft.write_bytes(data)
            draft.replace(directory / name)
        finally:
            draft.unlink(missing_ok=True)


def clear_payload(kind, revision, *, online=True):
    key = kind if kind == "raid" else f"outbreak{2 if revision == 1 else 3}"
    source = DATA / "clear" / key
    checksums = CLEAR_CHECKSUMS[key]
    try:
        files = {name: (source / name).read_bytes() for name in checksums}
        if clear_files_match(files, checksums):
            return files
    except OSError:
        pass

    if not online:
        raise UserError("清除数据缺失或损坏。请联网后重试。")
    try:
        payload = fetch_files(GALLERY_REVISION, CLEAR[key], checksums)
        if not clear_files_match(payload, checksums):
            raise UserError("下载的清除数据未通过校验。")
        write_cached_clear(key, payload)
        return payload
    except (OSError, UserError) as error:
        raise UserError(f"无法补齐清除数据，请重试。\n{error}") from error


def clear_files_match(files, checksums):
    return files.keys() == checksums.keys() and all(
        sha256(files[name]).hexdigest() == expected for name, expected in checksums.items()
    )


def download_activity(activity):
    directory = activity.directory + "/Files"
    names = activity.files
    if not names:
        _, entries = web_directory(activity.commit, directory)
        names = [entry["name"] for entry in entries
                 if entry["contentType"] == "file" and file_kind(entry["name"]) == activity.kind]
    validate_names(activity.kind, names)
    return fetch_files(activity.commit, directory, names)


def local_activity(path):
    items = {}
    roots = set()
    kinds = set()
    with zipfile.ZipFile(path) as archive:
        members = archive.infolist()
        if len(members) > 1024 or sum(info.file_size for info in members) > 32 * 1024 * 1024:
            raise UserError("活动 ZIP 包含过多数据。")
        for info in members:
            posix = PurePosixPath(info.filename)
            kind = file_kind(posix.name)
            if not kind:
                continue
            if (posix.is_absolute() or "\\" in info.filename or ":" in info.filename
                    or ".." in posix.parts or info.is_dir()
                    or (info.external_attr >> 16) & 0o170000 == 0o120000
                    or posix.name in items):
                raise UserError("活动 ZIP 含有无效或重复的文件。")
            roots.add(posix.parent)
            kinds.add(kind)
            items[posix.name] = archive.read(info)
    if len(roots) != 1 or len(kinds) != 1:
        raise UserError("每个 ZIP 应包含一期团体战或大量出现的活动文件。")
    kind = kinds.pop()
    validate_names(kind, items, allow_derived_identifier=True)
    return kind, items


def stage_payload(folder, payload, kind, revision, clear=False):
    folder.mkdir()
    for name, data in payload.items():
        (folder / name).write_bytes(data)
    if kind == "outbreak" and not clear and revision >= 2 and "zone_su2_array_3_0_0" not in payload:
        fallback = folder / "null-base"
        fallback.mkdir()
        base = clear_payload(kind, revision)
        name = "zone_su2_array_3_0_0"
        (fallback / name).write_bytes(base[name])
