"""Exercise the editor protocol, scheduling and save retries in child processes."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import time
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from pkevents import helper_session, storage
from pkevents.helper_session import HelperSession, HelperUnavailable


EDITOR = r"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
from threading import Lock
import time

base = Path(sys.argv[1])
launch_log = base / 'launches'
with launch_log.open('a') as stream:
    stream.write(f'{os.getpid()}\n')
generation = len(launch_log.read_text().splitlines())
output = Lock()

def wait_for(path):
    deadline = time.monotonic() + 8
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert path.exists(), path

def execute(request):
    command, *args = request['args']
    result = args[0]
    if command == 'inspect':
        result = {'game': 'scarlet', 'revision': 2}
    elif command == 'items':
        path = Path(args[-1])
        if generation == 1 or (base / 'always-crash').exists():
            path.write_bytes(b'incomplete output')
            os._exit(9)
        assert not path.exists(), 'retry left partial output behind'
        path.write_bytes(b'edited main')
    else:
        (base / f'{result}.{generation}').touch()
        if command == 'hold' or (generation == 1 and command in ('crash', 'wait')):
            wait_for(base / f'allow-{result}')
        if command == 'crash' and generation == 1:
            os._exit(9)
        if command == 'timeout' and generation <= 2:
            time.sleep(10)
    with output:
        print(json.dumps({'id': request['id'], 'ok': True, 'result': result}), flush=True)

with ThreadPoolExecutor(max_workers=3) as workers:
    for line in sys.stdin:
        workers.submit(execute, json.loads(line))
"""


class HelperSessionTests(TestCase):
    def setUp(self):
        temporary = storage.scratch()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.processes = []
        start = subprocess.Popen

        def launch(*args, **kwargs):
            self.assertTrue(all(process.poll() is not None for process in self.processes))
            process = start(*args, **kwargs)
            self.processes.append(process)
            return process

        patcher = patch.object(helper_session.subprocess, "Popen", side_effect=launch)
        patcher.start()
        self.addCleanup(patcher.stop)

    def session(self, timeout=5):
        session = HelperSession([sys._base_executable, "-B", "-u", "-c", EDITOR, str(self.base)],
                                cwd=self.base, creationflags=storage.CREATE_NO_WINDOW, timeout=timeout)
        self.addCleanup(session.close)
        return session

    def wait_for(self, predicate):
        deadline = time.monotonic() + 5
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail("The helper did not reach the expected state.")
            time.sleep(0.01)

    def started(self, name, generation=1):
        self.wait_for((self.base / f"{name}.{generation}").is_file)

    def release(self, name):
        (self.base / f"allow-{name}").touch()

    def test_two_background_slots_leave_room_for_foreground_and_match_unordered_results(self):
        session = self.session()
        with ThreadPoolExecutor(max_workers=5) as tasks:
            first = tasks.submit(session.call, ["hold", "first"], background=True)
            second = tasks.submit(session.call, ["hold", "second"], background=True)
            self.started("first")
            self.started("second")
            queued = tasks.submit(session.call, ["hold", "queued"], background=True)
            selected = tasks.submit(session.call, ["hold", "selected"])
            self.started("selected")
            write = tasks.submit(session.call, ["hold", "write"])
            self.wait_for(lambda: session._foreground_waiters == 1)
            self.release("second")
            self.started("write")
            self.assertFalse((self.base / "queued.1").exists())
            self.assertEqual(second.result(5)["result"], "second")
            self.release("write")
            self.assertEqual(write.result(5)["result"], "write")
            self.started("queued")
            self.release("selected")
            self.release("queued")
            self.assertEqual(queued.result(5)["result"], "queued")
            self.assertEqual(selected.result(5)["result"], "selected")
            self.assertFalse(first.done())
            self.release("first")
            self.assertEqual(first.result(5)["result"], "first")
        self.assertEqual(len(self.processes), 1)
        session.close()
        self.assertEqual(self.processes[0].poll(), 0)

    def test_concurrent_requests_share_one_replacement_after_crash(self):
        session = self.session()
        with ThreadPoolExecutor(max_workers=2) as tasks:
            crash = tasks.submit(session.call, ["crash", "broken"], background=True)
            other = tasks.submit(session.call, ["wait", "other"], background=True)
            self.started("broken")
            self.started("other")
            self.release("broken")
            self.assertEqual(crash.result(6)["result"], "broken")
            self.assertEqual(other.result(6)["result"], "other")
        self.assertEqual(len(self.processes), 2)
        self.assertFalse(session.paused)

    def test_repeated_timeout_pauses_background_until_foreground_request(self):
        session = self.session(timeout=0.6)
        with self.assertRaisesRegex(HelperUnavailable, "超时.*自动恢复失败"):
            session.call(["timeout", "slow"], background=True)
        self.assertTrue(session.paused)
        with self.assertRaises(HelperUnavailable):
            session.call(["normal", "background"], background=True)
        self.assertEqual(len(self.processes), 2)
        self.assertEqual(session.call(["normal", "foreground"])["result"], "foreground")
        self.assertFalse(session.paused)
        self.assertEqual(len(self.processes), 3)

    def test_retrying_temporary_output_commits_and_backs_up_exactly_once(self):
        session = self.session()
        save, backups = self.base / "save", self.base / "backups"
        save.mkdir()
        original = save / "main"
        original.write_bytes(b"original main")

        def edit(work, source, output):
            storage.helper("items", source, work / "edits.json", output)

        with (storage.use_editor(session), patch.object(storage, "ensure_emulator_closed"),
              patch.object(storage, "replace_bytes", wraps=storage.replace_bytes) as replace_bytes):
            backup = storage.transaction(save, backups, "scarlet", edit)
        self.assertEqual(list(backups.iterdir()), [backup])
        with ZipFile(backup) as archive:
            self.assertEqual(archive.read("main"), b"original main")
        self.assertEqual(original.read_bytes(), b"edited main")
        replace_bytes.assert_called_once_with(original, b"edited main")
        self.assertEqual(len(self.processes), 2)

    def test_two_write_failures_keep_original_and_backup(self):
        session = self.session()
        (self.base / "always-crash").touch()
        save, backups = self.base / "save", self.base / "backups"
        save.mkdir()
        original = save / "main"
        original.write_bytes(b"original main")

        def edit(work, source, output):
            storage.helper("items", source, work / "edits.json", output)

        with storage.use_editor(session), patch.object(storage, "ensure_emulator_closed"):
            with self.assertRaisesRegex(storage.UserError, "自动恢复失败"):
                storage.transaction(save, backups, "scarlet", edit)
        self.assertEqual(original.read_bytes(), b"original main")
        archives = list(backups.iterdir())
        self.assertEqual(len(archives), 1)
        with ZipFile(archives[0]) as archive:
            self.assertEqual(archive.read("main"), b"original main")
        self.assertTrue(session.paused)
        self.assertEqual(len(self.processes), 2)
