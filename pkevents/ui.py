"""Tkinter interface for the portable Windows app."""

from bisect import bisect_right
from concurrent.futures import CancelledError, ThreadPoolExecutor
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, replace
from datetime import datetime
import os
from pathlib import Path
from queue import Empty, Queue
import sys
from threading import Condition, Event, Thread
import tkinter as tk
from tkinter import filedialog, font as tkfont, messagebox, simpledialog, ttk

from . import APP_NAME, activities, calendar, distribution, storage
from .helper_session import HelperUnavailable
from .storage import DATA, GAMES, UserError


POCKETS = {
    "Medicine": "药品", "Balls": "精灵球", "BattleItems": "战斗道具", "Berries": "树果",
    "Items": "道具", "TMHMs": "招式学习器", "Treasure": "宝物", "Ingredients": "食材",
    "KeyItems": "重要物品", "Candy": "材料",
}
ALL_POCKETS = "全部口袋"
ACCENT_BLUE = "#275c73"
SELECT_SAVE_DIRECTORY = "请选择存档目录。"


@dataclass(frozen=True)
class ActivityViewPosition:
    top: calendar.Period
    selected: str | None
    at_bottom: bool


def item_limits(item, *, editing=False):
    if item["addOnly"]:
        return 1, 1
    return 0 if editing else 1, item["max"]


def item_quantity_range(item, *, editing=False):
    if not (item["editable"] or item["addOnly"]):
        return "—"
    minimum, maximum = item_limits(item, editing=editing)
    return str(minimum) if minimum == maximum else f"{minimum}–{maximum}"


def table(parent, columns, height=9, *, on_scroll=None):
    body = ttk.Frame(parent)
    body.columnconfigure(0, weight=1)
    body.rowconfigure(0, weight=1)
    view = ttk.Treeview(body, columns=[key for key, *_ in columns], show="headings",
                        height=height, selectmode="browse")
    for key, label, width, stretch in columns:
        view.heading(key, text=label)
        view.column(key, width=width, minwidth=min(width, 70), stretch=stretch)
    bar = ttk.Scrollbar(body, orient="vertical", command=view.yview)

    def update_scrollbar(first, last):
        bar.set(first, last)
        if on_scroll is not None:
            on_scroll()

    view.configure(yscrollcommand=update_scrollbar)
    if on_scroll is not None:
        view.configure(xscrollcommand=lambda *_: on_scroll())
    view.grid(row=0, column=0, sticky="nsew")
    bar.grid(row=0, column=1, sticky="ns")
    return body, view


def item_at_click(event, items):
    view = event.widget
    if view.identify_region(event.x, event.y) != "cell":
        return None
    row = view.identify_row(event.y)
    return items.get(int(row)) if row else None


def enable(widget, enabled):
    widget.state(["!disabled"] if enabled else ["disabled"])


def directory_text(value):
    text = value.strip() if isinstance(value, str) else ""
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        return text[1:-1]
    return text


def event_refresh_label(checking, busy):
    if checking:
        return "…"
    return "—" if busy else "刷新"


def feedback_label(parent, variable, *, hint=None, optional=False, right=False):
    anchor = "e" if right else "w"
    label = ttk.Label(parent, style="Muted.TLabel", width=1, anchor=anchor, justify="right" if right else "left")
    parent.bind("<Configure>", lambda event: label.configure(wraplength=max(1, event.width)), add="+")

    def display(*_):
        message = variable.get()
        if not message and hint is not None:
            message = hint.get()
        label.configure(text=message)
        if message or not optional:
            if not label.winfo_manager():
                label.pack(fill="x")
        elif label.winfo_manager():
            label.pack_forget()

    variable.trace_add("write", display)
    if hint is not None:
        hint.trace_add("write", display)
    display()


class ActivitySummary(ttk.Label):
    def __init__(self, parent, *, single_line=False):
        self.text_font = tkfont.Font(root=parent, font=("Segoe UI", 10))
        super().__init__(parent, width=1, padding=0, anchor="w", justify="left", font=self.text_font)
        self.summary = ""
        self.single_line = single_line
        self.bind("<Configure>", self.render)

    def set_summary(self, summary):
        if self.summary != summary:
            self.summary = summary
            self.render()

    def render(self, _=None):
        width = self.winfo_width() - 2
        measure = self.text_font.measure
        ellipsis_width = measure("…")
        text = self.summary
        if width < ellipsis_width:
            text = ""
        elif measure(text) > width:
            def fitting_prefix(value, available):
                return bisect_right(range(len(value) + 1), available, key=lambda end: measure(value[:end])) - 1

            first_line, last_line = "", text
            if not self.single_line:
                end = fitting_prefix(text, width)
                separator = max(text.rfind("；", 0, end), text.rfind("、", 0, end))
                if separator >= end * 0.75:
                    end = separator + 1
                first_line, last_line = text[:end] + "\n", text[end:]
            if measure(last_line) > width:
                last_line = last_line[:fitting_prefix(last_line, width - ellipsis_width)] + "…"
            text = first_line + last_line
        if self.cget("text") != text:
            self.configure(text=text)


def button_groups(parent, row, *, pady=0, columnspan=1):
    area = ttk.Frame(parent)
    area.grid(row=row, column=0, columnspan=columnspan, sticky="ew", pady=pady)
    area.columnconfigure((0, 1), weight=1)
    left, right = ttk.Frame(area), ttk.Frame(area)
    left.grid(row=0, column=0, sticky="new", padx=(0, 8))
    right.grid(row=0, column=1, sticky="new", padx=(8, 0))
    return left, right


def packaged_product_version():
    if not storage.PACKAGED or os.name != "nt":
        return ""

    try:
        version = ctypes.WinDLL("version")
    except OSError:
        return ""

    get_size = version.GetFileVersionInfoSizeW
    get_size.argtypes = (wintypes.LPCWSTR, wintypes.LPDWORD)
    get_size.restype = wintypes.DWORD
    get_info = version.GetFileVersionInfoW
    get_info.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID)
    get_info.restype = wintypes.BOOL
    query = version.VerQueryValueW
    query.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR, ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.UINT))
    query.restype = wintypes.BOOL

    size = get_size(sys.executable, None)
    if not size:
        return ""
    resource = ctypes.create_string_buffer(size)
    if not get_info(sys.executable, 0, size, resource):
        return ""

    value = wintypes.LPVOID()
    length = wintypes.UINT()
    # The Windows packager writes this string table into the executable.
    if not query(resource, r"\StringFileInfo\040904B0\ProductVersion", ctypes.byref(value), ctypes.byref(length)):
        return ""
    if not value or not length.value:
        return ""
    return ctypes.wstring_at(value, length.value).rstrip("\0").strip()


