"""Save inspection, backup and transactional replacement."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import ctypes
from ctypes import wintypes
from hashlib import sha256
import json
import os
import re
from secrets import token_hex
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

from .helper_session import HelperSession


ROOT = Path(__file__).resolve().parent.parent
PACKAGED = getattr(sys, "frozen", False)
APP_HOME = Path(sys.executable).parent if PACKAGED else ROOT
DATA = APP_HOME / "data" if PACKAGED else ROOT / "build/data/dev"
RELEASE_DATA = ROOT / "build/data/release"
if not PACKAGED and os.getenv("PKEVENTS_RELEASE_CACHE") == "1":
    DATA = RELEASE_DATA
HELPER = (APP_HOME / "helper" if PACKAGED else ROOT / "build/output/helper") / "PKEvents.SaveEditor.exe"
GAMES = {"scarlet": "Pokemon Scarlet", "violet": "Pokemon Violet"}
MAX_ARCHIVE_SIZE = 128 * 1024 * 1024
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
BACKUP_NAME = re.compile(r"Pokemon (?:Scarlet|Violet) [0-9]{14}(?:[0-9]{3})?\.zip", re.IGNORECASE)
_editor = ContextVar("editor", default=None)


class UserError(Exception):
    """An error that can be displayed without a traceback."""


@contextmanager
def scratch():
    parent = DATA / "tmp" if PACKAGED else ROOT / ".build/tmp"
    parent.mkdir(parents=True, exist_ok=True)
    # On Windows, TemporaryDirectory would assign a private ACL to this folder.
    directory = parent / f"task-{token_hex(6)}"
    directory.mkdir()
    try:
        yield str(directory)
    finally:
        shutil.rmtree(directory)


def read_json(path, fallback):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return fallback


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, delete=False, mode="w", encoding="utf-8", suffix=".tmp"
    ) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream, ensure_ascii=False, indent=2)
        except BaseException:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def editor_session():
    return HelperSession([str(HELPER), "serve"], cwd=HELPER.parent, creationflags=CREATE_NO_WINDOW)


@contextmanager
def use_editor(session, *, background=False, stopping=None):
    token = _editor.set((session, background, stopping))
    try:
        yield
    finally:
        _editor.reset(token)


def helper(command, *arguments):
    editor = _editor.get()
    if editor is not None:
        session, background, stopping = editor
        output = Path(arguments[-1]) if command in {"event", "clear", "items"} else None
        response = session.call([command, *map(str, arguments)], background=background,
                                stopping=stopping, retry_output=output)
        if not response["ok"]:
            raise UserError(response["error"])
        return response["result"]

    if not HELPER.is_file():
        raise UserError("找不到存档辅助程序。请从完整发布目录启动。")
    try:
        run = subprocess.run(
            [str(HELPER), command, *(str(argument) for argument in arguments)],
            cwd=HELPER.parent,
            capture_output=True,
            timeout=30,
            creationflags=CREATE_NO_WINDOW,
        )
        response = json.loads(run.stdout.decode("utf-8"))
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        raise UserError(f"存档辅助程序未返回可用结果：{error}") from error
    if run.returncode or not response.get("ok"):
        raise UserError(response.get("error", "存档操作失败。"))
    return response["result"]


def ensure_emulator_closed():
    if os.name != "nt":
        return
    try:
        names = running_programs()
    except OSError as error:
        raise UserError("无法确认龙神是否已关闭。") from error
    if any(re.search(r"ryujinx|ryubing", name, re.IGNORECASE) for name in names):
        raise UserError("请关闭龙神（Ryujinx / Ryubing）后再操作存档。")


def running_programs():
    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
            ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
            ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
            ("executable", wintypes.WCHAR * 260),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    snapshot = kernel.CreateToolhelp32Snapshot
    snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    snapshot.restype = wintypes.HANDLE
    first = kernel.Process32FirstW
    next_entry = kernel.Process32NextW
    close = kernel.CloseHandle
    for function in (first, next_entry):
        function.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
        function.restype = wintypes.BOOL
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    handle = snapshot(2, 0)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    entry = ProcessEntry()
    entry.size = ctypes.sizeof(entry)
    names = []
    try:
        found = first(handle, ctypes.byref(entry))
        while found:
            names.append(entry.executable)
            found = next_entry(handle, ctypes.byref(entry))
        error = ctypes.get_last_error()
        if error != 18:  # ERROR_NO_MORE_FILES
            raise ctypes.WinError(error)
        return names
    finally:
        close(handle)


def resolve_directory(value, label="存档目录"):
    if not str(value).strip():
        raise UserError(f"请选择{label}。")
    try:
        directory = Path(value).resolve(strict=True)
        is_directory = directory.is_dir()
    except (OSError, ValueError) as error:
        raise UserError(f"{label}不存在或不可访问。") from error
    if not is_directory:
        raise UserError(f"{label}须为文件夹。")
    return directory


def save_directory(value):
    directory = resolve_directory(value)
    main = directory / "main"
    if not main.is_file() or main.is_symlink():
        raise UserError("存档目录缺少可用的 main 文件。请选择龙神打开的用户存档目录。")
    return directory


def open_windows_mutex(kernel, name):
    create = kernel.CreateMutexW
    create.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    create.restype = wintypes.HANDLE
    ctypes.set_last_error(0)
    handle = create(None, False, name)
    error = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(error)
    return handle, error == 183  # ERROR_ALREADY_EXISTS


def claim_application_instance():
    if os.name != "nt":
        return True
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    handle, already_running = open_windows_mutex(kernel, r"Local\PKEvents.Application")
    if already_running:
        close = kernel.CloseHandle
        close.argtypes = [wintypes.HANDLE]
        close.restype = wintypes.BOOL
        close(handle)
        return False
    # The kernel closes this handle when the process exits, after background work ends.
    return True


@contextmanager
def save_lock(directory):
    if os.name != "nt":
        import fcntl

        descriptor = os.open(directory, os.O_RDONLY)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise UserError("这个存档目录正在执行另一项操作。") from error
            yield
        finally:
            os.close(descriptor)
        return

    identity = os.path.normcase(os.fspath(directory.resolve()))
    name = "Global\\PKEvents.Save." + sha256(identity.encode("utf-8")).hexdigest()
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    wait = kernel.WaitForSingleObject
    wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    wait.restype = wintypes.DWORD
    release = kernel.ReleaseMutex
    close = kernel.CloseHandle
    for function in (release, close):
        function.argtypes = [wintypes.HANDLE]
        function.restype = wintypes.BOOL

    try:
        handle, _ = open_windows_mutex(kernel, name)
    except OSError as error:
        raise UserError(f"无法锁定存档目录：{error}") from error
    try:
        result = wait(handle, 0)
        if result == 0x102:  # WAIT_TIMEOUT
            raise UserError("这个存档目录正在执行另一项操作。")
        if result not in (0, 0x80):  # WAIT_OBJECT_0 or WAIT_ABANDONED (owned by this thread)
            raise UserError(f"无法锁定存档目录：{ctypes.WinError(ctypes.get_last_error())}")
        try:
            yield
        finally:
            release(handle)
    finally:
        close(handle)


def protected_save_name(name):
    lower = name.casefold()
    return bool(BACKUP_NAME.fullmatch(name) or (lower.startswith(".pkevents-") and lower.endswith(".tmp")))


def files_in(directory):
    return tuple(sorted(
        (path for path in directory.iterdir()
         if path.is_file() and not path.is_symlink() and not protected_save_name(path.name)),
        key=lambda path: path.name.casefold(),
    ))


def edition_matches(info, game):
    if info["game"] != game:
        raise UserError(f"这个 main 属于 {GAMES[info['game']]}，请选择对应的游戏标签。")


@dataclass(frozen=True)
class Inspection:
    directory: Path
    edition: str
    revision: int
    names: tuple[str, ...]
    modified: str
    main: bytes
    activities: dict[str, list[dict] | None] | None = None


def inspect_main(content, *, include_activities=False):
    with scratch() as work:
        original = Path(work) / "main"
        original.write_bytes(content)
        return helper("inspect-activities" if include_activities else "inspect", original)


def inspect_save(value, game, *, include_activities=False):
    directory = save_directory(value)
    main = directory / "main"
    stat = main.stat()
    content = read_bounded(main)
    info = inspect_main(content, include_activities=include_activities)
    edition_matches(info, game)
    modified = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    return Inspection(directory, info["game"], info["revision"],
                      tuple(path.name for path in files_in(directory)), modified, content, info.get("activities"))


def read_inventory(snapshot):
    with scratch() as work:
        path = Path(work) / "main"
        path.write_bytes(snapshot.main)
        return helper("inventory", path)


def read_bounded(path):
    with path.open("rb") as stream:
        data = stream.read(MAX_ARCHIVE_SIZE + 1)
    if len(data) > MAX_ARCHIVE_SIZE:
        raise UserError(f"文件过大：{path.name}。")
    return data


def read_snapshot(directory):
    files = {}
    size = 0
    for path in files_in(directory):
        content = read_bounded(path)
        size += len(content)
        if size > MAX_ARCHIVE_SIZE or len(files) >= 128:
            raise UserError("存档目录包含过多数据。请确认选择的是用户存档目录。")
        files[path.name] = content
    return files


def write_backup(files, backup_dir, game):
    if not str(backup_dir).strip():
        raise UserError("请选择备份目录。")
    directory = Path(backup_dir).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".pkevents-", suffix=".tmp",
                                     delete=False) as temporary:
        draft = Path(temporary.name)
    try:
        with draft.open("wb") as stream:
            with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
                for name, data in files.items():
                    archive.writestr(name, data)
            stream.flush()
            os.fsync(stream.fileno())
        with zipfile.ZipFile(draft) as archive:
            if archive.namelist() != list(files) or archive.testzip() is not None:
                raise UserError("备份 ZIP 未通过完整性检查。")
        for _ in range(100):
            now = datetime.now()
            stamp = now.strftime("%Y%m%d%H%M%S") + f"{now.microsecond // 1000:03d}"
            target = directory / f"{GAMES[game]} {stamp}.zip"
            try:
                # On Windows rename fails if the destination already exists.
                draft.rename(target)
                return target
            except FileExistsError:
                time.sleep(0.003)
        raise UserError("未能选到可用的备份文件名。")
    finally:
        draft.unlink(missing_ok=True)


def export_save(directory, backup_dir, game):
    directory = save_directory(directory)
    with save_lock(directory):
        ensure_emulator_closed()
        inspection = inspect_save(directory, game)
        original = read_snapshot(directory)
        if original.get("main") != inspection.main:
            raise UserError("存档在导出期间发生变化，请重试。")
        return write_backup(original, backup_dir, game)


def flat_name(name):
    return (name not in ("", ".", "..") and not name.endswith((".", " "))
            and not re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
            and not re.match(r"(?i)^(CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³])(?:\.|$)", name))


def restore_target(directory, name):
    if not flat_name(name):
        raise UserError(f"恢复目标文件名无效：{name}。")
    if protected_save_name(name):
        raise UserError(f"恢复包包含受保护的备份或临时文件：{name}。")
    target = directory / name
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise UserError(f"恢复目标不是普通文件：{name}。")
    if target.exists():
        actual = target.resolve(strict=True)
        if actual.parent != directory or protected_save_name(actual.name):
            raise UserError(f"恢复包指向受保护的备份或临时文件：{name}。")
        return actual
    return target


def restore_targets(directory, names):
    directory = directory.resolve()
    targets = {name: restore_target(directory, name) for name in names}
    if len(set(targets.values())) != len(targets):
        raise UserError("恢复包中有多个条目指向同一个存档文件。")
    return targets


def read_backup(path, game, directory=None):
    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
            if len(members) > 128 or sum(item.file_size for item in members) > MAX_ARCHIVE_SIZE:
                raise UserError("备份 ZIP 包含过多数据。")
            seen = set()
            for info in members:
                name = info.filename
                if (not flat_name(name) or name.casefold() in seen
                        or (info.external_attr >> 16) & 0o170000 in (0o120000, 0o040000)):
                    raise UserError("备份 ZIP 含子路径、重复或无效文件名。")
                if protected_save_name(name):
                    raise UserError(f"恢复包包含受保护的备份或临时文件：{name}。")
                seen.add(name.casefold())
            names = [info.filename for info in members]
            if "main" not in names:
                raise UserError("备份 ZIP 缺少 main。")
            if directory is not None:
                restore_targets(Path(directory), names)
            entries = {info.filename: archive.read(info) for info in members}
    except zipfile.BadZipFile as error:
        raise UserError("备份 ZIP 已损坏或格式无效。") from error
    edition_matches(inspect_main(entries["main"]), game)
    return entries


def replace_bytes(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".pkevents-", suffix=".tmp",
                                     delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def commit_restore(directory, originals, entries):
    targets = restore_targets(directory, entries)
    snapshot = {os.path.normcase(name): content for name, content in originals.items()}
    committed = []
    try:
        for name, content in sorted(entries.items(), key=lambda pair: pair[0] == "main"):
            target = targets[name]
            replace_bytes(target, content)
            committed.append(target)
    except (OSError, UserError) as failure:
        rollback_errors = []
        for target in reversed(committed):
            try:
                original = snapshot.get(os.path.normcase(target.name))
                if original is not None:
                    replace_bytes(target, original)
                else:
                    target.unlink()
            except OSError:
                rollback_errors.append(target.name)
        if rollback_errors:
            raise UserError("部分文件回退失败：" + "、".join(rollback_errors)) from failure
        raise


@dataclass(frozen=True)
class RestorePreview:
    directory: Path
    entries: dict[str, bytes]
    originals: dict[str, bytes]


def preview_restore(value, archive, game):
    directory = resolve_directory(value)
    entries = read_backup(archive, game, directory)
    with save_lock(directory):
        originals = read_snapshot(directory)
    main_name = next((name for name in originals if os.path.normcase(name) == "main"), None)
    if main_name is not None:
        try:
            info = inspect_main(originals[main_name])
        except UserError:
            pass  # A damaged main can still be backed up and replaced.
        else:
            edition_matches(info, game)
    return RestorePreview(directory, entries, originals)


def restore_save(preview, backup_dir, game):
    directory = resolve_directory(preview.directory)
    if directory != preview.directory:
        raise UserError("存档目录已变化，请重新发起恢复。")
    with save_lock(directory):
        ensure_emulator_closed()
        originals = read_snapshot(directory)
        if originals != preview.originals:
            raise UserError("存档文件已变化，请重新发起恢复。")
        restore_targets(directory, preview.entries)
        backup = write_backup(originals, backup_dir, game) if originals else None
        try:
            ensure_emulator_closed()
            if read_snapshot(directory) != originals:
                raise UserError("存档文件已变化，请重新发起恢复。")
            commit_restore(directory, originals, preview.entries)
        except (OSError, UserError) as error:
            if backup is not None:
                raise UserError(f"{error}\n已生成备份：{backup}") from error
            raise


def transaction(value, backup_dir, game, operation, *, expected=None, prepare=None):
    """Run a write against a copy. Return the backup path on success."""
    directory = save_directory(value)
    with save_lock(directory), scratch() as work:
        ensure_emulator_closed()
        original = read_snapshot(directory)
        if "main" not in original or (expected is not None and original["main"] != expected):
            raise UserError("存档已变化，请重新读取后再保存。")
        work = Path(work)
        source = work / "main"
        output = work / "result"
        source.write_bytes(original["main"])
        edition_matches(helper("inspect", source), game)
        if prepare is not None:
            operation = prepare()
        backup = write_backup(original, backup_dir, game)
        try:
            restoration = operation(work, source, output)
            if restoration is None:
                edition_matches(helper("inspect", output), game)
                content = read_bounded(output)
            ensure_emulator_closed()
            if read_snapshot(directory) != original:
                raise UserError("存档目录在操作期间发生变化，请重新读取。")
            if restoration is not None:
                commit_restore(directory, original, restoration)
            else:
                replace_bytes(directory / "main", content)
        except Exception as error:
            raise UserError(f"{error}\n已生成备份：{backup}") from error
    return backup
