"""Calendar and resolver regression tests, using project-local event fixtures."""

from concurrent.futures import CancelledError, ThreadPoolExecutor
from dataclasses import replace
import gzip
from hashlib import sha256
from http.client import IncompleteRead
from io import BytesIO
import json
from pathlib import Path
from queue import SimpleQueue
from struct import unpack_from
from threading import Barrier, Condition, Event, Lock
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import Mock, patch
import zipfile
from zlib import error as ZlibError

from pkevents import activities, calendar, distribution, storage
from pkevents import ui
from pkevents.helper_session import HelperUnavailable
from pkevents.ui import Application, GamePage
from tools import release_cache
from tools.prepare_test_fixtures import load_fixture


class StartupTests(TestCase):
    def test_shutdown_closes_tk_dialogs_under_different_panels(self):
        class Dialog:
            def __init__(self):
                self.destroy = Mock()

        picker, quantity = Dialog(), Dialog()
        activity_page = SimpleNamespace(winfo_children=lambda: [picker])
        bag_page = SimpleNamespace(winfo_children=lambda: [quantity])
        app = Application.__new__(Application)
        app.root = SimpleNamespace(winfo_children=lambda: [activity_page, bag_page])
        with (patch.object(ui, "dismiss_windows_dialogs") as native,
              patch.object(ui.tk, "Toplevel", Dialog)):
            app.close_dialogs()
        native.assert_called_once_with(app.root)
        picker.destroy.assert_called_once_with()
        quantity.destroy.assert_called_once_with()

    def test_duplicate_instance_exits_before_window_and_logging_setup(self):
        with (patch.object(storage, "claim_application_instance", return_value=False), patch.object(ui.tk, "Tk") as tk,
              patch.object(distribution, "configure_logging") as logging,
              patch.object(ui, "notify_running_instance") as notify):
            ui.main()
        notify.assert_called_once_with()
        tk.assert_not_called()
        logging.assert_not_called()

    def test_shutdown_cancellation_reaches_queued_file_requests(self):
        closing = Event()
        closing.set()
        with (activities.cancel_requests_when(closing),
              patch.object(activities.urllib.request, "urlopen") as open_url):
            with self.assertRaises(CancelledError):
                activities.fetch_named_files("https://example.test", {"priority", "enemy"})
        open_url.assert_not_called()

    def test_shutdown_discards_response_finished_after_closing(self):
        closing = Event()

        class Response(BytesIO):
            def read(self, size=-1):
                closing.set()
                return super().read(size)

        with (activities.cancel_requests_when(closing),
              patch.object(activities.urllib.request, "urlopen", return_value=Response(b"complete"))):
            with self.assertRaises(CancelledError):
                activities.request("https://example.test", 100)


