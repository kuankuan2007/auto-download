"""Thread-safe progress models independent of presentation."""

from __future__ import annotations

import dataclasses
import enum
import logging
import threading
import time
from collections import deque
from collections.abc import Callable

LOGGER = logging.getLogger(__name__)


class TaskStatus(enum.Enum):
    PENDING = "pending"
    RUNNING = "running"
    RETRYING = "retrying"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclasses.dataclass(frozen=True)
class ProgressTaskSnapshot:
    task_id: int
    status: TaskStatus
    total: int | None
    current: int
    retry_count: int
    speed: float = 0.0
    eta: float | None = None
    response_received: bool = False


@dataclasses.dataclass(frozen=True)
class ProgressSnapshot:
    total: int | None
    current: int
    speed: float
    eta: float | None
    tasks: tuple[ProgressTaskSnapshot, ...]


ProgressListener = Callable[[ProgressSnapshot], None]


class ProgressTask:
    def __init__(self, owner: Progress, task_id: int, total: int | None = None):
        self._owner = owner
        self.task_id = task_id
        self._status = TaskStatus.PENDING
        self._total = total
        self._current = 0
        self._retry_count = 0
        self._response_received = False
        self._history: deque[tuple[float, int]] = deque()

    def update(self, *, status: TaskStatus | None = None, current: int | None = None,
               retry_count: int | None = None, response_received: bool | None = None) -> None:
        with self._owner._lock:
            if status is not None:
                self._status = status
            if current is not None:
                increase = current - self._current
                if increase > 0:
                    now = time.monotonic()
                    while self._history and now - self._history[0][0] > 1:
                        self._history.popleft()
                    self._history.append((now, increase))
                self._current = current
            if retry_count is not None:
                self._retry_count = retry_count
            if response_received is not None:
                self._response_received = response_received
        self._owner._notify()

    @property
    def snapshot(self) -> ProgressTaskSnapshot:
        with self._owner._lock:
            return self._snapshot()

    def _snapshot(self) -> ProgressTaskSnapshot:
        now = time.monotonic()
        while self._history and now - self._history[0][0] > 1:
            self._history.popleft()
        speed = float(sum(increase for _, increase in self._history))
        eta = (max(0, self._total - self._current) / speed
               if self._total is not None and speed > 0 else None)
        return ProgressTaskSnapshot(self.task_id, self._status, self._total,
                                    self._current, self._retry_count, speed, eta, self._response_received)

    def set_total(self, total: int | None) -> None:
        with self._owner._lock:
            self._total = total
        self._owner._notify()

    @property
    def retry_count(self) -> int:
        return self.snapshot.retry_count


class Progress:
    def __init__(self, dispatch=None):
        self._lock = threading.RLock()
        self._tasks: list[ProgressTask] = []
        self._listeners: list[ProgressListener] = []
        self._total: int | None = None
        self._dispatch = dispatch
        self._revision = 0
        self._delivering = False

    def new_task(self, total: int | None = None) -> ProgressTask:
        with self._lock:
            task = ProgressTask(self, len(self._tasks), total)
            self._tasks.append(task)
        self._notify()
        return task

    def set_total(self, total: int | None) -> None:
        with self._lock:
            self._total = total
        self._notify()

    def reset_tasks(self) -> None:
        with self._lock:
            self._tasks.clear()
        self._notify()

    @property
    def snapshot(self) -> ProgressSnapshot:
        with self._lock:
            tasks = tuple(task._snapshot() for task in self._tasks)
            total = self._total
        current = sum(task.current for task in tasks)
        speed = sum(task.speed for task in tasks)
        eta = (max(0, total - current) / speed
               if total is not None and speed > 0 else None)
        return ProgressSnapshot(total, current, speed, eta, tasks)

    def add_listener(self, listener: ProgressListener) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(listener)

        def remove() -> None:
            with self._lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)
        return remove

    def _notify(self) -> None:
        with self._lock:
            self._revision += 1
            if not self._listeners:
                return
            if self._dispatch is not None:
                if self._delivering:
                    return
                self._delivering = True
                self._dispatch(self._deliver)
                return
        self._deliver()

    def _deliver(self) -> None:
        while True:
            with self._lock:
                revision = self._revision
                listeners = tuple(self._listeners)
            snapshot = self.snapshot
            for listener in listeners:
                try:
                    listener(snapshot)
                except Exception:
                    LOGGER.exception("Progress listener failed")
            with self._lock:
                if revision == self._revision:
                    self._delivering = False
                    return
