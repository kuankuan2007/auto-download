"""Session ownership, scheduling and public request methods."""

from __future__ import annotations

import asyncio
import concurrent.futures
import dataclasses
import logging
import threading
from typing import Any

from ..clint.define import HttpClient
from ..clint.httpd import HttpxClient
from ..tempfile import TempFileManager, TempFileManagerBase
from .define import (DownloadCancelledError, DownloadError, DownloadOptions, DownloadResult,
                     DownloadTask, DownloadTaskRequest)
from .engine import DownloadEngine
from .strategy import DefaultDownloadStrategy, DownloadContext, DownloadStrategy

UNSET = object()
LOGGER = logging.getLogger(__name__)


@dataclasses.dataclass
class DownloadComponents:
    http_client: HttpClient | None = None
    strategy: DownloadStrategy | None = None
    temp_manager: TempFileManagerBase | None = None
    progress_view: Any = None
    progress_factory: Any = None


class DownloadSession:
    def __init__(self, *, options: DownloadOptions | None = None,
                 components: DownloadComponents | None = None, max_active_tasks: int = 8,
                 max_retries=UNSET, timeout=UNSET, max_total_connections: int | None = None):
        changes = {}
        if max_retries is not UNSET:
            changes["max_retries"] = max_retries
        if timeout is not UNSET:
            changes["timeout"] = timeout
        self.options = dataclasses.replace(options or DownloadOptions(), **changes)
        if max_total_connections is None:
            max_total_connections = self.options.max_connections
        if max_total_connections < 1:
            raise ValueError("max_total_connections must be positive")
        self._max_total_connections = max_total_connections
        self._connection_limit = asyncio.Semaphore(max_total_connections)
        supplied = components or DownloadComponents()
        self.components = DownloadComponents(
            supplied.http_client or HttpxClient(), supplied.strategy or DefaultDownloadStrategy(),
            supplied.temp_manager or TempFileManager(), supplied.progress_view, supplied.progress_factory,
        )
        self._owned = [component for component, original in (
            (self.components.http_client, supplied.http_client),
            (self.components.temp_manager, supplied.temp_manager)) if original is None]
        self._engine = DownloadEngine(max_active_tasks)
        self._lock = threading.Lock()
        self._closed = False
        self._closed_event = threading.Event()
        self._active: set[DownloadTask] = set()
        self._callbacks = concurrent.futures.ThreadPoolExecutor(thread_name_prefix="download-callback")
        self._loop = asyncio.new_event_loop()
        self._started = threading.Event()
        self._thread = threading.Thread(target=self._run_loop, name="download-loop", daemon=True)
        self._thread.start()
        self._started.wait()
        LOGGER.info("Session started: max_tasks=%s max_connections=%s", max_active_tasks, max_total_connections)
        LOGGER.debug("Session options: max_connections=%s min_part_size=%s chunk_size=%s max_retries=%s",
                 self.options.max_connections, self.options.min_part_size,
                 self.options.chunk_size, self.options.max_retries)

    def _run_loop(self):
        asyncio.set_event_loop(self._loop)
        self._started.set()
        self._loop.run_forever()
        self._loop.run_until_complete(self._loop.shutdown_asyncgens())
        self._loop.run_until_complete(self._loop.shutdown_default_executor())
        self._loop.close()

    def _dispatch(self, function, *args):
        try:
            self._callbacks.submit(function, *args)
        except RuntimeError:
            threading.Thread(target=function, args=args, daemon=True).start()

    def rawRequest(self, request: DownloadTaskRequest, *, components: DownloadComponents | None = None,
                   options: DownloadOptions | None = None, max_retries=UNSET, timeout=UNSET) -> DownloadTask:
        if threading.current_thread() is self._thread:
            raise RuntimeError("Cannot submit synchronously from the download event loop")
        chosen = options or self.options
        changes = {}
        if max_retries is not UNSET:
            changes["max_retries"] = max_retries
        if timeout is not UNSET:
            changes["timeout"] = timeout
        changes["max_connections"] = min(chosen.max_connections, self._max_total_connections)
        chosen = dataclasses.replace(chosen, **changes)
        override = components or DownloadComponents()
        base = self.components
        selected = DownloadComponents(override.http_client or base.http_client,
                                      override.strategy or base.strategy,
                                      override.temp_manager or base.temp_manager,
                                      override.progress_view or base.progress_view,
                                      override.progress_factory or base.progress_factory)
        progress = selected.progress_factory() if selected.progress_factory else None
        task = DownloadTask(request, self._dispatch, progress)
        context = DownloadContext(task, chosen, selected.http_client, selected.temp_manager,
                      self._connection_limit)
        with self._lock:
            if self._closed:
                raise RuntimeError("Session is closed")
            LOGGER.info("Task %s submitted: method=%s destination=%s", task.id, request.method, request.save_path)
            LOGGER.debug("Task %s scheduling: max_connections=%s max_retries=%s", task.id,
                         chosen.max_connections, chosen.max_retries)
            if selected.progress_view is not None:
                selected.progress_view.attach(task)
            ready = threading.Event()

            def start():
                task._loop = self._loop
                task._task = self._loop.create_task(self._engine.run(context, selected.strategy))
                self._active.add(task)
                task._task.add_done_callback(lambda future: self._complete(task, future))
                ready.set()

            self._loop.call_soon_threadsafe(start)
            ready.wait()
        return task

    def _complete(self, task, future):
        self._active.discard(task)
        if future.cancelled():
            LOGGER.info("Task %s cancelled", task.id)
            task._finish(error=DownloadCancelledError("Download cancelled"))
        else:
            error = future.exception()
            if error is not None:
                LOGGER.info("Task %s failed: %s", task.id, type(error).__name__)
                LOGGER.debug("Task %s failure details", task.id,
                             exc_info=(type(error), error, error.__traceback__))
                task._finish(error=error)
            else:
                result = future.result()
                if isinstance(result, DownloadResult):
                    LOGGER.info("Task %s completed: bytes=%s elapsed=%.3fs", task.id,
                                result.bytes_written, result.elapsed)
                    task._finish(result=result)
                else:
                    LOGGER.info("Task %s returned an invalid result", task.id)
                    task._finish(error=DownloadError("Download strategy returned an invalid result"))

    def request(self, request: DownloadTaskRequest, **kwargs):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return self.rawRequest(request, **kwargs).result()
        raise RuntimeError("Use asyncRequest inside an event loop")

    async def asyncRequest(self, request: DownloadTaskRequest, **kwargs):
        return await self.rawRequest(request, **kwargs).wait()

    def callbackRequest(self, request: DownloadTaskRequest, callback, **kwargs):
        task = self.rawRequest(request, **kwargs)
        task.addListener(callback)
        return task

    def close(self):
        if threading.current_thread() is self._thread:
            raise RuntimeError("Cannot close session from its event loop")
        with self._lock:
            already_closed = self._closed
            self._closed = True
        if already_closed:
            self._closed_event.wait()
            return
        LOGGER.info("Session closing")

        async def shutdown():
            running = [task._task for task in self._active]
            for task in tuple(self._active):
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)
            await asyncio.sleep(0)
            for component in self._owned:
                await component.aclose()

        try:
            shutdown_future = asyncio.run_coroutine_threadsafe(shutdown(), self._loop)
            shutdown_future.result()
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join()
            self._callbacks.shutdown(wait=False)
            self._closed_event.set()
            LOGGER.info("Session closed")

    async def aclose(self):
        await asyncio.to_thread(self.close)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.aclose()