class CalendarTests(TestCase):
    @staticmethod
    def page(raids, outbreaks, links=()):
        def category(label, headings):
            return f"<h2>{label}</h2>" + "".join(f"<h3>{heading}</h3>" for heading in headings)

        return (category("List of Tera Raid Battle events", raids)
                + category("List of Mass Outbreak events", outbreaks)
                + "".join(f'<a href="{url}">Archive</a>' for url in links)).encode()

    def test_first_periods_and_date_headings(self):
        periods = calendar.seed_periods()
        self.assertEqual(min(p.start for p in periods if p.kind == "raid"), "2022-11-25")
        self.assertEqual(min(p.start for p in periods if p.kind == "outbreak"), "2023-09-29")
        self.assertEqual(len({p.key for p in periods}), len(periods))
        self.assertEqual(calendar.date_ranges("December 4, 2026 to January 7, 2027"),
                         [("2026-12-04", "2027-01-07")])
        self.assertEqual(calendar.date_ranges("December 2 to 4 & 16 to 18, 2022"),
                         [("2022-12-02", "2022-12-04"), ("2022-12-16", "2022-12-18")])
        archive = """<h2>List of Tera Raid Battle events</h2>
            <h3>December 19, 2024 to January 5, 2025</h3>"""
        self.assertEqual(calendar.parse_page(archive, 2024)[0].start, "2024-12-20")

    def test_new_unnamed_period_and_failed_refresh(self):
        html = b"""
            <h2>List of Tera Raid Battle events</h2>
            <h4>December 4, 2026 to January 7, 2027</h4>
            <h4>January 8 to 14, 2027</h4>
            <h2>List of Mass Outbreak events</h2><h4>August 28 to September 3, 2026</h4>
        """
        with storage.scratch() as temporary, patch.object(calendar, "CACHE", Path(temporary) / "calendar.json"):
            first = calendar.refresh(lambda *_, **__: html)
            latest = next(p for p in first.periods if p.start == "2027-01-08")
            self.assertEqual(latest.name, "")
            failed = calendar.refresh(self.offline)
            self.assertEqual(failed.failures, {"当前页": "offline"})
            self.assertFalse(failed.any_page_updated)
            self.assertEqual(calendar.cached(), (first.periods, first.updated))

    def test_page_refresh_keeps_only_the_failed_pages_unchanged(self):
        earlier = self.page(["February 1 to 2, 2026", "February 8 to 9, 2026"], ["March 1 to 2, 2026"],
                            [f"{calendar.WIKI}/2024", f"{calendar.WIKI}/2025"])
        later = self.page(["February 1 to 3, 2026"], ["March 1 to 2, 2026"],
                          [f"{calendar.WIKI}/2024", f"{calendar.WIKI}/2025", f"{calendar.WIKI}/2023"])
        archive_2024 = self.page(["February 1 to 2, 2024"], [])
        archive_2025 = self.page(["February 1 to 2, 2025", "February 8 to 9, 2025"], [])
        corrected_2025 = self.page(["February 1 to 3, 2025"], [])
        archive_2023 = self.page(["January 28 to 30, 2023"], [])
        replies = {calendar.WIKI: earlier, f"{calendar.WIKI}/2024": archive_2024,
                   f"{calendar.WIKI}/2025": archive_2025}
        calls = []

        def request(url, _, *, accept_gzip):
            self.assertTrue(accept_gzip)
            calls.append(url)
            return replies[url]

        with storage.scratch() as temporary:
            root = Path(temporary)
            cache = root / "activity-calendar.json"
            with patch.object(calendar, "CACHE", cache), patch.object(calendar, "SEED", root / "no-seed.json"):
                first = calendar.refresh(request)
                self.assertFalse(first.failures)
                self.assertTrue(first.any_page_updated)
                pages = storage.read_json(cache, {})["source_pages"]
                calls.clear()
                replies.update({calendar.WIKI: later, f"{calendar.WIKI}/2024": b"<html></html>",
                                f"{calendar.WIKI}/2025": corrected_2025, f"{calendar.WIKI}/2023": archive_2023})
                refreshed = calendar.refresh(request)
                self.assertEqual(calls[0], calendar.WIKI)
                self.assertCountEqual(calls[1:], [f"{calendar.WIKI}/{y}" for y in (2023, 2024, 2025)])
                self.assertEqual(set(refreshed.failures), {"2024 年"})
                self.assertTrue(refreshed.any_page_updated)
                self.assertEqual(refreshed.updated, first.updated)
                self.assertEqual(storage.read_json(cache, {})["source_pages"]["2024"], pages["2024"])
                self.assertEqual(refreshed.periods, calendar.merge(calendar.parse_page(archive_2023.decode(), 2023),
                                 calendar.parse_page(archive_2024.decode(), 2024),
                                 calendar.parse_page(corrected_2025.decode(), 2025), calendar.parse_page(later.decode())))

                calls.clear()
                replies[calendar.WIKI] = b"<html></html>"
                replies[f"{calendar.WIKI}/2024"] = archive_2024
                result = calendar.refresh(request)
                self.assertEqual(set(result.failures), {"当前页"})
                self.assertEqual(result.periods, refreshed.periods)
                self.assertCountEqual(calls, replies.keys())

    def test_invalid_cache_is_ignored_and_rebuilt_after_partial_refresh(self):
        url_2023 = f"{calendar.WIKI}/2023"
        url_2024 = f"{calendar.WIKI}/2024"
        main = self.page(["February 2 to 3, 2026"], ["March 1 to 2, 2026"], [url_2023, url_2024])
        archive_2023 = self.page(["February 1 to 2, 2023"], [])
        archive_2024 = self.page(["February 1 to 2, 2024"], [])
        expected = calendar.merge(calendar.parse_page(archive_2023.decode(), 2023),
                                  calendar.parse_page(main.decode()))
        old_current = calendar.rows(calendar.parse_page(
            self.page(["February 1 to 2, 2026"], ["March 1 to 2, 2026"]).decode()))
        old_archive = calendar.rows(calendar.parse_page(
            self.page(["February 1 to 2, 2025"], []).decode(), 2025))
        legacy = {"periods": old_current + old_archive, "updated": "old timestamp"}
        sources = {"current": old_current, "2025": old_archive}
        invalid_caches = {
            "old flat list": legacy,
            "bad JSON": "{",
            "no archive links": {**legacy, "source_pages": sources},
            "no page data": {**legacy, "archive_links": ["2025"]},
            "invalid archive link": {**legacy, "archive_links": ["2025", 2024], "source_pages": sources},
            "unreadable main page": {**legacy, "archive_links": ["2025"],
                                     "source_pages": {**sources, "current": old_current + [[]]}},
        }

        with storage.scratch() as temporary:
            cache = Path(temporary) / "calendar.json"
            with patch.object(calendar, "CACHE", cache):
                for name, value in invalid_caches.items():
                    with self.subTest(name=name):
                        original = value if isinstance(value, str) else json.dumps(value)
                        cache.write_text(original, encoding="utf-8")
                        self.assertEqual(calendar.cached(), ([], ""))
                        with patch.object(self, "offline", wraps=self.offline) as offline:
                            failed = calendar.refresh(offline)
                            offline.assert_called_once_with(calendar.WIKI, calendar.PAGE_LIMIT, accept_gzip=True)
                        self.assertEqual((failed.periods, failed.updated, failed.failures),
                                         ([], "", {"当前页": "offline"}))
                        self.assertEqual(cache.read_text(encoding="utf-8"), original)

                        def request(url, *_args, **_kwargs):
                            if url == url_2024:
                                raise OSError("offline")
                            return {calendar.WIKI: main, url_2023: archive_2023}[url]

                        refreshed = calendar.refresh(request)
                        self.assertEqual(refreshed.failures, {"2024 年": "offline"})
                        self.assertEqual(calendar.cached(), (expected, ""))
                        saved = storage.read_json(cache, {})
                        self.assertEqual(saved["archive_links"], ["2023", "2024"])
                        self.assertEqual(set(saved["source_pages"]), {"current", "2023"})

                        filled = calendar.refresh(lambda url, *_, **__: archive_2024 if url == url_2024 else request(url))
                        self.assertFalse(filled.failures)
                        self.assertIn(calendar.parse_page(archive_2024.decode(), 2024)[0], filled.periods)
                        self.assertTrue(filled.updated)

    def test_latest_main_links_define_active_archives_even_when_offline(self):
        url_2024 = f"{calendar.WIKI}/2024"
        url_2025 = f"{calendar.WIKI}/2025"
        shared = "December 30, 2024 to January 2, 2025"
        exclusive = "February 8 to 9, 2025"

        def main_page(links):
            return self.page(["February 1 to 2, 2026"], ["March 1 to 2, 2026"], links)

        replies = {calendar.WIKI: main_page([url_2024, url_2025]),
                   url_2024: self.page([shared], []), url_2025: self.page([shared, exclusive], [])}
        calls = []

        def request(url, _, **__):
            calls.append(url)
            if url not in replies:
                raise OSError("offline")
            return replies[url]

        with storage.scratch() as temporary:
            root = Path(temporary)
            cache = root / "calendar.json"
            with patch.object(calendar, "CACHE", cache), patch.object(calendar, "SEED", root / "no-seed.json"):
                first = calendar.refresh(request)
                self.assertFalse(first.failures)
                old_row = next(period for period in first.periods if period.start == "2025-02-08")
                expected = [period for period in first.periods if period != old_row]
                self.assertEqual(len(expected), 3)  # The shared row is only listed once.

                del replies[url_2025]
                listed_but_failed = calendar.refresh(request)
                self.assertEqual(set(listed_but_failed.failures), {"2025 年"})
                self.assertEqual(listed_but_failed.periods, first.periods)

                calls.clear()
                replies[calendar.WIKI] = main_page([url_2024])
                removed = calendar.refresh(request)
                self.assertEqual(calls, [calendar.WIKI, url_2024])
                self.assertEqual(removed.periods, expected)
                saved = storage.read_json(cache, {})
                self.assertEqual(saved["archive_links"], ["2024"])
                self.assertEqual(len(saved["source_pages"]["2025"]), 2)

                # Older builds could leave inactive rows in the merged cache.
                saved["periods"].extend(calendar.rows([old_row]))
                storage.write_json(cache, saved)
                self.assertEqual(calendar.cached(), (expected, removed.updated))
                self.assertEqual(calendar.read_periods(cache), (expected, removed.updated))

                calls.clear()
                replies.clear()
                failed = calendar.refresh(request)
                self.assertEqual(calls, [calendar.WIKI, url_2024])
                self.assertEqual(set(failed.failures), {"当前页", "2024 年"})
                self.assertEqual((failed.periods, failed.updated), (expected, removed.updated))

                replies[calendar.WIKI] = main_page([url_2024, url_2025])
                self.assertEqual(calendar.refresh(request).periods, first.periods)

                calls.clear()
                replies[calendar.WIKI] = main_page([])
                only_main = calendar.refresh(request)
                self.assertEqual(calls, [calendar.WIKI])
                self.assertEqual(only_main.periods, calendar.parse_page(main_page([]).decode()))
                self.assertEqual(storage.read_json(cache, {})["archive_links"], [])
                self.assertEqual(calendar.cached(), (only_main.periods, only_main.updated))

                calls.clear()
                del replies[calendar.WIKI]
                failed = calendar.refresh(request)
                self.assertEqual(calls, [calendar.WIKI])
                self.assertEqual(failed.periods, only_main.periods)

    def test_archive_links_are_deduplicated_and_downloads_are_limited_to_four(self):
        urls = [f"{calendar.WIKI}/{year}" for year in range(2023, 2028)]
        main = self.page(["February 1 to 2, 2026"], ["February 1 to 2, 2026"],
                         urls + [f"{urls[0]}#raid", "https://example.com/wiki/Pok%C3%A9_Portal_News/2029"])
        calls = []
        lock = Lock()
        batch = Barrier(4)
        active = 0
        peak = 0

        def request(url, _, **__):
            nonlocal active, peak
            if url == calendar.WIKI:
                return main
            with lock:
                calls.append(url)
                active += 1
                peak = max(peak, active)
            try:
                if url in urls[:4]:
                    batch.wait(timeout=5)
                return self.page(["February 1 to 2, 2026"], ["February 1 to 2, 2026"])
            finally:
                with lock:
                    active -= 1

        with storage.scratch() as temporary, patch.object(calendar, "CACHE", Path(temporary) / "calendar.json"):
            result = calendar.refresh(request)
            self.assertFalse(result.failures)
            self.assertEqual(len(result.periods), 2)
            self.assertEqual(peak, 4)
            self.assertCountEqual(calls, urls)

    def test_plain_and_gzip_match_and_corrupt_gzip_keeps_only_that_page(self):
        url = f"{calendar.WIKI}/2025"
        main = self.page(["February 1 to 2, 2026"], ["February 1 to 2, 2026"], [url])
        archive = self.page(["February 1 to 2, 2025"], [])
        compressed = False
        corrupt_archive = False
        requests = []

        def open_response(request, *, timeout):
            requests.append(request)
            data = main if request.full_url == calendar.WIKI else archive
            if compressed:
                data = gzip.compress(data)
                if corrupt_archive and request.full_url == url:
                    data = data[:-5]
            response = BytesIO(data)
            response.headers = {"Content-Encoding": "gzip"} if compressed else {}
            return response

        with storage.scratch() as temporary:
            root = Path(temporary)
            with (patch.object(calendar, "CACHE", root / "calendar.json"),
                  patch.object(activities.urllib.request, "urlopen", side_effect=open_response)):
                plain = calendar.refresh(activities.request)
                compressed = True
                packed = calendar.refresh(activities.request)
                self.assertFalse(packed.failures)
                self.assertEqual(plain.periods, packed.periods)
                corrupt_archive = True
                result = calendar.refresh(activities.request)
                self.assertEqual(set(result.failures), {"2025 年"})
                self.assertEqual(result.periods, packed.periods)
                self.assertTrue(all(request.get_header("Accept-encoding") == "gzip" for request in requests))

                with self.assertRaisesRegex(storage.UserError, "超出预期大小"):
                    activities.request(calendar.WIKI, 16, accept_gzip=True)

    @staticmethod
    def offline(*_, **__):
        raise OSError("offline")


