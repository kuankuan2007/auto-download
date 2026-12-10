"""Progress view interface and Rich implementation."""

from __future__ import annotations

import abc
import datetime
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING

from rich.progress import BarColumn, Progress as RichProgress, TextColumn

if TYPE_CHECKING:
    from ..task.define import DownloadTask


class ProgressView(abc.ABC):
    @abc.abstractmethod
    def attach(self, task: DownloadTask) -> Callable[[], None]:
        """Subscribe to a task and return an unsubscribe function."""


def _size(value):
    if value is None:
        return "Unknown"
    units = ("B", "KB", "MB", "GB", "TB", "PB", "EB", "ZB", "YB")
    index = 0
    while value > 1024 * 1.5 and index < len(units) - 1:
        value /= 1024
        index += 1
    return f"{value:.1f}{units[index]}"


def _fields(current, total, speed, eta, status, retries=0):
    labels = {"pending": "Pending", "running": "Pending", "retrying": "Retrying",
              "succeeded": "Fulfilled", "failed": "Failed", "cancelled": "Cancelled"}
    label = labels.get(status, status)
    if retries:
        label = f"{label} (retry {retries})"
    percent = ("100.00%" if status == "succeeded" else
               f"{current / total * 100:.2f}%" if total else "Unknown")
    remaining = ("-" if status in ("succeeded", "failed", "cancelled") else
                 str(datetime.timedelta(seconds=int(eta))) if eta is not None else "Unknown")
    return {"now": _size(current), "display_total": _size(total), "percent": percent,
            "speed": f"{_size(speed)}/s", "eta": remaining, "status": label}


class _ResponseBarColumn(BarColumn):
    def render(self, task):
        bar = super().render(task)
        if task.fields.get("indeterminate", False):
            bar.total = None
            bar.pulse = True
        return bar


