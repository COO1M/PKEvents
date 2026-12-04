"""Run bounded, restartable requests in one save editor process."""

from concurrent.futures import CancelledError
from dataclasses import dataclass
from itertools import count
import json
import subprocess
from threading import Condition, Thread


class HelperUnavailable(Exception):
    """The transport failed before the save editor produced a response."""


@dataclass
class Request:
    background: bool
    reply: dict | None = None
    failure: str | None = None


class HelperSession:
    def __init__(self, command, *, cwd, creationflags=0, timeout=30):
        self.command = command
        self.cwd = cwd
        self.creationflags = creationflags
        self.timeout = timeout
        self._condition = Condition()
        self._ids = count(1)
        self._process = None
        self._pending = {}
        self._recovering = set()
        self._problem = None
        self._foreground_waiters = 0
        self._closed = False

    @property
    def paused(self):
        with self._condition:
            return self._problem is not None

    def call(self, arguments, *, background=False, stopping=None, retry_output=None):
        with self._condition:
            identity = next(self._ids)
            if not background and self._problem is not None:
                self._problem = None
                self._condition.notify_all()

        try:
            reply, failure = self._attempt(identity, arguments, background, stopping)
            if failure is not None:
                if retry_output is not None:
                    retry_output.unlink(missing_ok=True)
                reply, failure = self._attempt(identity, arguments, background, stopping)
            if failure is not None:
                raise HelperUnavailable(failure)
            return reply
        finally:
            with self._condition:
                self._recovering.discard(identity)

    def _attempt(self, identity, arguments, background, stopping):
        with self._condition:
            if not background:
                self._foreground_waiters += 1
            try:
                while True:
                    if stopping is not None and stopping.is_set():
                        raise CancelledError()
                    if self._closed or self._problem is not None:
                        raise HelperUnavailable(self._problem or "存档辅助程序已关闭。")
                    if len(self._pending) < 3 and (not background or self._can_start_background()):
                        break
                    self._condition.wait(0.1 if stopping is not None else None)
            finally:
                if not background:
                    self._foreground_waiters -= 1
                    self._condition.notify_all()

            try:
                process = self._process or self._start()
            except OSError as error:
                detail = f"无法启动存档辅助程序：{error}"
                self._record_failure(detail, {identity})
                return None, detail

            request = self._pending[identity] = Request(background)
            try:
                process.stdin.write(json.dumps({"id": identity, "args": arguments}) + "\n")
                process.stdin.flush()
            except OSError:
                self._disconnect(process, "无法向存档辅助程序发送请求。")
            if not self._condition.wait_for(lambda: request.reply is not None or request.failure is not None,
                                            timeout=self.timeout):
                self._disconnect(process, "存档辅助程序处理请求超时。")
            return request.reply, request.failure

    def _can_start_background(self):
        return not self._foreground_waiters and sum(req.background for req in self._pending.values()) < 2

    def _start(self):
        process = subprocess.Popen(self.command, cwd=self.cwd, creationflags=self.creationflags,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   encoding="utf-8")
        self._process = process
        Thread(target=self._read, args=(process,), name="PKEvents helper replies", daemon=True).start()
        return process

    def _read(self, process):
        detail = "存档辅助程序意外退出。"
        try:
            with process.stdout:
                for line in process.stdout:
                    reply = json.loads(line)
                    with self._condition:
                        if self._process is not process:
                            return
                        if (not isinstance(reply, dict) or type(reply.get("id")) is not int
                                or type(reply.get("ok")) is not bool
                                or reply["id"] not in self._pending
                                or (reply["ok"] and "result" not in reply)
                                or (not reply["ok"] and not isinstance(reply.get("error"), str))):
                            raise ValueError("invalid response")
                        identity = reply["id"]
                        self._pending.pop(identity).reply = reply
                        self._recovering.discard(identity)
                        self._condition.notify_all()
        except (OSError, ValueError):
            detail = "存档辅助程序返回了无效响应。"
        finally:
            with self._condition:
                self._disconnect(process, detail)

    def _disconnect(self, process, detail):
        if self._process is not process:
            return
        if process.poll() is None:
            process.kill()
        process.wait()
        try:
            process.stdin.close()
        except OSError:
            pass
        self._process = None
        affected = self._pending
        self._pending = {}
        self._record_failure(detail, affected.keys())
        for request in affected.values():
            request.failure = self._problem or detail

    def _record_failure(self, detail, affected):
        if self._recovering:
            self._problem = f"{detail} 自动恢复失败，请再试一次。"
            self._recovering.clear()
        else:
            self._recovering.update(affected)
        self._condition.notify_all()

    def close(self):
        with self._condition:
            self._closed = True
            process = self._process
            self._process = None
            for request in self._pending.values():
                request.failure = "存档辅助程序已关闭。"
            self._pending.clear()
            self._condition.notify_all()
        if process is None:
            return
        try:
            process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