def dismiss_windows_dialogs(root):
    if os.name != "nt":
        return

    user32 = ctypes.WinDLL("user32")
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    for name, arguments, result in (
        ("GetAncestor", (wintypes.HWND, wintypes.UINT), wintypes.HWND),
        ("GetWindowThreadProcessId", (wintypes.HWND, wintypes.LPDWORD), wintypes.DWORD),
        ("GetClassNameW", (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int), ctypes.c_int),
        ("GetDlgItem", (wintypes.HWND, ctypes.c_int), wintypes.HWND),
        ("PostMessageW", (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM), wintypes.BOOL),
        ("EnumThreadWindows", (wintypes.DWORD, callback, wintypes.LPARAM), wintypes.BOOL),
    ):
        function = getattr(user32, name)
        function.argtypes = arguments
        function.restype = result

    root_owner = 3  # GA_ROOTOWNER
    owner = user32.GetAncestor(root.winfo_id(), root_owner)
    thread = user32.GetWindowThreadProcessId(owner, None)

    @callback
    def dismiss(window, _):
        if window != owner and user32.GetAncestor(window, root_owner) == owner:
            name = ctypes.create_unicode_buffer(32)
            user32.GetClassNameW(window, name, len(name))
            if name.value == "#32770":
                no = user32.GetDlgItem(window, 7)  # IDNO
                if no:
                    # Yes/No dialogs ignore WM_CLOSE. Choose the negative answer.
                    user32.PostMessageW(window, 0x0111, 7, no)  # WM_COMMAND
                else:
                    user32.PostMessageW(window, 0x0010, 0, 0)  # WM_CLOSE
        return True

    user32.EnumThreadWindows(thread, dismiss, 0)


class Application:
    def __init__(self, root):
        self.root = root
        self.settings_file = DATA / "settings.json"
        settings = storage.read_json(self.settings_file, {})
        self.settings = settings if isinstance(settings, dict) else {}
        self.events, self.last_refresh = calendar.cached()
        self.cached_packages = {}
        self.cache_paths = set(distribution.CACHE.glob("*.zip"))
        self.invalid_caches = set()
        self.scan_condition = Condition()
        self.scan_queue = {}
        self.scan_inflight = set()
        self.scan_pool = ThreadPoolExecutor(max_workers=2)
        self.editor = storage.editor_session()
        self.pending_check = None
        self.refreshing = False
        self.replies = Queue()
        self.pool = ThreadPoolExecutor(max_workers=3)
        self.closing = Event()
        self.shutdown_complete = Event()
        self.background_jobs = set()
        self.pages = {}
        self.style()

        version = packaged_product_version()
        root.title(f"{APP_NAME} · {version}" if version else APP_NAME)
        root.geometry("1010x735")
        root.minsize(780, 670)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)
        self.games = ttk.Notebook(root)
        self.games.grid(row=0, column=0, sticky="nsew", padx=12, pady=10)
        for game, label in GAMES.items():
            page = GamePage(self.games, self, game)
            self.pages[game] = page
            self.games.add(page.frame, text=label)
        self.games.bind("<<NotebookTabChanged>>", self.game_changed)
        root.after(50, self.poll)
        root.after_idle(self.start)

    def style(self):
        style = ttk.Style(self.root)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure(".", font=("Segoe UI", 10))
        style.configure("Section.TLabel", font=("Segoe UI Semibold", 11), foreground="#213247")
        style.configure("Muted.TLabel", foreground="#52647a")
        style.configure("TNotebook.Tab", padding=(16, 7))
        style.configure("Treeview", rowheight=29, fieldbackground="#ffffff")
        style.configure("Treeview.Heading", padding=(8, 6))
        style.configure("TButton", padding=(12, 6), width=0)
        style.configure("Accent.TButton", background=ACCENT_BLUE, foreground="white", width=-11)
        style.map("Accent.TButton", background=[("disabled", "#e1e6eb"), ("active", "#17465d")],
                  foreground=[("disabled", "#647382"), ("!disabled", "white")])
        style.configure("ActivityRefresh.TLabel", font=("Segoe UI", 10, "underline"))

    def start(self):
        if self.closing.is_set():
            return
        for _ in range(2):
            self.scan_pool.submit(self.scan_cache)
        for page in self.pages.values():
            if page.save_path.get():
                page.load_save(automatic=True)
        self.refresh()
        self.validate_next_cache()

    def run(self, function, success, failure, *, finish_on_exit=False, automatic=False):
        if self.closing.is_set():
            return None

        def worker():
            try:
                stopping = None if finish_on_exit else self.closing
                with (activities.cancel_requests_when(stopping),
                      storage.use_editor(self.editor, background=automatic, stopping=stopping)):
                    value = function()
            except Exception as error:
                self.replies.put((failure, error))
            else:
                self.replies.put((success, value))
        future = self.pool.submit(worker)
        if not finish_on_exit:
            self.background_jobs = {job for job in self.background_jobs if not job.done()}
            self.background_jobs.add(future)
        return future

    def active_game(self):
        selected = self.games.select()
        return next((page for page in self.pages.values() if str(page.frame) == selected), None)

    def game_changed(self, _):
        if self.closing.is_set():
            return
        page = self.active_game()
        if page:
            page.activity_tab_changed()

    def cancel_pending_check(self, keep=None):
        pending = self.pending_check
        if pending and pending[:2] != keep:
            page, key, future = pending
            self.pending_check = None
            if future.cancel():
                page.cancel_check(key)

    def check_package(self, page, event, key, *, force_refresh=False):
        def load():
            package = distribution.resolve(event, page.game, key[1], force_refresh=force_refresh,
                                           publish_preview=publish)
            if force_refresh and not package.ready:
                previous = distribution.resolve(event, page.game, key[1], online=False)
                if previous.ready:
                    return previous
            return package

        def done(package):
            if self.pending_check and self.pending_check[:2] == (page, key):
                self.pending_check = None
            page.accept_package(event, key, package)
            self.validate_next_cache()

        def publish(summary):
            self.replies.put((lambda value: page.accept_preview(key, value), summary))

        def failed(error):
            if not isinstance(error, HelperUnavailable):
                done(distribution.Distribution("暂不可用"))
                return
            if self.pending_check and self.pending_check[:2] == (page, key):
                self.pending_check = None
            page.cancel_check(key)
            page.present_selection()

        future = self.run(load, done, failed)
        if not force_refresh:
            self.pending_check = page, key, future

    def unchecked_cache(self, page, event, key):
        path = distribution.cache_path(event, page.game, key[1])
        return path in self.cache_paths and path not in self.cached_packages and path not in self.invalid_caches

    def validate_next_cache(self):
        if self.closing.is_set():
            return
        active = self.active_game()
        with self.scan_condition:
            self.scan_queue.clear()
            if self.editor.paused:
                return
            for page in sorted(self.pages.values(), key=lambda item: item is not active):
                selected = page.selected_event()
                kind = page.kind.get()
                events = sorted(reversed(self.events), key=lambda event: (event != selected, event.kind != kind))
                for event in events:
                    key = page.package_key(event)
                    token = page, key
                    if (token not in self.scan_inflight and key not in page.checking_packages
                            and self.unchecked_cache(page, event, key)):
                        self.scan_queue[token] = event
            self.scan_condition.notify_all()

    def claim_activity_check(self, page, key):
        with self.scan_condition:
            token = page, key
            if key in page.checking_packages or token in self.scan_inflight:
                return False
            self.scan_queue.pop(token, None)
            page.checking_packages.add(key)
            return True

    def scan_cache(self):
        with (activities.cancel_requests_when(self.closing),
              storage.use_editor(self.editor, background=True, stopping=self.closing)):
            while True:
                with self.scan_condition:
                    self.scan_condition.wait_for(lambda: self.closing.is_set() or self.scan_queue)
                    if self.closing.is_set():
                        return
                    token = next(iter(self.scan_queue))
                    event = self.scan_queue.pop(token)
                    self.scan_inflight.add(token)
                page, key = token
                self.replies.put((self.cache_check_started, token))
                try:
                    package = distribution.resolve(event, page.game, key[1], online=False)
                    failure = None
                except CancelledError:
                    return
                except Exception as error:
                    package, failure = None, error
                    if isinstance(error, HelperUnavailable):
                        with self.scan_condition:
                            if self.editor.paused:
                                self.scan_queue.clear()
                self.replies.put((self.cache_check_finished, (page, event, key, package, failure)))

    def cache_check_started(self, token):
        page, key = token
        page.checking_packages.add(key)
        page.update_event_row(key)
        event = page.selected_event()
        if event and page.package_key(event) == key:
            page.present_selection()

    def cache_check_finished(self, result):
        page, event, key, package, failure = result
        with self.scan_condition:
            self.scan_inflight.discard((page, key))
        if package and package.ready:
            page.accept_package(event, key, package)
            return
        if failure is None:
            self.invalid_caches.add(distribution.cache_path(event, page.game, key[1]))
        page.cancel_check(key)
        selected = page.selected_event()
        if selected and page.package_key(selected) == key and page.activity_visible():
            if failure is None:
                page.select_event()
            else:
                page.present_selection()

    def poll(self):
        while not self.closing.is_set():
            try:
                callback, value = self.replies.get_nowait()
            except Empty:
                break
            callback(value)
        if self.shutdown_complete.is_set():
            self.root.destroy()
            return
        self.root.after(50, self.poll)

    def refresh(self, *, retry=False):
        if self.refreshing or self.closing.is_set():
            return
        self.refreshing = True
        for page in self.pages.values():
            page.catalog_state("刷新中…")
        current = self.active_game()
        if retry and current:
            current.retry_failed_check()

        def done(result):
            self.cache_paths = set(distribution.CACHE.glob("*.zip"))
            self.cached_packages = {path: package for path, package in self.cached_packages.items()
                                    if path in self.cache_paths}
            self.events, self.last_refresh = result.periods, result.updated
            if not result.failures:
                finish("刷新成功")
                return
            outcome = "部分页面刷新失败" if result.any_page_updated else "刷新失败"
            failures = "\n".join(f"{page}：{reason}" for page, reason in result.failures.items())
            finish(outcome, failures)

        def failed(error):
            finish("刷新失败", str(error) or type(error).__name__)

        def finish(outcome, details=""):
            completed = datetime.now().strftime("%m-%d %H:%M")
            message = f"{outcome} {completed}。"
            if details:
                last_full = self.last_refresh or "暂无"
                details = f"{details}\n\n上次完整刷新时间：{last_full}"
            self.refreshing = False
            for page in self.pages.values():
                page.render_activities()
                page.catalog_state(message, details)
            self.validate_next_cache()

        self.run(lambda: calendar.refresh(activities.request), done, failed)

    def remember(self, game, paths):
        if self.closing.is_set():
            return
        if self.settings.get(game) == paths:
            return
        updated = {**self.settings, game: paths}
        page = self.pages[game]
        try:
            storage.write_json(self.settings_file, updated)
        except OSError as error:
            messagebox.showerror("无法保存目录设置", str(error), parent=page.frame)
        else:
            self.settings = updated

    def close(self):
        if self.closing.is_set():
            return
        self.closing.set()
        self.close_dialogs()
        for widget in self.root.grid_slaves():
            widget.grid_remove()
        notice = ttk.Label(self.root, text="正在退出", style="Section.TLabel")
        notice.place(relx=0.5, rely=0.5, anchor="center")
        self.root.focus_set()
        for job in self.background_jobs:
            job.cancel()
        with self.scan_condition:
            self.scan_queue.clear()
            self.scan_condition.notify_all()

        def finish():
            try:
                self.scan_pool.shutdown(wait=True, cancel_futures=True)
                self.pool.shutdown(wait=True)
                activities.FILE_DOWNLOADS.shutdown(wait=True, cancel_futures=True)
                self.editor.close()
            finally:
                self.shutdown_complete.set()

        Thread(target=finish, name="PKEvents shutdown").start()

    def close_dialogs(self):
        dismiss_windows_dialogs(self.root)
        widgets = self.root.winfo_children()
        while widgets:
            widget = widgets.pop()
            if isinstance(widget, tk.Toplevel):
                widget.destroy()
            else:
                widgets.extend(widget.winfo_children())


