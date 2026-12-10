"""Exercise ZIP controls and feedback with Tk and isolated save directories."""

from datetime import datetime
from pathlib import Path
import tkinter as tk
from unittest import TestCase
from unittest.mock import patch
import zipfile

from pkevents import storage, ui


class SavePageTests(TestCase):
    def setUp(self):
        try:
            root = self.window = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display unavailable: {error}")
        self.addCleanup(root.destroy)
        self.folder = Path(self.enterContext(storage.scratch())).resolve()
        self.save = self.folder / "save folder"
        self.save.mkdir()
        self.backup = self.folder / "backup folder"
        self.backup.mkdir()
        with (patch.object(ui, "DATA", self.folder),
              patch.object(ui.Application, "start"),
              patch.object(ui.Application, "poll"),
              patch.object(ui.calendar, "cached", return_value=([], "")),
              patch.object(ui.distribution, "CACHE", self.folder / "packages")):
            self.app = ui.Application(root)
            root.update()
        self.addCleanup(self.app.pool.shutdown)
        self.addCleanup(self.app.scan_pool.shutdown)
        self.page = self.app.pages["scarlet"]
        sync = patch.object(self.app, "run", side_effect=self.run_synchronously)
        sync.start()
        self.addCleanup(sync.stop)
        for name, replacement in (("ensure_emulator_closed", None), ("read_inventory", [])):
            override = patch.object(storage, name, return_value=replacement)
            override.start()
            self.addCleanup(override.stop)
        self.saved_encounters = {"raid": [], "outbreak": []}
        inspect = patch.object(storage, "inspect_main", side_effect=self.inspect_main)
        inspect.start()
        self.addCleanup(inspect.stop)

    @staticmethod
    def run_synchronously(operation, success, failure, **_):
        try:
            result = operation()
        except Exception as error:
            failure(error)
        else:
            success(result)

    def inspect_main(self, data, *, include_activities=False):
        if data != b"valid scarlet":
            raise storage.UserError("main 的完整性检查失败。")
        info = {"game": "scarlet", "revision": 2}
        if include_activities:
            info["activities"] = self.saved_encounters.copy()
        return info

    def configure_directories(self):
        self.page.save_path.set(str(self.save))
        self.page.backup_path.set(str(self.backup))

    def test_export_uses_configured_backup_directory_without_reading(self):
        page = self.page
        buttons = (page.export_button, page.restore_button)
        for button in (page.reload_button, page.apply_button, page.bag_save):
            self.assertEqual(self.find_feedback(button).cget("text"), "请选择存档目录。")
        for save, backup, hint in (("", "", "请选择存档目录和备份目录。"),
                                   (str(self.save), "", "请选择备份目录。"),
                                   ("", str(self.backup), "请选择存档目录。")):
            page.save_path.set(save)
            page.backup_path.set(backup)
            self.assertTrue(all(button.instate(["disabled"]) for button in buttons))
            self.assertEqual(page.zip_hint.get(), hint)
        self.configure_directories()
        self.assertTrue(all(button.instate(["!disabled"]) for button in buttons))
        self.assertEqual(page.zip_hint.get(), "")
        export = self.folder / "exports"
        export.mkdir()
        (self.save / "main").write_bytes(b"valid scarlet")
        with patch.object(ui.filedialog, "askdirectory", side_effect=(str(export), str(self.backup))) as choose:
            page.export_button.invoke()
            self.assertEqual(page.zip_status.get(), "ZIP 已导出。")
            self.assertIsNone(page.snapshot)
            self.assertEqual(page.save_info.get(), "")
            result, = export.iterdir()
            with zipfile.ZipFile(result) as archive:
                self.assertEqual(archive.read("main"), b"valid scarlet")
            (self.save / "main").write_bytes(b"damaged")
            with patch.object(ui.messagebox, "showerror") as error:
                page.export_button.invoke()
            self.assertEqual(page.zip_status.get(), "ZIP 导出失败。")
            self.assertIn("完整性检查失败", error.call_args.args[1])
        self.assertEqual([call.kwargs["initialdir"] for call in choose.call_args_list], [str(self.backup)] * 2)
        self.assertEqual(page.backup_path.get(), str(self.backup))
        self.assertEqual(storage.read_json(self.app.settings_file, {})["scarlet"]["save"], "")

    def test_zip_buttons_validate_pasted_directories_and_recheck_on_click(self):
        page = self.page
        file = self.folder / "not-a-directory"
        file.touch()
        buttons = (page.export_button, page.restore_button)
        for bad_path, message in ((self.folder / "missing", "不存在或不可访问。"), (file, "须为文件夹。")):
            for index, label in enumerate(("存档目录", "备份目录")):
                with self.subTest(path=bad_path, label=label):
                    self.configure_directories()
                    field = (page.save_path, page.backup_path)[index]
                    field.set(str(bad_path))
                    self.assertTrue(all(button.instate(["disabled"]) for button in buttons))
                    self.assertEqual(page.zip_hint.get(), f"{label}{message}")

        page.save_path.set(str(file))
        page.backup_path.set("")
        self.assertEqual(page.zip_hint.get(), "存档目录须为文件夹。请选择备份目录。")

        page.save_path.set("")
        page.backup_path.set("")
        clipboard = iter((f'"{self.save}"', f'"{self.backup}"'))
        self.window.tk.call("rename", "::tk::GetSelection", "::tk::GetSelectionTestOriginal")
        self.window.tk.createcommand("::tk::GetSelection", lambda *_: next(clipboard))
        try:
            for entry in page.path_entries:
                entry.event_generate("<<Paste>>")
        finally:
            self.window.tk.deletecommand("::tk::GetSelection")
            self.window.tk.call("rename", "::tk::GetSelectionTestOriginal", "::tk::GetSelection")
        self.assertEqual((page.save_path.get(), page.backup_path.get()), (str(self.save), str(self.backup)))
        self.assertTrue(all(button.instate(["!disabled"]) for button in buttons))
        self.assertEqual(page.zip_hint.get(), "")
        self.assertIsNone(page.snapshot)
        with patch.object(ui.messagebox, "showerror") as error:
            page.reload_button.invoke()
        self.assertIn("缺少可用的 main 文件", error.call_args.args[1])

        self.backup.rmdir()
        with patch.object(ui.filedialog, "askdirectory") as choose:
            page.export_button.invoke()
        choose.assert_not_called()
        self.assertIn("备份目录不存在", page.zip_hint.get())
        self.assertTrue(all(button.instate(["disabled"]) for button in buttons))

    def test_restore_works_after_a_failed_read_and_separates_feedback(self):
        page = self.page
        self.configure_directories()
        previous = self.folder / "last-good-save"
        previous.mkdir()
        (previous / "main").write_bytes(b"valid scarlet")
        with patch.object(ui.filedialog, "askdirectory", return_value=str(previous)):
            page.browse_buttons[0].invoke()
        self.assertEqual(storage.read_json(self.app.settings_file, {})["scarlet"]["save"], str(previous))
        page.save_path.set(str(self.save))
        page.remember()
        original = b"damaged"
        (self.save / "main").write_bytes(original)
        source = self.folder / "incoming.zip"
        with zipfile.ZipFile(source, "w") as archive:
            archive.writestr("main", b"valid scarlet")
        with patch.object(ui.messagebox, "showerror"):
            page.reload_button.invoke()
        self.assertEqual(page.save_info.get(), "无法读取存档。")
        self.assertEqual(storage.read_json(self.app.settings_file, {})["scarlet"]["save"], str(previous))
        self.assertIsNone(page.snapshot)
        self.assertTrue(page.restore_button.instate(["!disabled"]))
        with (patch.object(ui.filedialog, "askopenfilename", return_value=str(source)) as choose,
              patch.object(ui.messagebox, "askyesno", side_effect=(False, True)) as confirm):
            page.restore_button.invoke()
            self.assertEqual((self.save / "main").read_bytes(), original)
            self.assertEqual(page.zip_status.get(), "已取消恢复。")
            self.assertEqual(page.save_info.get(), "无法读取存档。")
            page.restore_button.invoke()
        self.assertIn(str(self.save), confirm.call_args.args[1])
        self.assertEqual([call.kwargs["initialdir"] for call in choose.call_args_list], [str(self.backup)] * 2)
        self.assertEqual(page.zip_status.get(), "存档已恢复。")
        self.assertEqual(page.save_info.get(), "存档已读取。")
        self.assertEqual((self.save / "main").read_bytes(), b"valid scarlet")
        self.assertEqual(storage.read_json(self.app.settings_file, {})["scarlet"]["save"], str(previous))
        safety_copy, = self.backup.iterdir()
        with zipfile.ZipFile(safety_copy) as archive:
            self.assertEqual(archive.read("main"), original)
        page.reload_button.invoke()
        self.assertEqual(storage.read_json(self.app.settings_file, {})["scarlet"]["save"], str(self.save))

    def test_activity_and_bag_buttons_report_to_their_own_groups(self):
        page = self.page
        self.configure_directories()
        (self.save / "main").write_bytes(b"valid scarlet")
        period = ui.calendar.Period("raid", "2026-01-01", "2026-01-02", "Activity", (), "")
        self.app.events = [period]
        item = {"id": 1, "name": "Ball", "english": "Ball", "pouch": "Balls",
                "count": 1, "editable": True, "addOnly": False, "max": 999}
        page.accept_read((storage.inspect_save(self.save, "scarlet"), [item]))
        page.event_list.selection_set(period.key)
        page.packages[page.package_key(period)] = ui.distribution.Distribution("可导入", summary="Activity")
        page.present_selection()

        def write_activity(*_, **__):
            if not self.saved_encounters["raid"]:
                self.saved_encounters["raid"] = [{"stars": 7, "name": "喷火龙"}]
            else:
                self.saved_encounters["raid"] = []

        with (patch.object(storage, "transaction", side_effect=write_activity) as write,
              patch.object(storage, "read_inventory", return_value=[item]),
              patch.object(ui.messagebox, "askyesno", return_value=True)):
            page.apply_button.invoke()
            self.assertEqual(page.activity_status.get(), "活动已保存。")
            self.assertEqual(page.clear_status.get(), "")
            self.assertEqual(page.saved_activity_view.summary, "当前存档：【帕底亚】7星喷火龙")
            page.clear_button.invoke()
            self.assertEqual(page.clear_status.get(), "团体战活动已清除。")
            self.assertEqual(page.activity_status.get(), "活动已保存。")
            self.assertEqual(page.saved_activity_view.summary, "当前存档：无活动")
            page.stage_item(item, 2)
            self.assertEqual(page.draft_count.get(), "1 项待保存")
            page.bag_save.invoke()
            self.assertEqual(page.bag_status.get(), "背包已保存。")
            self.assertEqual(page.draft_count.get(), "0 项待保存")
        self.assertEqual(write.call_count, 3)

    def test_saved_activity_and_selected_encounters_are_independent(self):
        page = self.page
        raid = ui.calendar.Period("raid", "2026-01-01", "2026-01-02", "Raid", (), "说明")
        outbreak = ui.calendar.Period("outbreak", "2026-01-01", "2026-01-02", "Outbreak")
        self.app.events = [raid, outbreak]
        self.configure_directories()
        (self.save / "main").write_bytes(b"valid scarlet")
        self.saved_encounters.update(raid=None, outbreak=[{"region": "北上乡", "name": "皮卡丘"}])
        page.render_activities()
        self.assertEqual(page.saved_activity_view.summary, "当前存档：未读取")
        self.assertEqual(page.details_view.winfo_manager(), "grid")
        self.assertFalse(page.details_view.summary)
        page.reload_button.invoke()
        self.assertTrue(page.inventory_ready)
        self.assertEqual(page.saved_activity_view.summary, "当前存档：无法识别")

        package = ui.distribution.Distribution("可导入", "EventsGallery", "【帕底亚】7星喷火龙", "123")
        key = page.package_key(raid)
        page.packages[key] = package
        page.event_list.selection_set(raid.key)
        page.present_selection()
        self.assertEqual(page.details_view.summary, "所选活动：【帕底亚】7星喷火龙")
        with patch.object(ui.distribution, "resolve", side_effect=[ui.distribution.Distribution("暂不可用"), package]):
            self.app.check_package(page, raid, key, force_refresh=True)
        self.assertEqual(page.details_view.summary, "所选活动：【帕底亚】7星喷火龙")
        self.assertTrue(page.apply_button.instate(["!disabled"]))

        page.kind.set("outbreak")
        page.change_kind()
        self.assertEqual(page.saved_activity_view.summary, "当前存档：【北上乡】皮卡丘")
        self.assertFalse(page.details_view.summary)
        page.save_path.set(str(self.folder))
        self.assertEqual(page.saved_activity_view.summary, "当前存档：未读取")
        page.save_path.set(str(self.save))
        page.accept_after_write(self.save, None)
        page.update_buttons()
        self.assertEqual(page.saved_activity_view.summary, "当前存档：未读取")
        self.assertEqual(page.save_info.get(), "请重新读取存档。")

    def test_activity_headings_align_and_selection_keeps_list_height(self):
        page = self.page
        period = ui.calendar.Period("outbreak", "2026-01-01", "2026-01-02", "大量出现")
        self.app.events = [period]
        self.configure_directories()
        (self.save / "main").write_bytes(b"valid scarlet")
        page.kind.set("outbreak")
        page.change_kind()
        page.reload_button.invoke()
        key = page.package_key(period)
        short = "【帕底亚】皮丘"
        long = ("【帕底亚】吃吼霸、米立龙、米立龙（下垂姿势）、轻身鳕、可达鸭、呆呆兽；"
                "【北上乡】野蛮鲈鱼（白色）、丑丑鱼、鲤鱼王、暴鲤龙、巨翅飞鱼；"
                "【蓝莓学园】拉普拉斯、西狮海壬、具甲武者、宝石海星、胆小虫、巨钳螳螂")

        header = page.saved_activity_view.master
        kinds, = header.grid_slaves(row=0, column=0)
        calendar_status = page.calendar_status

        def positions():
            self.window.update_idletasks()
            return (page.event_list.winfo_height(), page.details_view.winfo_height(),
                    page.clear_button.winfo_rooty(), page.apply_button.winfo_rooty())

        for size in ("1010x735", "780x670"):
            with self.subTest(window=size):
                self.window.geometry(size)
                page.saved_activity_view.set_summary(f"当前存档：{long}")
                page.catalog_state("刷新成功 12-10 14:30。")
                self.window.update_idletasks()
                self.assertEqual(page.saved_activity_view.winfo_rootx(), kinds.winfo_rootx())
                self.assertEqual(page.saved_activity_view.winfo_rooty(), calendar_status.winfo_rooty())
                self.assertLess(page.saved_activity_view.winfo_rootx() + page.saved_activity_view.winfo_width(),
                                calendar_status.winfo_rootx())
                self.assertLess(kinds.winfo_rooty(), page.saved_activity_view.winfo_rooty())
                status_height = calendar_status.winfo_height()
                calendar_baseline = positions()
                for message, details in (
                    ("刷新中…", ""),
                    ("部分页面刷新失败 12-10 14:30。", "2025 年：连接超时"),
                    ("刷新失败 12-10 14:30。", "当前页：连接超时\n" * 5),
                    ("刷新成功 12-10 14:30。", ""),
                ):
                    page.catalog_state(message, details)
                    self.assertEqual(positions(), calendar_baseline)
                    self.assertEqual(calendar_status.winfo_height(), status_height)
                    self.assertEqual(calendar_status.cget("text"), message)
                    self.assertLessEqual(page.saved_activity_view.text_font.measure(message) + 4,
                                         calendar_status.winfo_width())
                self.assertEqual(len(page.saved_activity_view.cget("text").splitlines()), 2)
                page.update_buttons()

                baseline = positions()
                self.assertEqual(page.activity_hint.get(), "请选择活动。")
                self.assertFalse(page.details_view.cget("text").strip())
                page.packages.pop(key, None)
                page.event_list.selection_set(period.key)
                page.checking_packages.add(key)
                page.present_selection()
                self.assertEqual(positions(), baseline)
                self.assertFalse(page.details_view.cget("text").strip())

                page.checking_packages.remove(key)
                for summary, truncated in ((short, False), (long, True)):
                    page.packages[key] = ui.distribution.Distribution("可导入", summary=summary)
                    page.present_selection()
                    self.assertEqual(positions(), baseline)
                    displayed = page.details_view.cget("text")
                    self.assertNotIn("\n", displayed)
                    self.assertEqual(displayed.endswith("…"), truncated)
                    self.assertLessEqual(page.details_view.text_font.measure(displayed),
                                         page.details_view.winfo_width() - 2)
                    full = f"所选活动：{summary}"
                    if truncated:
                        self.assertTrue(full.startswith(displayed.removesuffix("…")))
                    else:
                        self.assertEqual(displayed, full)
                    self.assertEqual(page.activity_hint.get(), "")

                page.event_list.selection_remove(period.key)
                page.present_selection()
                self.assertEqual(positions(), baseline)
                self.assertFalse(page.details_view.cget("text").strip())

    def test_calendar_refresh_uses_completion_time_and_keeps_errors_in_details(self):
        page = self.page
        previous = "2026-12-07 22:48"
        self.app.last_refresh = previous
        event = ui.calendar.Period("raid", "2026-12-10", "2026-12-11", "团体战")
        errors = {"当前页": "连接超时", "2024 年": "连接失败", "2025 年": "请求超时"}
        cases = (
            (ui.calendar.RefreshResult([event], previous, errors, False), "刷新失败", previous),
            (ui.calendar.RefreshResult([event], previous, errors, True), "部分页面刷新失败", previous),
            (ui.calendar.RefreshResult([], "", errors, False), "刷新失败", ""),
            (ui.calendar.RefreshResult([event], "2026-12-10 14:29", {}, True),
             "刷新成功", "2026-12-10 14:29"),
        )
        for index, (result, outcome, last_full) in enumerate(cases):
            with self.subTest(outcome=outcome, cached=bool(result.periods)):
                def refresh(*_):
                    self.assertEqual(page.calendar_status.cget("text"), "刷新中…")
                    self.assertTrue(page.refresh_button.instate(["disabled"]))
                    self.assertFalse(page.calendar_details_button.winfo_manager())
                    return result

                with (patch.object(ui.calendar, "refresh", side_effect=refresh),
                      patch.object(ui, "datetime") as clock,
                      patch.object(ui.messagebox, "showinfo") as show,
                      patch.object(self.app, "validate_next_cache")):
                    clock.now.return_value = datetime(2026, 12, 10, 14, 30 + index)
                    self.app.refresh(retry=index > 0)
                    self.window.update_idletasks()
                    for game_page in self.app.pages.values():
                        self.assertEqual(game_page.calendar_status.cget("text"), f"{outcome} 12-10 14:{30 + index}。")
                    self.assertEqual(self.app.last_refresh, last_full)
                    self.assertEqual(self.app.events, result.periods)
                    self.assertTrue(page.refresh_button.instate(["!disabled"]))
                    self.assertEqual(bool(page.calendar_details_button.winfo_manager()), bool(result.failures))
                    show.assert_not_called()
                    if result.failures:
                        page.calendar_details_button.invoke()
                        show.assert_called_once_with(
                            "日历刷新详情",
                            f"当前页：连接超时\n2024 年：连接失败\n2025 年：请求超时\n\n上次完整刷新时间：{last_full or '暂无'}",
                            parent=page.frame,
                        )

    def test_activity_summary_wraps_and_uses_only_the_height_needed(self):
        window = tk.Toplevel(self.window)
        self.addCleanup(window.destroy)
        initial_scaling = self.window.tk.call("tk", "scaling")
        self.addCleanup(self.window.tk.call, "tk", "scaling", initial_scaling)
        self.window.tk.call("tk", "scaling", 2.0)
        label = ui.ActivitySummary(window)
        label.pack(fill="x")
        text = "当前存档：【帕底亚】吃吼霸、米立龙、轻身鳕、可达鸭、呆呆兽；【北上乡】野蛮鲈鱼（白色）、丑丑鱼；【蓝莓学园】拉普拉斯"
        label.set_summary(text)
        full_width = label.text_font.measure(text) + 12
        single_line_height = None
        for width, lines, truncated in ((full_width, 1, False), (full_width * 2 // 3, 2, False),
                                        (full_width // 3, 2, True), (full_width, 1, False)):
            with self.subTest(width=width):
                window.geometry(f"{width}x120")
                window.update()
                displayed = label.cget("text")
                self.assertEqual(len(displayed.splitlines()), lines)
                self.assertEqual(displayed.endswith("…"), truncated)
                if not truncated:
                    self.assertEqual(displayed.replace("\n", ""), text)
                self.assertTrue(all(label.text_font.measure(line) <= label.winfo_width() - 2
                                    for line in displayed.splitlines()))
                if single_line_height is None:
                    single_line_height = label.winfo_height()
                elif lines == 1:
                    self.assertEqual(label.winfo_height(), single_line_height)
                else:
                    self.assertGreater(label.winfo_height(), single_line_height)

    def test_activity_refresh_feedback_and_clickable_rows(self):
        page = self.page
        periods = [ui.calendar.Period("raid", f"2026-01-{day:02}", f"2026-01-{day:02}", f"Activity {day}", (), "")
                   for day in range(1, 26)]
        self.app.events = periods
        page.render_activities()
        page.catalog_state("刷新成功 12-10 14:30。")
        self.window.update()
        view = page.event_list
        view.yview_moveto(0)
        self.window.update()

        feedback = page.calendar_status
        self.assertEqual(feedback.cget("text"), "刷新成功 12-10 14:30。")
        self.assertEqual(self.right_edge(feedback), self.right_edge(page.refresh_button))
        self.assertGreaterEqual(feedback.winfo_rooty(), page.refresh_button.winfo_rooty() + page.refresh_button.winfo_height())

        period = periods[0]
        link = page.refresh_links[period.key]
        self.assertEqual(str(link.cget("foreground")), ui.ACCENT_BLUE)
        self.assertEqual(str(link.cget("cursor")), "hand2")
        self.assertEqual((link.winfo_x(), link.winfo_y(), link.winfo_width(), link.winfo_height()),
                         view.bbox(period.key, "refresh"))
        with patch.object(self.app, "check_package") as check:
            x, y = link.winfo_width() // 2, link.winfo_height() // 2
            link.event_generate("<Button-1>", x=x, y=y, rootx=link.winfo_rootx() + x, rooty=link.winfo_rooty() + y)
            self.window.update()
            check.assert_called_once_with(page, period, page.package_key(period), force_refresh=True)
        self.assertNotIn(period.key, page.refresh_links)
        self.assertEqual(view.set(period.key, "refresh"), "…")

        page.refresh_links[periods[1].key].event_generate("<MouseWheel>", delta=-120)
        self.window.update()
        self.assertGreater(view.yview()[0], 0)
        view.yview_moveto(1)
        self.window.update()
        self.assertNotIn(periods[1].key, page.refresh_links)
        self.assertIn(periods[-1].key, page.refresh_links)
        page.set_save_busy(True)
        self.window.update()
        self.assertEqual(page.refresh_links, {})
        self.assertEqual(view.set(periods[-1].key, "refresh"), "—")

    def test_refresh_styles_bottom_row_when_partially_visible(self):
        page = self.page
        self.app.events = [ui.calendar.Period("raid", f"2026-01-{day:02}", f"2026-01-{day:02}", str(day), (), "")
                           for day in range(1, 26)]
        page.render_activities()
        view = page.event_list
        self.window.update()
        view.yview_moveto(0)
        self.window.update()
        _, top, _, row_height = view.bbox(view.get_children()[0], "refresh")
        target_height = top + 7 * row_height + 3 * row_height // 4
        height = self.window.winfo_height() + target_height - view.winfo_height()
        self.window.geometry(f"1010x{height}")
        self.window.update()

        for position in (0, 0.2, 0.6):
            with self.subTest(position=position):
                view.yview_moveto(position)
                self.window.update()
                rows = view.get_children()
                bottom_row = rows[round(view.yview()[1] * len(rows))]
                bounds = view.bbox(bottom_row, "refresh")
                self.assertTrue(bounds)
                _, y, _, row_height = bounds
                self.assertLess(y, view.winfo_height())
                self.assertGreater(y + row_height, view.winfo_height())
                link = page.refresh_links[bottom_row]
                self.assertEqual(str(link.cget("foreground")), ui.ACCENT_BLUE)
                self.assertEqual(link.cget("style"), "ActivityRefresh.TLabel")
                self.assertEqual((link.winfo_x(), link.winfo_y(), link.winfo_width(), link.winfo_height()), bounds)

    def test_feedback_wraps_below_its_own_button_group(self):
        page = self.page
        self.configure_directories()
        long_message = "用于检查按钮组反馈的长消息，需要在各自的区域内自动换行。" * 3
        page.save_info_path = self.save
        pairs = (
            (page.activity_page, page.export_button, page.reload_button, page.zip_status, page.save_info),
            (page.activity_page, page.clear_button, page.apply_button, page.clear_status, page.activity_status),
            (page.bag_page, page.undo_button, page.bag_save, page.draft_count, page.bag_status),
        )
        # Measure at simulated 100%, 150%, and 200% font scaling.
        for width, height, dpi in ((1010, 735, 96), (780, 670, 96), (780, 670, 144), (780, 670, 192)):
            with self.subTest(width=width, height=height, dpi=dpi):
                self.window.tk.call("tk", "scaling", dpi / 72)
                self.window.geometry(f"{width}x{height}")
                for tab, left, right, left_status, right_status in pairs:
                    page.tabs.select(tab)
                    self.window.update()
                    left_status.set(long_message)
                    right_status.set(long_message)
                    self.window.update()
                    left_label = self.find_feedback(left)
                    right_label = self.find_feedback(right)
                    self.assertTrue(left_label.winfo_ismapped())
                    self.assertTrue(right_label.winfo_ismapped())
                    self.assertEqual(left_label.winfo_rootx(), left.winfo_rootx())
                    self.assertEqual(self.right_edge(right_label), self.right_edge(right))
                    self.assertLessEqual(self.right_edge(left_label), right_label.winfo_rootx())
                    for label, button in ((left_label, left), (right_label, right)):
                        self.assertGreaterEqual(label.winfo_rooty(), button.winfo_rooty() + button.winfo_height())
                        self.assertEqual(label.cget("text"), long_message)
                        self.assertEqual(int(label.cget("wraplength")), label.winfo_width())
                    left_status.set("")
                    right_status.set("")

    @staticmethod
    def find_feedback(button):
        group = button.master
        labels = [child for child in group.winfo_children() if child.winfo_class() == "TLabel"]
        if not labels:
            labels = [child for child in group.master.winfo_children() if child.winfo_class() == "TLabel"]
        label, = labels
        return label

    @staticmethod
    def right_edge(widget):
        return widget.winfo_rootx() + widget.winfo_width()