class ReleaseCacheTests(TestCase):
    def test_release_refuses_flat_calendar_when_main_page_is_unavailable(self):
        with storage.scratch() as temporary:
            cache = Path(temporary) / "calendar.json"
            storage.write_json(cache, {"periods": calendar.rows(calendar.seed_periods()), "updated": "legacy"})
            with (patch.object(calendar, "CACHE", cache),
                  patch.object(activities, "request", side_effect=OSError("offline")) as request):
                with self.assertRaisesRegex(storage.UserError, "无法初始化发布日历"):
                    release_cache.prepare()
                request.assert_called_once_with(calendar.WIKI, calendar.PAGE_LIMIT, accept_gzip=True)

    def test_cold_warm_and_incremental_release_use_runtime_cache(self):
        def page(year, extra=False):
            added = (f"<h3>March 1 to 2, {year}</h3><figcaption>Walking Wake and Iron Leaves</figcaption>"
                     if extra else "")
            return f"""<h2>List of Tera Raid Battle events</h2>
                <h3>February 1 to 2, {year}</h3><figcaption>Walking Wake and Iron Leaves</figcaption>{added}
                <h2>List of Mass Outbreak events</h2>
                <h3>February 1 to 2, {year}</h3><figcaption>Pawniard</figcaption>""".encode()

        fixtures = {kind: load_fixture(name)
                    for kind, name in (("raid", "raid-13"), ("outbreak", "outbreak-39"))}
        requests = []
        downloads = []
        has_new_period = False
        interrupted = False
        download_body = activities.request

        def request(url, _, **_options):
            requests.append(url)
            if url == calendar.WIKI:
                return page(2026, has_new_period) + f'<a href="{calendar.WIKI}/2025">Archive</a>'.encode()
            return page(2025)

        def fetch(period, *_args, **_kwargs):
            downloads.append(period.key)
            if interrupted and period.start == "2026-03-01":
                return download_body("https://example.com/raid_enemy_array", 512000)
            return fixtures[period.kind]

        with storage.scratch() as temporary:
            root = Path(temporary)
            with (patch.object(calendar, "SEED", root / "no-manual-calendar.json"),
                  patch.object(calendar, "CACHE", root / "activity-calendar.json"),
                  patch.object(distribution, "CACHE", root / "activity-distributions"),
                  patch.object(activities, "request", side_effect=request),
                  patch.object(activities, "clear_payload"),
                  patch.object(distribution, "snapshots", side_effect=lambda _, edition, **__:
                               [("stamp", set())] if edition == "s" else []),
                  patch.object(distribution, "citrus_files", side_effect=fetch),
                  patch.object(distribution, "live_gallery", side_effect=AssertionError("unexpected fallback"))):
                cold = release_cache.prepare()
                self.assertEqual(requests, [calendar.WIKI, f"{calendar.WIKI}/2025"])
                self.assertEqual(len(cold), 8)
                self.assertEqual(len(downloads), 4)

                current, _ = calendar.cached()
                event = next(period for period in current if period.kind == "raid")
                summary = replace(distribution.resolve(event, "violet", 2, online=False), payload=None)
                self.assertEqual(summary.provider, "CitrusBolt")
                self.assertEqual(distribution.prepare_payload(event, "violet", 2, summary), fixtures["raid"])

                requests.clear()
                downloads.clear()
                self.assertEqual(release_cache.prepare(), cold)
                self.assertEqual(requests, [calendar.WIKI, f"{calendar.WIKI}/2025"])
                self.assertEqual(downloads, [])

                has_new_period = True
                damaged = distribution.cache_path(event, "scarlet", 2)
                damaged.write_bytes(b"damaged")
                self.assertEqual(len(release_cache.prepare()), 10)
                self.assertCountEqual(downloads, [event.key, "raid:2026-03-01:2026-03-02"])

                interrupted = True
                periods, _ = calendar.cached()
                new_event = next(period for period in periods if period.start == "2026-03-01")
                for game in storage.GAMES:
                    distribution.cache_path(new_event, game, 2).unlink()
                with (patch.object(activities.urllib.request, "urlopen", side_effect=IncompleteRead(b"half", 10)),
                      patch.object(distribution, "live_gallery", side_effect=KeyError("contentType"))):
                    self.assertEqual(release_cache.prepare(), cold)