class RichProgressView(ProgressView):
    def __init__(self, *, show_total: bool = True, show_parts: bool = True,
                 show_merge: bool = True, console=None, refresh_per_second: float = 3):
        if refresh_per_second <= 0:
            raise ValueError("refresh_per_second must be positive")
        self.show_total = show_total
        self.show_parts = show_parts
        self.show_merge = show_merge
        self._progress = RichProgress(
            TextColumn("[progress.description]{task.description}"), _ResponseBarColumn(),
            TextColumn("{task.fields[now]}", justify="right"), TextColumn("/"),
            TextColumn("{task.fields[display_total]}", justify="left"),
            TextColumn("{task.fields[percent]}", style="blue", justify="right"),
            TextColumn("{task.fields[speed]}", style="green"),
            TextColumn("{task.fields[eta]}", style="yellow"),
            TextColumn("{task.fields[status]}"), console=console, auto_refresh=False,
        )
        self._lock = threading.RLock()
        self._removers: list[Callable[[], None]] = []
        self._merge_removers: list[Callable[[], None]] = []
        self._updates = {}
        self._started = False
        self._closed = False
        self._refresh_interval = 1 / refresh_per_second
        self._stop_refresh = threading.Event()
        self._refresh_thread: threading.Thread | None = None

    def attach(self, task: DownloadTask) -> Callable[[], None]:
        with self._lock:
            if self._closed:
                raise RuntimeError("Progress view is closed")
            if not self._started:
                self._progress.start()
                self._started = True
                self._refresh_thread = threading.Thread(target=self._refresh_loop,
                                                        name="download-progress", daemon=True)
                self._refresh_thread.start()
            row = self._progress.add_task("Download", total=None, visible=False,
                                          **_fields(0, None, 0, None, "pending"))
            primary = self._progress.add_task("Sniffer", total=None,
                                              visible=self.show_total or self.show_parts,
                                              indeterminate=True,
                                              **_fields(0, None, 0, None, "pending"))
            part_rows = {}
            probe_remove = None
            merge_row = None
            merge_remove = None
            probe_request = (task.request.method.upper() == "GET" and
                             not any(key.lower() == "range" for key in task.request.headers))

            def update(_snapshot):
                nonlocal probe_remove, merge_row, merge_remove
                with self._lock:
                    if self._closed:
                        return
                    snapshot = task.progress.snapshot
                    status = task.status.value
                    if status in ("pending", "running") and snapshot.tasks and all(
                            part.status.value == "succeeded" for part in snapshot.tasks):
                        status = "succeeded"
                    multipart = task.is_multipart
                    if multipart is None and snapshot.tasks and task.probe_progress is None:
                        multipart = len(snapshot.tasks) > 1
                    self._progress.update(row, total=snapshot.total, completed=snapshot.current,
                                          visible=self.show_total and multipart is True,
                                          **_fields(snapshot.current, snapshot.total, snapshot.speed,
                                                    snapshot.eta, status))
                    if task.probe_progress is not None and probe_remove is None:
                        probe_remove = task.probe_progress.add_listener(
                            lambda _: update(task.progress.snapshot))
                        self._merge_removers.append(probe_remove)
                    if multipart is None:
                        probe = task.probe_progress.snapshot if task.probe_progress is not None else None
                        probe_status = (probe.tasks[0].status.value if probe and probe.tasks else status)
                        self._progress.update(primary, description="Sniffer" if probe_request else "Download",
                                              visible=self.show_total or self.show_parts,
                                              indeterminate=True,
                                              **_fields(0, None, 0, None, probe_status))
                    elif multipart is False:
                        part = snapshot.tasks[0] if snapshot.tasks else None
                        waiting = part is None or not part.response_received
                        self._progress.update(primary, description="Download",
                                              visible=self.show_total or self.show_parts,
                                              total=part.total if part and not waiting else None,
                                              completed=part.current if part else 0,
                                              indeterminate=waiting or part is None or part.total is None,
                                              **_fields(part.current if part else 0,
                                                        part.total if part and not waiting else None,
                                                        part.speed if part else 0,
                                                        part.eta if part else None,
                                                        part.status.value if part else status,
                                                        part.retry_count if part else 0))
                    else:
                        for part in snapshot.tasks:
                            if part.task_id not in part_rows:
                                part_rows[part.task_id] = (primary if part.task_id == 0 else
                                    self._progress.add_task(f"Part-{part.task_id}", total=None,
                                                            **_fields(0, None, 0, None, "pending")))
                            waiting = not part.response_received
                            self._progress.update(part_rows[part.task_id], total=part.total if not waiting else None,
                                                  description=f"Part-{part.task_id}", visible=self.show_parts,
                                                  completed=part.current,
                                                  indeterminate=waiting or part.total is None,
                                                  **_fields(part.current, part.total if not waiting else None,
                                                            part.speed, part.eta,
                                                            part.status.value, part.retry_count))
                        if not snapshot.tasks:
                            self._progress.update(primary, description="Part-0", visible=self.show_parts,
                                                  indeterminate=True)
                    active_ids = ({part.task_id for part in snapshot.tasks}
                                  if multipart is True else set())
                    for part_id, part_row in part_rows.items():
                        if part_id not in active_ids and part_row != primary:
                            self._progress.update(part_row, visible=False)
                    if self.show_merge and task.merge_progress is not None:
                        if merge_row is None:
                            merge_row = self._progress.add_task(
                                "Merge", total=None,
                                **_fields(0, None, 0, None, "pending"))
                            merge_remove = task.merge_progress.add_listener(
                                lambda _: update(task.progress.snapshot))
                            self._merge_removers.append(merge_remove)
                        merge = task.merge_progress.snapshot
                        merge_status = merge.tasks[0].status.value if merge.tasks else "pending"
                        self._progress.update(merge_row, total=merge.total, completed=merge.current,
                                              **_fields(merge.current, merge.total, merge.speed,
                                                        merge.eta, merge_status))

            remove = task.progress.add_listener(update)
            self._removers.append(remove)
            self._updates[remove] = (task, update)
            update(task.progress.snapshot)

        def detach():
            with self._lock:
                remove()
                if remove in self._removers:
                    self._removers.remove(remove)
                self._updates.pop(remove, None)
                if probe_remove is not None:
                    probe_remove()
                    if probe_remove in self._merge_removers:
                        self._merge_removers.remove(probe_remove)
                if merge_remove is not None:
                    merge_remove()
                    if merge_remove in self._merge_removers:
                        self._merge_removers.remove(merge_remove)

        def finish(_):
            update(task.progress.snapshot)
            detach()

        task.addListener(finish)
        return detach

    def refresh(self):
        with self._lock:
            if self._closed:
                return
            for task, update in self._updates.values():
                update(task.progress.snapshot)
            if self._started:
                self._progress.refresh()

    def _refresh_loop(self):
        while not self._stop_refresh.wait(self._refresh_interval):
            self.refresh()

    def close(self):
        with self._lock:
            if self._closed:
                return
            for task, update in self._updates.values():
                update(task.progress.snapshot)
            self._closed = True
            self._stop_refresh.set()
            for remove in self._removers:
                remove()
            for remove in self._merge_removers:
                remove()
            self._removers.clear()
            self._merge_removers.clear()
            self._updates.clear()
            thread = self._refresh_thread
            started = self._started
        if thread is not None and thread is not threading.current_thread():
            thread.join()
        if started:
            self._progress.stop()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()