class GamePage:
    def __init__(self, parent, app, game):
        self.app = app
        self.game = game
        self.frame = ttk.Frame(parent, padding=8)
        self.frame.columnconfigure(0, weight=1)
        self.frame.rowconfigure(1, weight=1)
        saved = app.settings.get(game, {})
        if not isinstance(saved, dict):
            saved = {}
        self.configured_save = directory_text(saved.get("save", ""))
        self.save_path = tk.StringVar(value=self.configured_save)
        self.backup_path = tk.StringVar(value=directory_text(saved.get("backup", "")))
        self.save_info = tk.StringVar()
        self.save_info_path = None
        self.zip_status = tk.StringVar()
        self.zip_hint = tk.StringVar()
        self.zip_paths = None
        self.activity_status = tk.StringVar()
        self.activity_hint = tk.StringVar()
        self.clear_status = tk.StringVar()
        self.bag_status = tk.StringVar()
        self.bag_hint = tk.StringVar()
        self.kind = tk.StringVar(value="raid")
        self.catalog_details = ""
        self.search = tk.StringVar()
        self.pocket = tk.StringVar(value=ALL_POCKETS)
        self.snapshot = None
        self.inventory = {}
        self.inventory_ready = False
        self.edits = {}
        self.event_rows = {}
        self.activity_positions = {}
        self.displayed_kind = self.kind.get()
        self.refresh_pointer = None
        self.refresh_links = {}
        self.refresh_link_update = None
        self.packages = {}
        self.previews = {}
        self.checking_packages = set()
        self.busy = False

        self.paths()
        self.tabs = ttk.Notebook(self.frame)
        self.tabs.grid(row=1, column=0, sticky="nsew", pady=(8, 0))
        self.activity_page = ttk.Frame(self.tabs, padding=8)
        self.bag_page = ttk.Frame(self.tabs, padding=8)
        self.tabs.add(self.activity_page, text="活动")
        self.tabs.add(self.bag_page, text="背包")
        self.tabs.bind("<<NotebookTabChanged>>", self.activity_tab_changed)
        self.activity_area()
        self.bag_area()
        self.render_activities()
        self.catalog_state(f"最近刷新 {self.app.last_refresh[5:]}。" if self.app.last_refresh else "等待刷新")
        self.update_buttons()

    def paths(self):
        box = ttk.LabelFrame(self.frame, text=" 存档与备份 ", padding=(10, 5))
        box.grid(row=0, column=0, sticky="ew")
        box.columnconfigure(1, weight=1)
        self.browse_buttons = []
        self.path_entries = []
        for row, (label, variable) in enumerate((("存档目录", self.save_path), ("备份目录", self.backup_path))):
            ttk.Label(box, text=label).grid(row=row, column=0, sticky="w", padx=(0, 10))
            entry = ttk.Entry(box, textvariable=variable)
            entry.grid(row=row, column=1, sticky="ew", pady=1)
            self.path_entries.append(entry)
            action = self.load_save if row == 0 else self.remember
            entry.bind("<Return>", lambda _, action=action: action())
            entry.bind("<FocusIn>", lambda _: self.refresh_zip_directories())
            if row == 1:
                entry.bind("<FocusOut>", lambda _: self.remember())
            button = ttk.Button(box, text="浏览…", command=lambda row=row: self.browse(row))
            button.grid(row=row, column=2, padx=(8, 0), sticky="ew")
            self.browse_buttons.append(button)
        zip_group, read_group = button_groups(box, row=2, pady=(4, 0), columnspan=3)
        zip_buttons = ttk.Frame(zip_group)
        zip_buttons.pack(anchor="w")
        self.export_button = ttk.Button(zip_buttons, text="导出存档 ZIP…", command=self.export)
        self.restore_button = ttk.Button(zip_buttons, text="从存档 ZIP 恢复…", command=self.restore)
        self.export_button.pack(side="left", padx=(0, 6))
        self.restore_button.pack(side="left")
        feedback_label(zip_group, self.zip_status, hint=self.zip_hint, optional=True)

        self.reload_button = ttk.Button(read_group, text="读取存档", style="Accent.TButton", command=self.load_save)
        self.reload_button.pack(anchor="e")
        read_status = tk.StringVar()
        feedback_label(read_group, read_status, right=True)

        def display_result(*_):
            message = self.save_info.get()
            value = self.save_path.get().strip()
            if not value:
                message = SELECT_SAVE_DIRECTORY
            elif value != self.save_info_path and not self.save_directory_matches(self.save_info_path):
                message = "请读取存档。"
            read_status.set(message)

        def path_changed(variable):
            value = variable.get().strip()
            unquoted = directory_text(value)
            if unquoted != value:
                variable.set(unquoted)
            self.zip_status.set("")
            self.activity_status.set("")
            self.clear_status.set("")
            self.bag_status.set("")
            display_result()
            self.refresh_zip_directories()

        self.save_info.trace_add("write", display_result)
        display_result()
        self.save_path.trace_add("write", lambda *_: path_changed(self.save_path))
        self.backup_path.trace_add("write", lambda *_: path_changed(self.backup_path))
        self.refresh_zip_directories()

    def activity_area(self):
        page = self.activity_page
        page.columnconfigure(0, weight=1)
        page.rowconfigure(1, weight=1)
        bar = ttk.Frame(page)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        bar.columnconfigure(0, weight=1)
        kinds = ttk.Frame(bar)
        kinds.grid(row=0, column=0, sticky="w")
        for kind, label in activities.TYPE_LABELS.items():
            ttk.Radiobutton(kinds, text=label, value=kind, variable=self.kind,
                            command=self.change_kind).pack(side="left", padx=(0, 12))
        calendar_actions = ttk.Frame(bar)
        calendar_actions.grid(row=0, column=1, sticky="e", padx=(12, 0))
        self.refresh_button = ttk.Button(calendar_actions, text="刷新日历",
                                         command=lambda: self.app.refresh(retry=True))
        self.refresh_button.pack(side="right")
        self.calendar_details_button = ttk.Button(calendar_actions, text="详情", command=self.show_calendar_details)

        self.saved_activity_view = ActivitySummary(bar)
        self.saved_activity_view.grid(row=1, column=0, sticky="new")
        status_font = self.saved_activity_view.text_font
        status_width = max(status_font.measure(f"{outcome} 88-88 88:88。")
                           for outcome in ("最近刷新", "刷新成功", "部分页面刷新失败", "刷新失败"))
        actions_width = self.refresh_button.winfo_reqwidth() + self.calendar_details_button.winfo_reqwidth() + 6
        bar.columnconfigure(1, minsize=max(status_width + 4, actions_width) + 12)
        self.calendar_status = ttk.Label(bar, style="Muted.TLabel", font=status_font, anchor="e")
        self.calendar_status.grid(row=1, column=1, sticky="new", padx=(12, 0))
        content = ttk.Frame(page)
        content.grid(row=1, column=0, sticky="nsew")
        content.columnconfigure(0, weight=1)
        content.rowconfigure(0, weight=1)
        body, self.event_list = table(content, (
            ("name", "活动名称", 360, True), ("dates", "起止日期", 182, False),
            ("provider", "配信提供方", 115, False), ("status", "状态", 110, False),
            ("refresh", "操作", 70, False),
        ), on_scroll=self.schedule_refresh_links)
        self.event_list.column("refresh", anchor="center")
        self.event_list.bind("<<TreeviewSelect>>", self.activity_selection_changed)
        self.event_list.bind("<Button-1>", self.click_event_action)
        self.event_list.bind("<F5>", lambda _: self.refresh_event(self.selected_event()))
        self.event_list.bind("<Motion>", self.hover_activity)
        self.event_list.bind("<Leave>", lambda _: self.hover_activity(None))
        for sequence in ("<Map>", "<Configure>", "<B1-Motion>", "<ButtonRelease-1>", "<FocusIn>", "<FocusOut>"):
            self.event_list.bind(sequence, self.schedule_refresh_links, add="+")
        self.event_list.bind("<Destroy>", self.cancel_refresh_links, add="+")
        body.grid(row=0, column=0, sticky="nsew")
        self.details_view = ActivitySummary(content, single_line=True)
        self.details_view.grid(row=1, column=0, sticky="ew", pady=(6, 4))
        clear_group, apply_group = button_groups(page, row=2)
        self.clear_button = ttk.Button(clear_group, command=self.clear_event)
        self.clear_button.pack(anchor="w")
        feedback_label(clear_group, self.clear_status, optional=True)
        self.apply_button = ttk.Button(apply_group, text="备份并保存", style="Accent.TButton", command=self.apply_event)
        self.apply_button.pack(anchor="e")
        feedback_label(apply_group, self.activity_status, hint=self.activity_hint, right=True)

    def bag_area(self):
        page = self.bag_page
        page.columnconfigure(0, weight=1)
        page.rowconfigure(1, weight=1)
        bar = ttk.Frame(page)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        bar.columnconfigure(4, weight=1)
        ttk.Label(bar, text="口袋").grid(row=0, column=0, padx=(0, 6))
        pockets = ttk.Combobox(bar, state="readonly", width=12, textvariable=self.pocket,
                               values=(ALL_POCKETS, *POCKETS.values()))
        pockets.grid(row=0, column=1, padx=(0, 12))
        pockets.bind("<<ComboboxSelected>>", lambda _: self.render_bag())
        ttk.Label(bar, text="搜索").grid(row=0, column=2, padx=(0, 6))
        ttk.Entry(bar, textvariable=self.search, width=22).grid(row=0, column=3, sticky="w", padx=(0, 12))
        self.add_button = ttk.Button(bar, text="添加物品…", command=self.add_item)
        self.add_button.grid(row=0, column=5, padx=(0, 6))
        self.change_button = ttk.Button(bar, text="修改数量…", command=self.edit_item)
        self.change_button.grid(row=0, column=6)
        body, self.bag_list = table(page, (
            ("name", "物品", 230, True), ("pocket", "口袋", 105, False),
            ("count", "当前数量", 86, False), ("range", "数量范围", 96, False), ("draft", "待保存", 84, False),
        ))
        self.bag_list.tag_configure("edited", background="#eef5fa")
        body.grid(row=1, column=0, sticky="nsew")
        self.bag_list.bind("<<TreeviewSelect>>", lambda _: self.update_buttons())
        self.bag_list.bind("<Double-1>", self.edit_item)
        self.search.trace_add("write", lambda *_: self.render_bag())
        undo_group, save_group = button_groups(page, row=2, pady=(8, 0))
        undo = ttk.Frame(undo_group)
        undo.pack(anchor="w")
        self.undo_button = ttk.Button(undo, text="撤销此项", command=self.undo_item)
        self.revert_button = ttk.Button(undo, text="撤销全部", command=self.discard)
        for button in (self.undo_button, self.revert_button):
            button.pack(side="left", padx=(0, 6))
        self.draft_count = tk.StringVar()
        feedback_label(undo_group, self.draft_count)
        self.bag_save = ttk.Button(save_group, text="备份并保存", style="Accent.TButton", command=self.save_bag)
        self.bag_save.pack(anchor="e")
        feedback_label(save_group, self.bag_status, hint=self.bag_hint, optional=True, right=True)

    def save_requirement(self):
        if not self.save_path.get().strip():
            return SELECT_SAVE_DIRECTORY
        if self.snapshot is not None and self.save_directory_matches(self.snapshot.directory):
            return ""
        return "请读取当前所选存档。"

    def save_directory_matches(self, directory):
        value = self.save_path.get().strip()
        if not value or not isinstance(directory, Path):
            return False
        try:
            return Path(value).resolve() == directory
        except (OSError, ValueError):
            return False

    def controls_ready(self):
        return not self.app.closing.is_set() and not self.busy and not self.save_requirement()

    def backup_ready(self):
        return self.controls_ready() and bool(self.backup_path.get().strip())

    def update_buttons(self):
        if not hasattr(self, "bag_save"):
            return
        requirement = self.save_requirement()
        if requirement:
            current_activity = "未读取"
        else:
            kind = self.kind.get()
            encounters = (self.snapshot.activities or {}).get(kind)
            current_activity = "无法识别" if encounters is None else distribution.display_summary(kind, encounters) or "无活动"
        self.saved_activity_view.set_summary(f"当前存档：{current_activity}")
        idle = not self.app.closing.is_set() and not self.busy
        ready = idle and not requirement
        has_backup = bool(self.backup_path.get().strip())
        writable = ready and has_backup
        event = self.selected_event()
        for widget in (*self.browse_buttons, *self.path_entries):
            enable(widget, idle)
        enable(self.reload_button, idle and bool(self.save_path.get().strip()))
        zip_ready = idle and self.zip_paths is not None
        enable(self.export_button, zip_ready)
        enable(self.restore_button, zip_ready)
        package = self.package_for(event) if event else None
        checking = event and self.package_key(event) in self.checking_packages
        event_ready = bool(package and package.ready and not checking)
        enable(self.apply_button, writable and event_ready)
        self.clear_button.configure(text=f"清除{activities.TYPE_LABELS[self.kind.get()]}活动")
        enable(self.clear_button, writable)
        selected = self.selected_item()
        editable = bool(ready and selected and selected["editable"])
        pending = bool(selected and selected["id"] in self.edits)
        enable(self.add_button, ready and self.inventory_ready)
        enable(self.change_button, editable)
        enable(self.undo_button, ready and pending)
        enable(self.bag_save, writable and bool(self.edits))
        enable(self.revert_button, not self.busy and bool(self.edits))
        self.draft_count.set(f"{len(self.edits)} 项待保存")

        if not requirement and not has_backup:
            requirement = "请选择备份目录。"
        activity_hint = requirement
        if not activity_hint and not event_ready:
            if not event:
                activity_hint = "请选择活动。"
            elif checking:
                activity_hint = "正在检查配信…"
            elif package and not package.ready:
                activity_hint = "配信不可用，请刷新。"
            else:
                activity_hint = "等待检查配信。"
        bag_hint = requirement
        if not bag_hint and not self.inventory_ready:
            bag_hint = "背包暂不可用，请重新读取存档。"
        if self.activity_hint.get() != activity_hint:
            self.activity_hint.set(activity_hint)
        if self.bag_hint.get() != bag_hint:
            self.bag_hint.set(bag_hint)

    def catalog_state(self, message, details=""):
        self.calendar_status.configure(text=message)
        self.catalog_details = details
        if details:
            self.calendar_details_button.pack(side="right", padx=(0, 6))
        else:
            self.calendar_details_button.pack_forget()
        enable(self.refresh_button, not self.app.refreshing)

    def show_calendar_details(self):
        if self.catalog_details:
            messagebox.showinfo("日历刷新详情", self.catalog_details, parent=self.frame)

    def browse(self, row):
        if self.busy or self.app.closing.is_set():
            return
        variable = self.save_path if row == 0 else self.backup_path
        choice = filedialog.askdirectory(parent=self.frame, initialdir=variable.get() or None)
        if self.app.closing.is_set() or not choice:
            return
        if row == 0:
            variable.set(choice)
            self.load_save()
        else:
            variable.set(choice)
            self.remember()

    def remember(self):
        self.app.remember(self.game, {"save": self.configured_save, "backup": self.backup_path.get().strip()})

    def set_save_busy(self, busy):
        self.busy = busy
        for event in self.event_rows.values():
            checking = self.package_key(event) in self.checking_packages
            self.event_list.set(event.key, "refresh", event_refresh_label(checking, busy))
        self.update_refresh_cursor()
        self.schedule_refresh_links()

    def work(self, caption, operation, success, failure=None, *, feedback, error_title, error_message,
             finish_on_exit=False, automatic=False):
        if self.busy or self.app.closing.is_set():
            return
        self.set_save_busy(True)
        feedback.set(caption)
        self.update_buttons()

        def done(result):
            self.set_save_busy(False)
            success(result)
            self.update_buttons()
            self.app.validate_next_cache()

        def failed(error):
            self.set_save_busy(False)
            feedback.set(error_message)
            if failure:
                failure(error)
            if not (automatic and isinstance(error, HelperUnavailable)):
                messagebox.showerror(error_title, str(error), parent=self.frame)
            self.update_buttons()
            self.app.validate_next_cache()

        self.app.run(operation, done, failed, finish_on_exit=finish_on_exit, automatic=automatic)

    def load_save(self, *, automatic=False):
        value = self.save_path.get().strip()
        if not value or self.busy or self.app.closing.is_set():
            return
        self.snapshot = None
        self.inventory.clear()
        self.inventory_ready = False
        self.edits.clear()
        self.bag_status.set("")
        self.activity_status.set("")
        self.clear_status.set("")
        self.render_bag()
        self.save_info_path = value

        def loaded(result):
            self.accept_read(result)
            if not automatic:
                inspection, _ = result
                self.configured_save = str(inspection.directory)
                self.remember()

        self.work("正在读取存档…", lambda: self.read_current(value), loaded,
                  feedback=self.save_info, error_title="无法读取存档", error_message="无法读取存档。",
                  automatic=automatic)

    def read_current(self, value):
        inspection = storage.inspect_save(value, self.game, include_activities=True)
        try:
            inventory = storage.read_inventory(inspection)
        except UserError:
            inventory = None
        return inspection, inventory

    def accept_read(self, result):
        inspection, inventory = result
        self.snapshot = inspection
        self.inventory = {row["id"]: row for row in inventory or []}
        self.inventory_ready = inventory is not None
        self.edits.clear()
        self.save_info_path = inspection.directory
        self.save_info.set("存档已读取。")
        self.render_bag()
        self.render_activities()
        self.select_event()

    def package_key(self, event):
        revision = self.snapshot.revision if self.snapshot else 2
        return event.key, revision

    def package_for(self, event):
        key = self.package_key(event)
        path = distribution.cache_path(event, self.game, key[1])
        return self.app.cached_packages.get(path) or self.packages.get(key)

    def event_values(self, event):
        key = self.package_key(event)
        package = self.package_for(event)
        checking = key in self.checking_packages
        if checking:
            provider = status = "正在检查"
        elif package:
            status = package.status
            provider = package.provider if package.ready else status
        else:
            provider = status = "待验证"
        return event.name, f"{event.start} 至 {event.end}", provider, status, event_refresh_label(checking, self.busy)

    def render_activities(self):
        view = self.event_list
        if self.event_rows:
            top, bottom = view.yview()
            rows = view.get_children()
            top_row = rows[min(round(top * len(rows)), len(rows) - 1)]
            selection = view.selection()
            self.activity_positions[self.displayed_kind] = ActivityViewPosition(
                self.event_rows[top_row], selection[0] if selection else None, bottom == 1.0,
            )

        kind = self.kind.get()
        position = self.activity_positions.get(kind)
        current = {}
        for event in self.app.events:
            if event.kind != kind:
                continue
            identity = event.key
            index = len(current)
            current[identity] = event
            if identity in self.event_rows:
                view.item(identity, values=self.event_values(event))
                if view.index(identity) != index:
                    view.move(identity, "", index)
            else:
                view.insert("", index, iid=identity, values=self.event_values(event))
        view.delete(*(self.event_rows.keys() - current.keys()))
        self.event_rows = current
        self.displayed_kind = kind
        if current:
            if position and position.selected in current and view.selection() != (position.selected,):
                view.selection_set(position.selected)
                view.focus(position.selected)
            if position is None or position.at_bottom:
                view.yview_moveto(1.0)
            else:
                anchor = position.top.key
                if anchor not in current:
                    anchor = next((event.key for event in current.values()
                                   if (event.start, event.end) >= (position.top.start, position.top.end)),
                                  next(reversed(current)))
                view.yview_moveto(view.index(anchor) / len(current))
        self.update_refresh_cursor()
        self.present_selection()

    def change_kind(self):
        self.render_activities()
        self.select_event()

    def activity_selection_changed(self, _):
        if not self.busy:
            self.activity_status.set("")
        self.select_event(recheck=True)

    def selected_event(self):
        selection = self.event_list.selection()
        return self.event_rows.get(selection[0]) if selection else None

    def select_event(self, *, recheck=False):
        if self.app.closing.is_set():
            return
        event = self.selected_event()
        if self.activity_visible():
            key = self.package_key(event) if event else None
            self.app.cancel_pending_check((self, key))
            package = self.package_for(event) if event else None
            needs_details = package is None or (package.ready and not package.summary)
            if event and (recheck or needs_details) and key not in self.checking_packages:
                if not recheck and self.app.unchecked_cache(self, event, key):
                    self.app.validate_next_cache()
                elif self.app.claim_activity_check(self, key):
                    self.app.check_package(self, event, key)
        self.present_selection()

    def refresh_cell_row(self, x, y):
        view = self.event_list
        if view.identify_region(x, y) == "cell" and view.column(view.identify_column(x), "id") == "refresh":
            return view.identify_row(y)
        return ""

    def hover_activity(self, event):
        self.refresh_pointer = (event.x, event.y) if event is not None else None
        self.update_refresh_cursor()

    def update_refresh_cursor(self):
        view = self.event_list
        row = self.refresh_cell_row(*self.refresh_pointer) if self.refresh_pointer else ""
        clickable = row and view.set(row, "refresh") == "刷新" and not self.app.closing.is_set()
        cursor = "hand2" if clickable else ""
        if view.cget("cursor") != cursor:
            view.configure(cursor=cursor)

    def schedule_refresh_links(self, _=None):
        if self.refresh_link_update is None:
            self.refresh_link_update = self.event_list.after_idle(self.render_refresh_links)

    def cancel_refresh_links(self, _):
        if self.refresh_link_update is not None:
            self.event_list.after_cancel(self.refresh_link_update)
            self.refresh_link_update = None

    def render_refresh_links(self):
        # Tk 8.6 can style a Treeview row, so place a label over each visible, enabled action cell.
        self.refresh_link_update = None
        view = self.event_list
        if not view.winfo_ismapped():
            return
        style = ttk.Style(view)
        selected = view.selection()
        selected_state = ("selected", "focus" if view.instate(["focus"]) else "!focus")
        normal_background = style.lookup("Treeview", "background")
        selected_background = style.lookup("Treeview", "background", selected_state)
        visible = set()
        if not self.busy and not self.app.closing.is_set():
            rows = view.get_children()
            first, last = (round(part * len(rows)) for part in view.yview())
            # yview counts full rows; bbox also reports the partially visible row below them.
            for row in rows[first:last + 1]:
                if view.set(row, "refresh") != "刷新":
                    continue
                bounds = view.bbox(row, "refresh")
                if not bounds:
                    continue
                x, y, width, height = bounds
                if x + width <= 0 or x >= view.winfo_width():
                    continue
                visible.add(row)
                link = self.refresh_links.get(row)
                if link is None:
                    link = ttk.Label(view, text="刷新", style="ActivityRefresh.TLabel", anchor="center", cursor="hand2")
                    link.bind("<Button-1>", self.click_event_action)
                    link.bind("<MouseWheel>", self.scroll_refresh_link)
                    self.refresh_links[row] = link
                is_selected = row in selected
                link.configure(background=selected_background if is_selected else normal_background,
                               foreground="#cceeff" if is_selected else ACCENT_BLUE)
                link.place(x=x, y=y, width=width, height=height)
        for row in self.refresh_links.keys() - visible:
            self.refresh_links.pop(row).destroy()
        self.update_refresh_cursor()

    def scroll_refresh_link(self, event):
        self.event_list.event_generate("<MouseWheel>", delta=event.delta, state=event.state)
        return "break"

    def click_event_action(self, click):
        view = self.event_list
        x, y = click.x_root - view.winfo_rootx(), click.y_root - view.winfo_rooty()
        row = self.refresh_cell_row(x, y)
        if row:
            return self.refresh_event(self.event_rows.get(row))
        if view.identify_region(x, y) == "cell":
            row = view.identify_row(y)
            if row and view.selection() == (row,):
                self.select_event(recheck=True)

    def refresh_event(self, event):
        if event and not self.busy and not self.app.closing.is_set():
            key = self.package_key(event)
            if self.app.claim_activity_check(self, key):
                self.event_list.selection_set(event.key)
                self.event_list.focus(event.key)
                self.event_list.focus_set()
                self.app.cancel_pending_check((self, key))
                self.present_selection()
                self.app.check_package(self, event, key, force_refresh=True)
        return "break"

    def activity_visible(self):
        return self.app.active_game() is self and self.tabs.select() == str(self.activity_page)

    def activity_tab_changed(self, _=None):
        if self.app.active_game() is self:
            if self.activity_visible():
                self.select_event(recheck=True)
            else:
                self.app.cancel_pending_check()
            self.app.validate_next_cache()

    def retry_failed_check(self):
        event = self.selected_event()
        if self.activity_visible() and event:
            key = self.package_key(event)
            package = self.package_for(event)
            if package and not package.ready:
                self.packages.pop(key, None)
                self.select_event()

    def present_selection(self):
        event = self.selected_event()
        summary = ""
        if event:
            key = self.package_key(event)
            package = self.package_for(event)
            if package and package.ready:
                summary = package.summary
            elif key in self.checking_packages:
                summary = self.previews.get(key, "")
            self.event_list.item(event.key, values=self.event_values(event))
        self.details_view.set_summary(f"所选活动：{summary}" if summary else "")
        self.update_refresh_cursor()
        self.schedule_refresh_links()
        self.update_buttons()

    def cancel_check(self, key):
        self.checking_packages.discard(key)
        self.previews.pop(key, None)
        self.update_event_row(key)

    def update_event_row(self, key):
        row = self.event_rows.get(key[0])
        if row and self.package_key(row) == key:
            self.event_list.item(row.key, values=self.event_values(row))
            self.update_refresh_cursor()
            self.schedule_refresh_links()

    def accept_preview(self, key, summary):
        if key in self.checking_packages:
            if summary:
                self.previews[key] = summary
            else:
                self.previews.pop(key, None)
            event = self.selected_event()
            if event and self.package_key(event) == key:
                self.present_selection()

    def accept_package(self, event, key, package):
        path = distribution.cache_path(event, self.game, key[1])
        if package.checksum:
            self.app.cache_paths.add(path)
            self.app.invalid_caches.discard(path)
            self.app.cached_packages[path] = replace(package, payload=None)
            self.packages.pop(key, None)
        else:
            if self.app.cached_packages.pop(path, None) is not None:
                self.app.invalid_caches.add(path)
            self.packages[key] = package
        self.cancel_check(key)
        self.present_selection()

    def read_after_write(self, directory):
        try:
            return self.read_current(directory)
        except (UserError, OSError, HelperUnavailable):
            return None

    def accept_after_write(self, directory, state):
        if state is not None:
            self.accept_read(state)
            return
        self.snapshot = None
        self.inventory.clear()
        self.inventory_ready = False
        self.edits.clear()
        self.save_info_path = directory
        self.save_info.set("请重新读取存档。")
        self.render_bag()

    def write_operation(self, action, operation, *, feedback, success_message, prepare=None, failure=None):
        if not self.backup_ready():
            return
        directory = self.snapshot.directory
        backup_dir = self.backup_path.get().strip()
        expected = self.snapshot.main

        def apply():
            storage.transaction(directory, backup_dir, self.game, operation, expected=expected, prepare=prepare)
            return self.read_after_write(directory)

        def done(state):
            self.accept_after_write(directory, state)
            feedback.set(success_message)

        self.work(f"正在{action}…", apply, done, failure, feedback=feedback, error_title=f"{action}失败",
                  error_message=f"{action}失败。", finish_on_exit=True)

    def apply_event(self):
        event = self.selected_event()
        if not event or not self.backup_ready():
            return
        revision = self.snapshot.revision
        key = event.key, revision
        package = self.package_for(event)
        if key in self.checking_packages or not package or not package.ready:
            return
        kind = event.kind

        def prepare():
            verified = distribution.prepare_payload(event, self.game, revision, package)

            def operation(work, source, output):
                folder = work / "activity"
                activities.stage_payload(folder, verified, kind, revision)
                storage.helper("event", source, kind, folder, output)

            return operation

        def failed(error):
            if isinstance(error, distribution.InvalidCachedDistribution):
                path = distribution.cache_path(event, self.game, revision)
                self.app.invalid_caches.add(path)
                self.app.cached_packages.pop(path, None)
                self.packages.pop(key, None)
                self.update_event_row(key)
                selected = self.selected_event()
                if selected and self.package_key(selected) == key:
                    self.select_event()

        self.write_operation("保存活动", None, prepare=prepare, failure=failed,
                             feedback=self.activity_status, success_message="活动已保存。")

    def clear_event(self):
        if not self.backup_ready():
            return
        kind, revision = self.kind.get(), self.snapshot.revision
        label = activities.TYPE_LABELS[kind]
        if not messagebox.askyesno(f"清除{label}活动",
                                   f"将先备份 {GAMES[self.game]} 的当前存档，再移除存档中已导入的{label}活动。继续吗？",
                                   parent=self.frame):
            return

        def operation(work, source, output):
            payload = activities.clear_payload(kind, revision)
            folder = work / "activity"
            activities.stage_payload(folder, payload, kind, revision, clear=True)
            storage.helper("clear", source, kind, folder, output)

        self.write_operation(f"清除{label}活动", operation, feedback=self.clear_status,
                             success_message=f"{label}活动已清除。")

    def refresh_zip_directories(self):
        save = self.save_path.get().strip()
        backup = self.backup_path.get().strip()
        paths = []
        errors = []
        if not save and not backup:
            errors.append("请选择存档目录和备份目录。")
        else:
            for label, value in (("存档目录", save), ("备份目录", backup)):
                try:
                    paths.append(storage.resolve_directory(value, label))
                except UserError as error:
                    errors.append(str(error))
        self.zip_paths = tuple(paths) if not errors else None
        self.zip_hint.set("".join(errors))
        if errors:
            self.zip_status.set("")
        self.update_buttons()
        return self.zip_paths

    def zip_directories(self):
        if self.busy or self.app.closing.is_set():
            return None
        return self.refresh_zip_directories()

    def export(self):
        directories = self.zip_directories()
        if directories is None:
            return
        directory, backup_dir = directories
        self.remember()
        target = filedialog.askdirectory(parent=self.frame, title="导出存档 ZIP",
                                         initialdir=str(backup_dir), mustexist=True)
        if target:
            self.work("正在导出 ZIP…", lambda: storage.export_save(directory, target, self.game),
                      lambda _: self.zip_status.set("ZIP 已导出。"), feedback=self.zip_status,
                      error_title="无法导出存档", error_message="ZIP 导出失败。", finish_on_exit=True)

    def restore(self):
        directories = self.zip_directories()
        if directories is None:
            return
        directory, backup_dir = directories
        self.remember()
        path = filedialog.askopenfilename(parent=self.frame, title="从存档 ZIP 恢复",
                                          initialdir=str(backup_dir),
                                          filetypes=[("存档 ZIP", "*.zip")])
        if not path:
            return

        def same_directories():
            current = self.zip_directories()
            if current is None:
                return False
            if current != directories:
                self.zip_status.set("目录已变更，请重试。")
                return False
            return True

        def confirm(preview):
            if not same_directories():
                return
            files = "、".join(preview.entries)
            backup_note = "将先备份当前文件。" if preview.originals else ""
            if not messagebox.askyesno(f"恢复 {GAMES[self.game]}",
                                       f"将从「{Path(path).name}」恢复到以下目录：\n{directory}\n\n"
                                       f"将写入或覆盖的文件：\n{files}\n\n{backup_note}是否继续？",
                                       parent=self.frame):
                self.zip_status.set("已取消恢复。")
                return
            if not same_directories():
                return

            def apply():
                storage.restore_save(preview, backup_dir, self.game)
                return self.read_after_write(directory)

            def restored(state):
                self.activity_status.set("")
                self.clear_status.set("")
                self.bag_status.set("")
                self.accept_after_write(directory, state)
                self.zip_status.set("存档已恢复。")

            self.work("正在恢复存档…", apply, restored, feedback=self.zip_status,
                      error_title="无法恢复存档", error_message="存档恢复失败。", finish_on_exit=True)

        self.work("正在检查 ZIP…", lambda: storage.preview_restore(directory, path, self.game), confirm,
                  feedback=self.zip_status, error_title="无法读取备份 ZIP", error_message="无法恢复此 ZIP。")

    def selected_item(self):
        selection = self.bag_list.selection()
        return self.inventory.get(int(selection[0])) if selection else None

    def effective(self, item):
        return self.edits.get(item["id"], item["count"])

    def render_bag(self):
        key = self.bag_list.selection()
        self.bag_list.delete(*self.bag_list.get_children())
        search = self.search.get().strip().casefold()
        for item in self.inventory.values():
            identity = item["id"]
            if not item["count"] and identity not in self.edits:
                continue
            pocket = POCKETS[item["pouch"]]
            if self.pocket.get() not in (ALL_POCKETS, pocket):
                continue
            if search not in item["name"].casefold() and search not in item["english"].casefold():
                continue
            edited = identity in self.edits
            pending = self.edits[identity] if edited else "—"
            self.bag_list.insert("", "end", iid=identity, tags=("edited",) if edited else (),
                                 values=(item["name"], pocket, item["count"],
                                         item_quantity_range(item, editing=True), pending))
        if key and self.bag_list.exists(key[0]):
            self.bag_list.selection_set(key[0])
        self.update_buttons()

    def stage_item(self, item, count):
        identity = item["id"]
        if count == item["count"]:
            self.edits.pop(identity, None)
        else:
            self.edits[identity] = count
        self.render_bag()
        if self.bag_list.exists(identity):
            self.bag_list.selection_set(identity)
            self.bag_list.see(identity)
        self.bag_status.set("")

    def edit_item(self, event=None):
        item = self.selected_item() if event is None else item_at_click(event, self.inventory)
        if self.controls_ready() and item and item["editable"]:
            self.ask_count(item)

    def ask_count(self, item):
        minimum, maximum = item_limits(item, editing=True)
        value = simpledialog.askinteger("修改数量", f"{item['name']} · 保存后的总数",
                                        initialvalue=self.effective(item), minvalue=minimum,
                                        maxvalue=maximum, parent=self.frame)
        if value is not None and not self.app.closing.is_set():
            self.stage_item(item, value)

    def undo_item(self):
        item = self.selected_item()
        if self.controls_ready() and item:
            self.stage_item(item, item["count"])

    def add_item(self):
        if not self.controls_ready() or not self.inventory_ready:
            return
        dialog = ItemPicker(self.frame, self.inventory.values(), self.edits)
        self.frame.wait_window(dialog.window)
        if self.app.closing.is_set() or dialog.result is None:
            return
        item, desired = dialog.result
        self.pocket.set(ALL_POCKETS)
        self.search.set("")
        if desired is None:
            self.render_bag()
            self.bag_list.selection_set(item["id"])
            self.bag_list.see(item["id"])
        else:
            self.stage_item(item, desired)

    def discard(self):
        if not self.busy and not self.app.closing.is_set() and self.edits:
            self.edits.clear()
            self.render_bag()
            self.bag_status.set("")

    def save_bag(self):
        if not self.edits:
            return
        changes = [{"id": identity, "count": count or None} for identity, count in self.edits.items()]

        def operation(work, source, output):
            edits = work / "edits.json"
            storage.write_json(edits, changes)
            storage.helper("items", source, edits, output)

        self.write_operation("保存背包", operation, feedback=self.bag_status, success_message="背包已保存。")