class ClearDataTests(TestCase):
    def test_bad_clear_files_are_replaced_only_with_verified_download(self):
        key = "outbreak3"
        name = "zone_su2_array_3_0_0"
        clean = {file: file.encode() for file in activities.CLEAR_CHECKSUMS[key]}
        checksums = {file: sha256(data).hexdigest() for file, data in clean.items()}
        with (storage.scratch() as temporary, patch.object(activities, "DATA", Path(temporary)),
              patch.dict(activities.CLEAR_CHECKSUMS, {key: checksums}),
              patch.object(activities, "fetch_files") as fetch):
            folder = Path(temporary) / "clear" / key
            activities.write_cached_clear(key, clean)
            self.assertEqual(activities.clear_payload("outbreak", 2, online=False), clean)
            fetch.assert_not_called()

            damaged = folder / name
            damaged.write_bytes(b"")
            with self.assertRaisesRegex(storage.UserError, "缺失或损坏"):
                activities.clear_payload("outbreak", 2, online=False)
            fetch.assert_not_called()

            fetch.side_effect = OSError("offline")
            with self.assertRaisesRegex(storage.UserError, "无法补齐"):
                activities.clear_payload("outbreak", 2)
            self.assertEqual(damaged.read_bytes(), b"")

            fetch.side_effect = None
            other = "pokedata_array_3_0_0"
            fetch.return_value = {**clean, other: b"wrong bytes"}
            with self.assertRaisesRegex(storage.UserError, "未通过校验"):
                activities.clear_payload("outbreak", 2)
            self.assertEqual(damaged.read_bytes(), b"")
            self.assertEqual((folder / other).read_bytes(), clean[other])

            fetch.return_value = clean
            self.assertEqual(activities.clear_payload("outbreak", 2), clean)
            fetch.assert_called_with(activities.GALLERY_REVISION, activities.CLEAR[key], checksums)
            self.assertEqual(damaged.read_bytes(), clean[name])
            self.assertEqual(activities.clear_payload("outbreak", 2, online=False), clean)


class IndexCacheTests(TestCase):
    def setUp(self):
        self.enterContext(patch.object(distribution, "_index_cache", {}))

    def test_index_lifetime_starts_after_download_and_explicit_refresh_replaces_it(self):
        for get_index, loader, key in ((distribution.history, "download_history", "s"),
                                       (distribution.gallery_index, "download_gallery_index", "raid")):
            with self.subTest(loader=loader):
                initial, refreshed, expired = object(), object(), object()
                now = 100

                def initial_download(_):
                    nonlocal now
                    now = 120
                    return initial

                with (patch.object(distribution.time, "monotonic", side_effect=lambda: now),
                      patch.object(distribution, loader, side_effect=initial_download) as fetch):
                    self.assertIs(get_index(key), initial)
                    now = 419
                    self.assertIs(get_index(key), initial)
                    fetch.assert_called_once_with(key)

                    fetch.side_effect = None
                    fetch.return_value = refreshed
                    self.assertIs(get_index(key, fresh=True), refreshed)
                    self.assertIs(get_index(key), refreshed)
                    self.assertEqual(fetch.call_count, 2)

                    now = 420
                    fetch.side_effect = OSError("offline")
                    with self.assertRaises(OSError):
                        get_index(key, fresh=True)
                    self.assertIs(get_index(key), refreshed)
                    self.assertEqual(fetch.call_count, 3)

                    now = 719
                    fetch.side_effect = None
                    fetch.return_value = expired
                    self.assertIs(get_index(key), expired)
                    self.assertEqual(fetch.call_count, 4)

    def test_concurrent_downloads_do_not_wait_and_last_success_replaces_index(self):
        key = ("CitrusBolt", "s")
        first_started, second_started = Event(), Event()
        finish_first, finish_second = Event(), Event()

        def download(value, started, finish):
            started.set()
            self.assertTrue(finish.wait(timeout=5))
            return value

        with ThreadPoolExecutor(2) as workers:
            first = workers.submit(distribution.cached_source_index, key,
                                   lambda: download("first", first_started, finish_first))
            try:
                self.assertTrue(first_started.wait(timeout=5))
                second = workers.submit(distribution.cached_source_index, key,
                                        lambda: download("second", second_started, finish_second))
                self.assertTrue(second_started.wait(timeout=5))
                finish_first.set()
                self.assertEqual(first.result(timeout=5), "first")

                def unexpected_download():
                    self.fail("a completed index should already be available")

                self.assertEqual(distribution.cached_source_index(key, unexpected_download), "first")
                finish_second.set()
                self.assertEqual(second.result(timeout=5), "second")
                self.assertEqual(distribution.cached_source_index(key, unexpected_download), "second")
            finally:
                finish_first.set()
                finish_second.set()

    def test_citrus_reuses_one_edition_index_for_both_activity_types(self):
        start = "2025-01-01"
        raid = calendar.Period("raid", start, start)
        outbreak = calendar.Period("outbreak", start, start)
        stamp = "2025.01.01-0000"
        index = {"raid": {stamp: {"raid_enemy_array"}}, "outbreak": {stamp: {"pokedata_array_3_0_0"}}}
        with patch.object(distribution, "download_history", return_value=index) as fetch:
            self.assertEqual(distribution.snapshots(raid, "s"), [(stamp, index["raid"][stamp])])
            self.assertEqual(distribution.snapshots(outbreak, "s"), [(stamp, index["outbreak"][stamp])])
            self.assertEqual(distribution.snapshots(raid, "v"), [(stamp, index["raid"][stamp])])
            self.assertEqual([call.args for call in fetch.call_args_list], [("s",), ("v",)])


