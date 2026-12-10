"""Public download request, task and configuration types."""

from __future__ import annotations

import asyncio
import concurrent.futures
import dataclasses
import enum
import logging
import pathlib
import threading
import uuid
from collections.abc import Callable, Mapping
from typing import Any

from ..clint.define import HttpResponse, Timeout
from ..progress import Progress, ProgressTask

LOGGER = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True)
class DownloadTaskRequest:
    url: str
    save_path: pathlib.Path
    method: str = "GET"
    headers: Mapping[str, str] = dataclasses.field(default_factory=dict)
    params: Mapping[str, str] | None = None
    body: bytes | None = None
    follow_redirects: bool = True
    overwrite: bool = False
    data: Mapping[str, str] | None = None
    status_checker: Callable[[DownloadSubTask, HttpResponse], Exception | None] | None = None

    def __post_init__(self):
        if self.body is not None and self.data is not None:
            raise ValueError("body and data cannot both be provided")
        object.__setattr__(self, "save_path", pathlib.Path(self.save_path))


@dataclasses.dataclass(frozen=True)
class DownloadOptions:
    max_retries: int | None = 3
    timeout: Timeout = 30.0
    max_connections: int = 4
    min_part_size: int = 4 * 1024 * 1024
    chunk_size: int = 64 * 1024

    def __post_init__(self):
        if ((self.max_retries is not None and self.max_retries < 0) or
            min(self.max_connections, self.min_part_size, self.chunk_size) < 1):
            raise ValueError("Invalid download options")


@dataclasses.dataclass(frozen=True)
class DownloadResult:
    request: DownloadTaskRequest
    path: pathlib.Path
    bytes_written: int
    elapsed: float


class DownloadTaskStatus(enum.Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class DownloadError(Exception):
    """Base download failure."""


class DownloadCancelledError(DownloadError):
    """The download was cancelled."""


@dataclasses.dataclass
class DownloadSubTask:
    start: int
    end: int | None
    progress: ProgressTask


TaskListener = Callable[["DownloadTask"], None]


class DownloadTask:
    def __init__(self, request: DownloadTaskRequest, dispatch: Callable[..., Any],
                 progress: Progress | None = None):
        self.id = uuid.uuid4().hex
        self.request = request
        self.progress = progress if progress is not None else Progress(dispatch)
        self.probe_progress: Progress | None = None
        self.is_multipart: bool | None = None
        self.merge_progress: Progress | None = None
        self.subtasks: list[DownloadSubTask] = []
        self.event = threading.Event()
        self._status = DownloadTaskStatus.PENDING
        self._lock = threading.RLock()
        self._result: concurrent.futures.Future[DownloadResult] = concurrent.futures.Future()
        self._listeners: list[TaskListener] = []
        self._dispatch = dispatch
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[DownloadResult] | None = None
        self._cancel_requested = False

    @property
    def task(self) -> asyncio.Task[DownloadResult] | None:
        return self._task

    @property
    def status(self) -> DownloadTaskStatus:
        with self._lock:
            return self._status

    @property
    def done(self) -> bool:
        return self.event.is_set()

    @property
    def exception(self) -> BaseException | None:
        return self._result.exception() if self.done else None

    def result(self, timeout: float | None = None) -> DownloadResult:
        if not self.done:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                raise RuntimeError("Use await task.wait() inside an event loop")
        return self._result.result(timeout)

    async def wait(self) -> DownloadResult:
        future = asyncio.wrap_future(self._result)
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            def consume(completed):
                if not completed.cancelled():
                    completed.exception()
            future.add_done_callback(consume)
            raise
        finally:
            if future.done() and not future.cancelled():
                with self._lock:
                    pass

    def cancel(self) -> bool:
        with self._lock:
            if (self.done or self._cancel_requested or self._loop is None or
                    self._task is None or self._task.done()):
                return False
            self._cancel_requested = True
            self._loop.call_soon_threadsafe(self._task.cancel)
            return True

    def addListener(self, listener: TaskListener) -> Callable[[], None]:
        with self._lock:
            if self.done:
                self._dispatch(self._call_listener, listener)
            else:
                self._listeners.append(listener)

        def remove() -> None:
            with self._lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)
        return remove

    def _call_listener(self, listener: TaskListener) -> None:
        try:
            listener(self)
        except Exception:
            LOGGER.exception("Download listener failed")

    def _finish(self, result: DownloadResult | None = None,
                error: BaseException | None = None) -> None:
        with self._lock:
            if self.done:
                return
            if error is None:
                assert result is not None
                self._status = DownloadTaskStatus.SUCCEEDED
                self._result.set_result(result)
            else:
                self._status = (DownloadTaskStatus.CANCELLED if isinstance(error, DownloadCancelledError)
                                else DownloadTaskStatus.FAILED)
                self._result.set_exception(error)
            self.event.set()
            listeners, self._listeners = self._listeners, []
        for listener in listeners:
            self._dispatch(self._call_listener, listener)