class ItemPicker:
    def __init__(self, parent, items, edits):
        self.items = {item["id"]: item for item in items if item["editable"] or item["addOnly"]}
        self.edits = edits
        self.result = None
        self.count_item_id = None
        window = self.window = tk.Toplevel(parent, padx=12, pady=12)
        window.title("添加物品")
        window.transient(parent.winfo_toplevel())
        window.geometry("650x430")
        window.minsize(525, 320)
        window.rowconfigure(1, weight=1)
        window.columnconfigure(0, weight=1)
        self.query = tk.StringVar()
        entry = ttk.Entry(window, textvariable=self.query)
        entry.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        body, self.view = table(window, (
            ("name", "物品", 200, True), ("pocket", "口袋", 95, False), ("count", "当前数量", 108, False),
            ("range", "数量范围", 96, False),
        ))
        body.grid(row=1, column=0, sticky="nsew")
        footer = ttk.Frame(window)
        footer.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        self.count = tk.StringVar(value="1")
        ttk.Label(footer, text="数量").pack(side="left")
        self.quantity = ttk.Spinbox(footer, textvariable=self.count, width=7)
        self.quantity.pack(side="left", padx=6)
        ttk.Button(footer, text="取消", command=window.destroy).pack(side="right")
        self.confirm_button = ttk.Button(footer, text="添加", style="Accent.TButton", command=self.confirm)
        self.confirm_button.pack(side="right", padx=6)
        self.query.trace_add("write", lambda *_: self.render())
        self.view.bind("<<TreeviewSelect>>", lambda _: self.update_selection())
        self.view.bind("<Double-1>", self.confirm)
        self.render()
        window.bind("<Escape>", lambda _: window.destroy())
        window.grab_set()
        entry.focus_set()

    def render(self):
        query = self.query.get().casefold().strip()
        self.view.delete(*self.view.get_children())
        for item in sorted(self.items.values(), key=lambda item: item["name"]):
            if query in item["name"].casefold() or query in item["english"].casefold():
                quantity = self.edits.get(item["id"], item["count"])
                self.view.insert("", "end", iid=item["id"],
                                 values=(item["name"], POCKETS[item["pouch"]], quantity, item_quantity_range(item)))
        self.update_selection()

    def selected(self):
        key = self.view.selection()
        return self.items.get(int(key[0])) if key else None

    def can_add(self, item):
        return item["id"] not in self.edits and not item["count"]

    def update_selection(self):
        item = self.selected()
        adding = bool(item and self.can_add(item))
        self.confirm_button.configure(text="添加" if adding or item is None else "定位背包条目")
        enable(self.confirm_button, item is not None)
        enable(self.quantity, adding)
        if adding:
            if self.count_item_id != item["id"]:
                minimum, maximum = item_limits(item)
                self.quantity.configure(from_=minimum, to=maximum)
                self.count.set(str(minimum))
                self.count_item_id = item["id"]
        else:
            self.count.set("")
            self.count_item_id = None

    def confirm(self, event=None):
        selected = self.selected()
        item = selected if event is None else item_at_click(event, self.items)
        if not item:
            return
        if item != selected:
            self.view.selection_set(item["id"])
        self.update_selection()
        if not self.can_add(item):
            self.result = item, None
        else:
            minimum, maximum = item_limits(item)
            try:
                count = int(self.count.get())
                if not minimum <= count <= maximum:
                    raise ValueError
            except ValueError:
                messagebox.showerror("数量无效", f"请填写 {minimum} 至 {maximum} 之间的整数。", parent=self.window)
                return
            self.result = item, count
        self.window.destroy()


def notify_running_instance():
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    show = user32.MessageBoxW
    show.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
    show.restype = ctypes.c_int
    foreground_info = 0x10000 | 0x40  # MB_SETFOREGROUND | MB_ICONINFORMATION
    show(None, f"{APP_NAME} 已在运行。如果刚刚关闭，请稍等片刻后再打开。", APP_NAME, foreground_info)


def main():
    if not storage.claim_application_instance():
        notify_running_instance()
        return
    distribution.configure_logging()
    root = tk.Tk()
    Application(root)
    root.mainloop()