class DistributionTests(TestCase):
    def setUp(self):
        self.enterContext(patch.object(distribution, "_index_cache", {}))

    def test_selecting_a_known_row_rechecks_once_until_it_finishes(self):
        period = calendar.Period("raid", "2023-02-28", "2023-03-12", "Walking Wake")
        key = period.key, 2
        checks = []
        app = Application.__new__(Application)
        app.closing = Event()
        app.scan_condition = Condition()
        app.scan_inflight = set()
        app.cancel_pending_check = lambda _: None
        app.check_package = lambda _, event, revision_key: checks.append((event, revision_key))
        page = GamePage.__new__(GamePage)
        page.app = app
        page.event_list = SimpleNamespace(selection=lambda: (period.key,))
        page.selected_event = lambda: period
        page.activity_visible = lambda: True
        page.package_key = lambda _: key
        page.checking_packages = set()
        page.package_messages = {}
        page.package_for = lambda _: distribution.Distribution("可导入", summary="Walking Wake")
        page.present_selection = lambda: None
        app.scan_queue = {(page, key): period}

        GamePage.select_event(page)
        self.assertEqual(checks, [])
        GamePage.select_event(page, recheck=True)
        GamePage.select_event(page, recheck=True)
        self.assertEqual(checks, [(period, key)])
        self.assertEqual(app.scan_queue, {})
        self.assertIn(key, page.checking_packages)

        page.checking_packages.remove(key)
        app.scan_inflight.add((page, key))
        GamePage.select_event(page, recheck=True)
        self.assertEqual(checks, [(period, key)])
        app.scan_inflight.clear()
        GamePage.select_event(page, recheck=True)
        self.assertEqual(checks, [(period, key), (period, key)])

    def test_helper_transport_error_does_not_invalidate_cache_or_fall_back(self):
        event = calendar.Period("raid", "2023-02-28", "2023-03-12", "Walking Wake")
        key = event.key, 2
        issue = HelperUnavailable("helper offline")
        with (storage.scratch() as temporary, patch.object(distribution, "CACHE", Path(temporary)),
              patch.object(distribution, "describe", side_effect=issue),
              patch.object(distribution, "snapshots") as snapshots):
            payload = load_fixture("raid-13")
            distribution.cache_put(event, "scarlet", 2, distribution.Distribution(
                "可导入", "EventsGallery", payload=payload))
            path = distribution.cache_path(event, "scarlet", 2)
            stored = path.read_bytes()
            with self.assertRaises(HelperUnavailable):
                distribution.resolve(event, "scarlet", 2)
            snapshots.assert_not_called()
            self.assertEqual(path.read_bytes(), stored)

        app = Application.__new__(Application)
        app.scan_condition = Condition()
        app.invalid_caches = set()
        page = GamePage.__new__(GamePage)
        page.cancel_check = lambda _: None
        page.selected_event = lambda: None
        app.scan_inflight = set()
        Application.cache_check_finished(app, (page, event, key, None, issue))
        self.assertEqual(app.invalid_caches, set())

    def test_shared_decoder_editions_and_regions(self):
        raid = load_fixture("raid-13")
        raid.pop("event_raid_identifier")
        for game, species in (("scarlet", "Walking Wake"), ("violet", "Iron Leaves")):
            payload, encounters = distribution.describe("raid", game, 2, raid)
            self.assertEqual([(row["english"], row["stars"]) for row in encounters], [(species, 5)])
            self.assertEqual(payload["event_raid_identifier"], (20230228).to_bytes(4, "little"))
        _, encounters = distribution.describe("outbreak", "violet", 2, load_fixture("outbreak-39"))
        self.assertEqual({row["english"] for row in encounters if row["region"] == "帕底亚"},
                         {"Pawniard", "Bisharp"})
        self.assertEqual({row["english"] for row in encounters if row["region"] == "北上乡"},
                         {"Pawniard", "Bisharp", "Kingambit"})

    def test_old_outbreak_loads_clear_data_only_when_staging_for_write(self):
        period = calendar.Period("outbreak", "2023-09-29", "2023-10-01", "Clefairy")
        data = load_fixture("outbreak-1")
        name = "zone_su2_array_3_0_0"
        with storage.scratch() as temporary:
            root = Path(temporary)
            with (patch.object(distribution, "CACHE", root / "cache"),
                  patch.object(activities, "clear_payload", return_value={name: b"verified empty table"}) as clear):
                distribution.cache_put(period, "scarlet", 2, distribution.Distribution(
                    "可导入", "EventsGallery", payload=data))
                result = distribution.resolve(period, "scarlet", 2, online=False)
                self.assertTrue(result.ready)
                clear.assert_not_called()
                output = root / "activity"
                activities.stage_payload(output, result.payload, period.kind, 2)
                clear.assert_called_once_with("outbreak", 2)
                self.assertEqual((output / "null-base" / name).read_bytes(), b"verified empty table")

    def test_interrupted_download_tries_candidates_and_preserves_previous_on_refresh_failure(self):
        event = calendar.Period("raid", "2025-01-01", "2025-01-03", "Walking Wake and Iron Leaves",
                                (("Released/Gen 9/SV/Raid Events/001 Sample/Files", ()),))
        raid = load_fixture("raid-13")
        first = "2025.01.01-0000"
        second = "2025.01.02-0000"
        fail_both = False
        requested = set()

        class BrokenResponse(BytesIO):
            def read(self, size=-1):
                raise IncompleteRead(b"partial raid file", 100)

        def open_response(request, **_):
            url = request.full_url
            stamp = first if first in url else second
            data = raid[url.rsplit("/", 1)[-1]]
            requested.add(stamp)
            if stamp == first:
                return BrokenResponse()
            if fail_both:
                response = BytesIO(data[:1])
                response.length = len(data)
                return response
            return BytesIO(data)

        with (storage.scratch() as temporary, patch.object(distribution, "CACHE", Path(temporary)),
              patch.object(activities.urllib.request, "urlopen", side_effect=open_response),
              patch.object(distribution, "snapshots", side_effect=lambda _, edition, **__:
                           [(first, set(raid)), (second, set(raid))] if edition == "s" else []),
              patch.object(distribution, "live_gallery", return_value=None),
              patch.object(distribution, "gallery_files", return_value=raid) as gallery):
            result = distribution.resolve(event, "scarlet", 2)
            self.assertEqual(result.provider, "CitrusBolt")
            self.assertEqual(requested, {first, second})
            gallery.assert_not_called()

            fail_both = True
            result = distribution.resolve(event, "scarlet", 2, force_refresh=True)
            self.assertEqual(result.provider, "EventsGallery")
            gallery.assert_called_once()
            path = distribution.cache_path(event, "scarlet", 2)
            before = path.read_bytes()

            def run(work, done, failed):
                done(work())

            gallery.side_effect = KeyError("contentType")
            app = SimpleNamespace(run=run, replies=SimpleQueue(), pending_check=None,
                                  validate_next_cache=lambda: None)
            shown = []
            page = SimpleNamespace(game="scarlet", package_messages={},
                                   accept_package=lambda _, __, package: shown.append(package))
            Application.check_package(app, page, event, (event.key, 2), force_refresh=True)
            self.assertEqual(shown, [result])
            self.assertEqual(page.package_messages[(event.key, 2)], "刷新失败，已保留原配信。")
            self.assertEqual(path.read_bytes(), before)

    def test_provider_fallback_and_missing(self):
        periods = calendar.seed_periods()
        event = next(p for p in periods if p.kind == "raid" and p.start == "2026-05-22")
        # Use a real package with a mocked same-period archive entry.
        raid = load_fixture("raid-13")
        event = replace(event, name="Walking Wake and Iron Leaves")
        with storage.scratch() as temporary, patch.object(distribution, "CACHE", Path(temporary)):
            with (patch.object(distribution, "snapshots", return_value=[]),
                  patch.object(distribution, "gallery_files", return_value=raid)):
                result = distribution.resolve(event, "scarlet", 2)
                self.assertEqual((result.provider, result.status), ("EventsGallery", "可导入"))
                self.assertEqual(distribution.resolve(event, "scarlet", 2, online=False), result)
            with (patch.object(distribution, "snapshots", side_effect=AssertionError("cache hit went online")),
                  patch.object(distribution, "citrus_files", side_effect=AssertionError("cache hit downloaded"))):
                result = distribution.resolve(event, "scarlet", 2)
                self.assertEqual(result.provider, "EventsGallery")
            unverified = replace(event, start="2028-01-01", end="2028-01-02", gallery=())
            with (patch.object(distribution, "snapshots", return_value=[]),
                  patch.object(distribution, "live_gallery", return_value=None)):
                missing = distribution.resolve(unverified, "scarlet", 2)
                self.assertEqual((missing.status, missing.summary, missing.payload), ("暂不可用", "", None))
            with (patch.object(distribution, "snapshots", side_effect=TimeoutError),
                  patch.object(distribution, "live_gallery", side_effect=TimeoutError)):
                self.assertEqual(distribution.resolve(unverified, "scarlet", 2), missing)

    def test_online_lookup_shows_available_only_after_saving_the_zip(self):
        event = calendar.Period("raid", "2025-01-01", "2025-01-02", "Walking Wake and Iron Leaves")
        raid = load_fixture("raid-13")
        key = event.key, 2
        shown = []

        def run(work, done, failed):
            done(work())

        app = SimpleNamespace(run=run, replies=SimpleQueue(), pending_check=None,
                              validate_next_cache=lambda: None)
        page = SimpleNamespace(game="scarlet", package_messages={}, busy=False,
                               accept_package=lambda _, __, package: shown.append(package),
                               package_key=lambda _: key, package_for=lambda _: shown[-1], checking_packages=set())

        with (storage.scratch() as temporary, patch.object(distribution, "CACHE", Path(temporary)),
              patch.object(distribution, "snapshots", return_value=[("stamp", set(raid))]),
              patch.object(distribution, "citrus_files", return_value=raid)):
            path = distribution.cache_path(event, page.game, key[1])
            with patch.object(Path, "replace", side_effect=PermissionError("cache is not writable")) as denied:
                Application.check_package(app, page, event, key)
                self.assertEqual(denied.call_args.args, (path,))
            self.assertEqual(GamePage.event_values(page, event)[2:4], ("暂不可用", "暂不可用"))
            self.assertFalse(path.exists())

            Application.check_package(app, page, event, key, force_refresh=True)
            self.assertEqual(GamePage.event_values(page, event)[2:], ("CitrusBolt", "可导入", "刷新"))
            self.assertEqual(distribution.read_cache(event, page.game, key[1])[1], raid)
            page.busy = True
            self.assertEqual(GamePage.event_values(page, event)[2:], ("CitrusBolt", "可导入", "—"))
            page.checking_packages.add(key)
            self.assertEqual(GamePage.event_values(page, event)[2:], ("正在检查", "正在检查", "…"))

    def test_live_gallery_skips_failed_candidates_and_continues_in_order(self):
        name = "Walking Wake and Iron Leaves"
        period = calendar.Period("raid", "2023-02-28", "2023-03-12", name)
        commit = activities.GALLERY_REVISION
        root = activities.ROOTS["raid"]
        entries = [activities.Activity("raid", number, name, f"{root}/{number:03d} {name}", (), commit)
                   for number in range(1, 8)]
        checked = []
        browsed = []
        downloaded = []
        raid = load_fixture("raid-13")

        def candidate_number(directory):
            return int(directory.removeprefix(root + "/").split()[0])

        def web_directory(revision, directory):
            self.assertEqual(revision, commit)
            number = candidate_number(directory)
            browsed.append(number)
            if number == 4:
                return commit, [{"name": "raid_enemy_array"}]
            return commit, [{"name": file, "contentType": "file"} for file in raid]

        def fetch_files(revision, directory, names):
            self.assertEqual(revision, commit)
            number = candidate_number(directory)
            if names == ["Identifier.txt"]:
                checked.append(number)
                if number == 7:
                    raise OSError("incomplete response")
                dates = {6: b"\xff", 5: b"20230320"}
                return {"Identifier.txt": dates.get(number, b"20230228")}
            downloaded.append(number)
            if number == 3:
                invalid = {**raid, "event_raid_identifier": bytes(4)}
                return {file: invalid[file] for file in names}
            if number == 2:
                raise TimeoutError("payload timed out")
            return {file: raid[file] for file in names}

        with (storage.scratch() as temporary, patch.object(distribution, "CACHE", Path(temporary)),
              patch.object(distribution, "snapshots", return_value=[]),
              patch.object(distribution, "download_gallery_index", return_value=entries),
              patch.object(activities, "web_directory", side_effect=web_directory),
              patch.object(activities, "fetch_files", side_effect=fetch_files),
              self.assertLogs(distribution.logger, level="WARNING") as logged):
            result = distribution.resolve(period, "scarlet", 2)
            self.assertEqual((result.provider, result.number), ("EventsGallery", "001"))
            self.assertEqual(checked, [7, 6, 5, 4, 3, 2, 1])
            self.assertEqual(browsed, [4, 3, 2, 1])
            self.assertEqual(downloaded, [3, 2, 1])
            self.assertEqual(len(logged.records), 6)
            self.assertIn("KeyError: 'contentType'", logged.records[3].getMessage())

    def test_bad_source_indexes_and_linked_candidate_leave_later_archive_available(self):
        name = "Walking Wake and Iron Leaves"
        root = activities.ROOTS["raid"]
        archives = [(f"{root}/{number:03d} {name}/Files", ()) for number in (1, 2)]
        period = calendar.Period("raid", "2023-02-28", "2023-03-12", name, tuple(archives))
        raid = load_fixture("raid-13")
        with (storage.scratch() as temporary, patch.object(distribution, "CACHE", Path(temporary)),
              patch.object(distribution, "snapshots", side_effect=TypeError("Citrus index format")),
              patch.object(distribution, "download_gallery_index", side_effect=KeyError("Gallery index format")),
              patch.object(distribution, "gallery_files", side_effect=[ValueError("linked archive format"), raid]) as fetch,
              self.assertLogs(distribution.logger, level="WARNING") as logged):
            result = distribution.resolve(period, "scarlet", 2, force_refresh=True)
            self.assertEqual((result.provider, result.number), ("EventsGallery", "002"))
            self.assertEqual([call.args[1] for call in fetch.call_args_list], archives)
            self.assertEqual(len(logged.records), 4)

    def test_candidate_cancellation_and_exit_stop_search(self):
        period = calendar.Period("raid", "2023-02-28", "2023-03-12", "Walking Wake")
        candidates = [("2023.02.28-0000", ()), ("2023.03.01-0000", ())]
        for error in (CancelledError(), KeyboardInterrupt()):
            with (self.subTest(error=type(error).__name__), patch.object(distribution, "snapshots", return_value=candidates),
                  patch.object(distribution, "citrus_files", side_effect=error) as fetch):
                with self.assertRaises(type(error)):
                    distribution.resolve(period, "scarlet", 2, force_refresh=True)
                fetch.assert_called_once()

    def test_live_gallery_only_reads_the_requested_kind_at_its_commit(self):
        examples = (("raid", "Walking Wake and Iron Leaves", "raid-13", "a" * 40),
                    ("outbreak", "Pawniard", "outbreak-39", "b" * 40))
        with storage.scratch() as temporary, patch.object(distribution, "CACHE", Path(temporary)):
            for kind, name, fixture, commit in examples:
                with self.subTest(kind=kind):
                    root = activities.ROOTS[kind]
                    entry = f"123 {name}"
                    directory = f"{root}/{entry}"
                    files_dir = f"{directory}/Files"
                    payload = load_fixture(fixture)
                    period = calendar.Period(kind, "2023-02-28", "2023-03-12", name)

                    def web_directory(revision, path):
                        if path == root:
                            self.assertEqual(revision, "master")
                            return commit, [{"name": entry, "path": directory, "contentType": "directory"}]
                        if path == files_dir:
                            self.assertEqual(revision, commit)
                            return commit, [{"name": file, "contentType": "file"} for file in payload]
                        raise TimeoutError("unrelated category unavailable")

                    def fetch_files(revision, path, names):
                        self.assertEqual(revision, commit)
                        if path == directory:
                            self.assertEqual(names, ["Identifier.txt"])
                            return {"Identifier.txt": b"20230228"}
                        self.assertEqual(path, files_dir)
                        return {file: payload[file] for file in names}

                    with (patch.object(distribution, "snapshots", return_value=[]),
                          patch.object(activities, "web_directory", side_effect=web_directory) as browse,
                          patch.object(activities, "fetch_files", side_effect=fetch_files)):
                        result = distribution.resolve(period, "scarlet", 2)
                        self.assertEqual((result.provider, result.number), ("EventsGallery", "123"))
                        self.assertEqual([call.args for call in browse.call_args_list],
                                         [("master", root), (commit, files_dir)])

    def test_local_validation_and_legacy_cache(self):
        event = calendar.Period("raid", "2026-12-04", "2027-01-07", "Walking Wake and Iron Leaves")
        raid = load_fixture("raid-13")
        with (storage.scratch() as temporary, patch.object(distribution, "CACHE", Path(temporary)),
              patch.object(activities, "request", side_effect=AssertionError("valid cache went online"))):
            for game, provider in (("scarlet", "CitrusBolt"), ("violet", "EventsGallery")):
                path = distribution.cache_path(event, game, 2)
                with zipfile.ZipFile(path, "w") as archive:
                    archive.writestr("source.json", json.dumps({
                        "provider": provider, "number": "", "digest": distribution.digest(raid),
                    }))
                    for name, data in raid.items():
                        archive.writestr(name, data)
                legacy, _ = distribution.read_cache(event, game, 2)
                self.assertNotIn("summary", legacy)
                result = distribution.resolve(event, game, 2, online=False)
                summary = replace(distribution.resolve(event, game, 2, online=False), payload=None)
                self.assertEqual((summary.status, summary.provider, summary.summary),
                                 ("可导入", provider, result.summary))
                self.assertIsNone(summary.payload)
                self.assertEqual(distribution.prepare_payload(event, game, 2, summary), raid)
                self.assertFalse(distribution.resolve(event, game, 1, online=False).ready)
                path.write_bytes(b"corrupt")
                self.assertFalse(distribution.resolve(event, game, 2, online=False).ready)
                with self.assertRaises(distribution.InvalidCachedDistribution):
                    distribution.prepare_payload(event, game, 2, summary)

    def test_corrupt_zip_member_triggers_ordinary_cache_recovery(self):
        event = calendar.Period("raid", "2025-01-01", "2025-01-02", "Walking Wake and Iron Leaves")
        raid = load_fixture("raid-13")
        stamp = "2025.01.01-0000"
        name = "raid_enemy_array"
        with storage.scratch() as temporary, patch.object(distribution, "CACHE", Path(temporary)):
            distribution.cache_put(event, "scarlet", 2, distribution.Distribution("可导入", "CitrusBolt", payload=raid))
            path = distribution.cache_path(event, "scarlet", 2)
            with zipfile.ZipFile(path) as archive:
                header = archive.getinfo(name).header_offset
            damaged = bytearray(path.read_bytes())
            filename_size, extra_size = unpack_from("<HH", damaged, header + 26)
            # Leave the ZIP directory intact and invalidate the member's first DEFLATE block.
            damaged[header + 30 + filename_size + extra_size] |= 0b110
            path.write_bytes(damaged)
            with zipfile.ZipFile(path) as archive, self.assertRaises(ZlibError):
                archive.read(name)

            with patch.object(activities, "request", side_effect=OSError("offline")):
                self.assertEqual(distribution.resolve(event, "scarlet", 2).status, "暂不可用")
            self.assertEqual(path.read_bytes(), damaged)

            index = {"raid": {stamp: set(raid)}, "outbreak": {}}
            with (patch.object(distribution, "download_history", return_value=index) as history,
                  patch.object(distribution, "citrus_files", return_value=raid) as fetch):
                distribution.history("s")
                repaired = distribution.resolve(event, "scarlet", 2)
                history.assert_called_once_with("s")
                fetch.assert_called_once()
            self.assertEqual(repaired.status, "可导入")
            self.assertEqual(distribution.read_cache(event, "scarlet", 2)[1], raid)
            with patch.object(activities, "request") as request:
                self.assertEqual(distribution.resolve(event, "scarlet", 2), repaired)
                request.assert_not_called()

    def test_forced_refresh_replaces_only_after_online_validation(self):
        event = calendar.Period("raid", "2025-01-01", "2025-01-02", "Walking Wake and Iron Leaves")
        raid = load_fixture("raid-13")
        with (storage.scratch() as temporary, patch.object(distribution, "CACHE", Path(temporary)),
              patch.object(distribution, "snapshots", return_value=[("stamp", set(raid))]) as snapshots,
              patch.object(distribution, "citrus_files", return_value=raid) as fetch,
              patch.object(distribution, "live_gallery", return_value=None)):
            original = distribution.cache_put(event, "scarlet", 2,
                                               distribution.Distribution("可导入", "EventsGallery", payload=raid))
            path = distribution.cache_path(event, "scarlet", 2)
            before = path.read_bytes()
            broken = {**raid, "event_raid_identifier": bytes(4)}
            fetch.return_value = broken
            self.assertFalse(distribution.resolve(event, "scarlet", 2, force_refresh=True).ready)
            self.assertEqual(path.read_bytes(), before)
            self.assertTrue(distribution.resolve(event, "scarlet", 2, online=False).ready)
            self.assertIs(snapshots.call_args.kwargs["fresh"], True)
            fetch.return_value = raid
            result = distribution.resolve(event, "scarlet", 2, force_refresh=True)
            self.assertEqual((result.provider, result.checksum), ("CitrusBolt", original.checksum))
            self.assertEqual(distribution.resolve(event, "scarlet", 2, online=False), result)

    def test_full_period_search_skips_nonmatching_snapshots_and_stops_at_first_match(self):
        event = calendar.Period("raid", "2026-12-01", "2026-12-04", "Walking Wake and Iron Leaves")
        raid = load_fixture("raid-13")
        overlap = load_fixture("raid-82")
        stamps = ["2026.11.30-2200", "2026.12.01-0030", "2026.12.01-1200", "2026.12.02-0030",
                  "2026.12.03-0030", "2026.12.04-0030", "2026.12.05-0030"]
        index = {"raid": {stamp: set(raid) for stamp in stamps}}
        expected = [stamps[2], stamps[1], stamps[3], stamps[4], stamps[5]]

        with (storage.scratch() as temporary, patch.object(distribution, "CACHE", Path(temporary)),
              patch.object(distribution, "download_history", return_value=index),
              patch.object(distribution, "citrus_files", side_effect=[KeyError("format"), overlap, overlap, raid]) as fetch):
            self.assertEqual([stamp for stamp, _ in distribution.snapshots(event, "s")], expected)
            self.assertTrue(distribution.resolve(event, "scarlet", 2).ready)
            self.assertEqual([call.args[2] for call in fetch.call_args_list], expected[:4])
            fetch.reset_mock(side_effect=True)
            fetch.side_effect = [overlap, overlap, overlap, overlap, raid]
            self.assertTrue(distribution.resolve(event, "scarlet", 2, force_refresh=True).ready)
            self.assertEqual([call.args[2] for call in fetch.call_args_list], expected)

    def test_file_download_limit_is_shared(self):
        barrier = Barrier(4)
        lock = Lock()
        active = 0
        peak = 0

        def request(url, _):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            barrier.wait(timeout=5)
            with lock:
                active -= 1
            return url.encode()

        names = {"a", "b", "c", "d"}
        with patch.object(activities, "request", side_effect=request), ThreadPoolExecutor(2) as callers:
            batches = list(callers.map(lambda base: activities.fetch_named_files(base, names), ("s/", "v/")))
        self.assertEqual(peak, 4)
        self.assertEqual(batches, [{name: (base + name).encode() for name in names} for base in ("s/", "v/")])

    def test_incomplete_download_cannot_create_cache(self):
        event = calendar.Period("raid", "2025-01-01", "2025-01-02", "Walking Wake")
        names = next(distribution.file_sets("raid", 2))

        def request(url, _):
            if url.endswith("/"):
                return "".join(f'<a href="{name}">{name}</a>' for name in names).encode()
            if "raid_enemy" in url:
                raise OSError("download failed")
            return b"file"

        with (storage.scratch() as temporary, patch.object(distribution, "CACHE", Path(temporary)),
              patch.object(distribution, "snapshots",
                           side_effect=lambda _, edition, **__:
                           [("2025.01.01-0000", set())] if edition == "s" else []),
              patch.object(distribution, "live_gallery", return_value=None),
              patch.object(activities, "request", side_effect=request)):
            result = distribution.resolve(event, "scarlet", 2)
            self.assertFalse(result.ready)
            self.assertFalse(distribution.cache_path(event, "scarlet", 2).exists())

    def test_raid_preview_uses_encounter_file_while_other_files_download(self):
        event = calendar.Period("raid", "2023-02-27", "2023-03-12", "Walking Wake and Iron Leaves")
        raid = load_fixture("raid-13")
        ready = Event()
        previews = []

        def publish(summary):
            if summary:
                previews.append(summary)
                ready.set()

        def request(url, _):
            name = url.rsplit("/", 1)[-1]
            if name != "raid_enemy_array":
                self.assertTrue(ready.wait(timeout=5), "raid preview waited for the other files")
            return raid[name]

        with (storage.scratch() as temporary, patch.object(distribution, "CACHE", Path(temporary)),
              patch.object(distribution, "snapshots", return_value=[("2023.02.27-0930", set(raid))]),
              patch.object(activities, "request", side_effect=request) as requests):
            result = distribution.resolve(event, "violet", 2, publish_preview=publish)
            self.assertTrue(result.ready)
            self.assertEqual(previews, [result.summary])
            self.assertEqual(requests.call_count, len(raid))

    def test_cached_zip_validation_runs_before_the_backup(self):
        event = calendar.Period("raid", "2023-02-28", "2023-03-12", "Walking Wake and Iron Leaves")
        raid = load_fixture("raid-13")
        with storage.scratch() as temporary:
            root = Path(temporary)
            directory = root / "save"
            directory.mkdir()
            main_file = directory / "main"
            main_file.write_bytes(b"original save")
            backup = root / "backup"
            page = SimpleNamespace(
                game="violet", snapshot=SimpleNamespace(revision=2), activity_status=None,
                selected_event=lambda: event, backup_ready=lambda: True, checking_packages=set(),
                package_key=lambda _: (event.key, 2), package_for=lambda _: package,
                write_operation=lambda _, operation, **options: storage.transaction(
                    directory, backup, "violet", operation, prepare=options["prepare"]),
            )

            real_helper = storage.helper

            def inspect_fixture(command, *arguments):
                if command == "inspect":
                    return {"game": "violet", "revision": 2}
                return real_helper(command, *arguments)

            with (patch.object(distribution, "CACHE", root / "packages"),
                  patch.object(storage, "ensure_emulator_closed"),
                  patch.object(storage, "helper", side_effect=inspect_fixture)):
                package = distribution.cache_put(event, "violet", 2, distribution.Distribution(
                    "可导入", "EventsGallery", payload=raid))
                self.assertTrue(package.checksum)
                cache_file = distribution.cache_path(event, "violet", 2)
                cache_file.write_bytes(b"broken ZIP")
                with self.assertRaises(distribution.InvalidCachedDistribution):
                    GamePage.apply_event(page)
            self.assertFalse(backup.exists())
            self.assertEqual(main_file.read_bytes(), b"original save")


if __name__ == "__main__":
    main()
