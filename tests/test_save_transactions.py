"""Exercise backup and restore failure cases without touching a live save."""

import os
from pathlib import Path
import subprocess
import sys
import time
from unittest import TestCase, main
from unittest.mock import Mock, patch
import zipfile

from pkevents import storage
from pkevents.storage import UserError


class SaveTransactionTests(TestCase):
    def setUp(self):
        temporary = storage.scratch()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.save = self.root / "save"
        self.save.mkdir()
        (self.save / "main").write_bytes(b"original main")

    def test_restore_protects_existing_backups_and_temporary_files(self):
        previous = storage.write_backup({"main": b"original main"}, self.save, "violet")
        original_backup = previous.read_bytes()
        for name in (previous.name, "Pokemon Violet 20261204213015.zip", ".PKEvents-work.TMP"):
            with self.subTest(name=name):
                incoming = self.root / "restore.zip"
                with zipfile.ZipFile(incoming, "w") as archive:
                    archive.writestr("main", b"replacement")
                    archive.writestr(name, b"unrelated files are protected")
                with self.assertRaisesRegex(UserError, "受保护"):
                    storage.read_backup(incoming, "violet", self.save)
                with self.assertRaisesRegex(UserError, "受保护"):
                    storage.commit_restore(self.save, storage.read_snapshot(self.save),
                                           {"main": b"replacement", name: b"replacement"})
        self.assertEqual(previous.read_bytes(), original_backup)
        self.assertEqual((self.save / "main").read_bytes(), b"original main")

    def test_invalid_zip_is_rejected_before_inspecting_main(self):
        incoming = self.root / "invalid.zip"
        incoming.write_bytes(b"not a ZIP")
        with patch.object(storage, "helper") as helper:
            with self.assertRaisesRegex(UserError, "备份 ZIP 已损坏或格式无效"):
                storage.read_backup(incoming, "violet", self.save)
        helper.assert_not_called()

    def test_restore_preflight_and_rollback_preserve_other_files(self):
        (self.save / "backup").write_bytes(b"old internal backup")
        (self.save / "ignored").write_bytes(b"kept")
        (self.save / "folder").mkdir()
        snapshot = storage.read_snapshot(self.save)
        with self.assertRaisesRegex(UserError, "不是普通文件"):
            storage.commit_restore(self.save, snapshot, {"backup": b"new backup", "folder": b"file"})
        self.assertEqual(storage.read_snapshot(self.save), snapshot)

        real_replace = storage.replace_bytes

        def fail_main(path, data):
            if path.name == "main":
                raise OSError("simulated write failure")
            real_replace(path, data)

        name = "BACKUP" if os.name == "nt" else "backup"
        with patch.object(storage, "replace_bytes", side_effect=fail_main):
            with self.assertRaisesRegex(OSError, "simulated"):
                storage.commit_restore(self.save, snapshot, {name: b"replacement", "new": b"added",
                                                             "main": b"replacement"})
        self.assertEqual(storage.read_snapshot(self.save), snapshot)

    def test_failed_zip_integrity_stops_before_write(self):
        operation = Mock()
        destination = self.root / "archives"
        with (patch.object(storage, "ensure_emulator_closed"),
              patch.object(storage, "helper", return_value={"game": "violet"}),
              patch.object(storage.os, "fsync", wraps=os.fsync) as flush,
              patch.object(zipfile.ZipFile, "testzip", return_value="main")):
            with self.assertRaisesRegex(UserError, "完整性检查"):
                storage.transaction(self.save, destination, "violet", operation)
            flush.assert_called_once()
        operation.assert_not_called()
        self.assertEqual(list(destination.iterdir()), [])
        self.assertEqual((self.save / "main").read_bytes(), b"original main")

    def restore_zip(self):
        path = self.root / "incoming.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("main", b"valid violet")
        return path

    @staticmethod
    def inspect_fixture(data, *, include_activities=False):
        if data.startswith(b"valid "):
            return {"game": data.split()[1].decode(), "revision": 2}
        raise UserError("main 的完整性检查失败。")

    def test_export_validates_main_without_a_prior_read(self):
        target = self.root / "archives"
        with (patch.object(storage, "ensure_emulator_closed"),
              patch.object(storage, "inspect_main", side_effect=self.inspect_fixture)):
            with self.assertRaisesRegex(UserError, "完整性检查失败"):
                storage.export_save(self.save, target, "violet")
            (self.save / "main").unlink()
            with self.assertRaisesRegex(UserError, "缺少可用的 main"):
                storage.export_save(self.save, target, "violet")
            self.assertFalse(target.exists())
            (self.save / "main").write_bytes(b"valid violet")
            result = storage.export_save(self.save, target, "violet")
        with zipfile.ZipFile(result) as archive:
            self.assertEqual(archive.read("main"), b"valid violet")

    def test_restore_accepts_empty_missing_and_corrupt_main(self):
        incoming = self.restore_zip()
        for name, original in (("empty", {}), ("missing", {"side": b"keep"}), ("corrupt", {"main": b"bad"})):
            with self.subTest(name=name):
                directory = self.root / name
                directory.mkdir()
                for filename, data in original.items():
                    (directory / filename).write_bytes(data)
                backups = self.root / f"{name}-backups"
                with (patch.object(storage, "ensure_emulator_closed"),
                      patch.object(storage, "inspect_main", side_effect=self.inspect_fixture)):
                    preview = storage.preview_restore(directory, incoming, "violet")
                    storage.restore_save(preview, backups, "violet")
                self.assertEqual(storage.read_snapshot(directory), {**original, "main": b"valid violet"})
                if original:
                    backup, = backups.iterdir()
                    with zipfile.ZipFile(backup) as archive:
                        self.assertEqual({name: archive.read(name) for name in archive.namelist()}, original)
                else:
                    self.assertFalse(backups.exists())

    def test_restore_aborts_when_backup_verification_fails(self):
        incoming = self.restore_zip()
        target = self.root / "archives"
        original = storage.read_snapshot(self.save)
        with (patch.object(storage, "ensure_emulator_closed"),
              patch.object(storage, "inspect_main", side_effect=self.inspect_fixture),
              patch.object(zipfile.ZipFile, "testzip", return_value="main")):
            preview = storage.preview_restore(self.save, incoming, "violet")
            with self.assertRaisesRegex(UserError, "完整性检查"):
                storage.restore_save(preview, target, "violet")
        self.assertEqual(storage.read_snapshot(self.save), original)
        self.assertEqual(list(target.iterdir()), [])

    def test_restore_rejects_wrong_game_or_changes_after_preview(self):
        incoming = self.restore_zip()
        target = self.root / "archives"
        with (patch.object(storage, "ensure_emulator_closed"),
              patch.object(storage, "inspect_main", side_effect=self.inspect_fixture)):
            with self.assertRaisesRegex(UserError, "Pokemon Violet"):
                storage.preview_restore(self.save, incoming, "scarlet")
            (self.save / "main").write_bytes(b"valid scarlet")
            with self.assertRaisesRegex(UserError, "Pokemon Scarlet"):
                storage.preview_restore(self.save, incoming, "violet")
            (self.save / "main").write_bytes(b"valid violet")
            preview = storage.preview_restore(self.save, incoming, "violet")
            (self.save / "new").write_bytes(b"created during confirmation")
            with self.assertRaisesRegex(UserError, "存档文件已变化"):
                storage.restore_save(preview, target, "violet")
        self.assertFalse(target.exists())

    def test_another_application_instance_blocks_export_and_write(self):
        ready = self.root / "locked"
        script = (
            "from pathlib import Path\n"
            "import sys\n"
            "from pkevents import storage\n"
            "with storage.save_lock(Path(sys.argv[1])):\n"
            "    Path(sys.argv[2]).touch()\n"
            "    sys.stdin.readline()\n"
        )
        worker = subprocess.Popen([sys.executable, "-B", "-c", script, str(self.save), str(ready)],
                                  stdin=subprocess.PIPE, stderr=subprocess.PIPE,
                                  creationflags=storage.CREATE_NO_WINDOW)
        destination = self.root / "archives"
        try:
            deadline = time.monotonic() + 8
            while not ready.is_file() and time.monotonic() < deadline and worker.poll() is None:
                time.sleep(0.02)
            self.assertTrue(ready.is_file(), "The other instance never acquired the lock.")
            equivalent = self.save / ".." / self.save.name
            with self.assertRaisesRegex(UserError, "正在执行另一项"):
                storage.export_save(equivalent, destination, "violet")
            with self.assertRaisesRegex(UserError, "正在执行另一项"):
                storage.transaction(equivalent, destination, "violet", Mock())
            with storage.save_lock(self.root):
                self.assertFalse(destination.exists())
        finally:
            try:
                worker.communicate(b"\n", timeout=5)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.communicate()
        self.assertEqual(worker.returncode, 0)
        with (patch.object(storage, "ensure_emulator_closed"),
              patch.object(storage, "helper", return_value={"game": "violet", "revision": 2})):
            exported = storage.export_save(self.save, destination, "violet")
            with zipfile.ZipFile(exported) as archive:
                self.assertEqual(archive.namelist(), ["main"])
                self.assertEqual(archive.read("main"), b"original main")


if __name__ == "__main__":
    main()
