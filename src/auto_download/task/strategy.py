"""Download strategies and the default validated HTTP implementation."""

from __future__ import annotations

import abc
import asyncio
import dataclasses
import logging
import re
import time
from contextlib import asynccontextmanager

import httpx

from ..clint.define import HttpClient, HttpRequest
from ..progress import Progress, TaskStatus
from ..tempfile.define import TempFileBase, TempFileManagerBase
from .define import DownloadError, DownloadOptions, DownloadResult, DownloadSubTask, DownloadTask

LOGGER = logging.getLogger(__name__)


@dataclasses.dataclass
class DownloadContext:
    task: DownloadTask
    options: DownloadOptions
    http_client: HttpClient
    temp_manager: TempFileManagerBase
    connection_limit: asyncio.Semaphore | None = None


class DownloadStrategy(abc.ABC):
    @abc.abstractmethod
    async def download(self, context: DownloadContext) -> DownloadResult:
        """Download and publish one complete resource."""


class _RetryableError(DownloadError):
    pass


class _RangeUnsupported(DownloadError):
    pass


def _header(headers, name):
    return next((value for key, value in headers.items() if key.lower() == name.lower()), None)


def _length(headers):
    value = _header(headers, "content-length")
    if value is None:
        return None
    try:
        result = int(value)
    except ValueError as error:
        raise DownloadError("Invalid Content-Length") from error
    if result < 0:
        raise DownloadError("Invalid Content-Length")
    return result


class DefaultDownloadStrategy(DownloadStrategy):
    @asynccontextmanager
    async def _stream(self, context, request):
        if context.connection_limit is None:
            async with context.http_client.stream(request) as response:
                yield response
        else:
            async with context.connection_limit:
                async with context.http_client.stream(request) as response:
                    yield response

    async def download(self, context: DownloadContext) -> DownloadResult:
        started = time.monotonic()
        task = context.task
        request = task.request
        options = context.options
        headers = {key: value for key, value in request.headers.items()
               if key.lower() != "accept-encoding"}
        headers["Accept-Encoding"] = "identity"
        total, validator, validator_name, rangeable = await self._probe(context, headers)
        LOGGER.info("Task %s probe result: total=%s rangeable=%s validator=%s",
                task.id, total, rangeable, validator_name if validator else None)
        task.progress.set_total(total)
        size = options.min_part_size
        count = min(options.max_connections, total // size) if total and rangeable else 1
        count = max(1, count)
        LOGGER.info("Task %s transfer plan: parts=%s total=%s", task.id, count, total)
        task.is_multipart = count > 1
        task.progress._notify()
        storage = await context.temp_manager.create(request.save_path)
        try:
            parts = {}
            for index in range(count):
                start = total * index // count if count > 1 else 0
                end = total * (index + 1) // count - 1 if count > 1 else None
                part_total = end - start + 1 if end is not None else total
                part = DownloadSubTask(start, end, task.progress.new_task(part_total))
                task.subtasks.append(part)
                lock = asyncio.Lock()
                future = asyncio.create_task(self._transfer(
                    context, storage, index, part, headers, validator, validator_name, lock
                ))
                parts[future] = (index, part, lock)
            try:
                await self._run_parts(context, storage, parts, headers, validator, validator_name)
            except BaseException as error:
                for part_task in parts:
                    part_task.cancel()
                await asyncio.gather(*parts, return_exceptions=True)
                for part in task.subtasks:
                    if part.progress.snapshot.status in (TaskStatus.PENDING, TaskStatus.RUNNING, TaskStatus.RETRYING):
                        part.progress.update(status=TaskStatus.CANCELLED)
                if not isinstance(error, _RangeUnsupported):
                    raise
                LOGGER.warning("Task %s: server ignored Range; falling back to a single download", task.id)
                task.is_multipart = False
                task.subtasks.clear()
                task.progress.reset_tasks()
                part = DownloadSubTask(0, None, task.progress.new_task(total))
                task.subtasks.append(part)
                await self._transfer(context, storage, 0, part, headers, None, None, asyncio.Lock())
            indices = sorted(range(len(task.subtasks)), key=lambda index: task.subtasks[index].start)
            LOGGER.info("Task %s merge started: parts=%s", task.id, indices)
            task.merge_progress = Progress(task._dispatch)
            task.merge_progress.set_total(task.progress.snapshot.current)
            merge_part = task.merge_progress.new_task(task.progress.snapshot.current)
            merge_part.update(status=TaskStatus.RUNNING)
            storage.set_merge_listener(lambda current: merge_part.update(current=current))
            task.progress._notify()
            commit = asyncio.create_task(storage.commit_parts(indices, request.overwrite))
            try:
                try:
                    await asyncio.shield(commit)
                except asyncio.CancelledError:
                    await commit
            except BaseException:
                merge_part.update(status=TaskStatus.FAILED)
                LOGGER.info("Task %s merge failed", task.id)
                LOGGER.debug("Task %s merge failure details", task.id, exc_info=True)
                raise
            merge_part.update(status=TaskStatus.SUCCEEDED, current=task.progress.snapshot.current)
            LOGGER.info("Task %s merge completed: bytes=%s", task.id, task.progress.snapshot.current)
            return DownloadResult(request, request.save_path, task.progress.snapshot.current,
                                  time.monotonic() - started)
        finally:
            await storage.clean()

    async def _run_parts(self, context, storage, parts, headers, validator, validator_name):
        while parts:
            completed, _ = await asyncio.wait(parts, return_when=asyncio.FIRST_COMPLETED)
            for future in completed:
                future.result()
                del parts[future]
            while parts and len(parts) < context.options.max_connections and storage.supports_ordered_commit:
                candidates = sorted(
                    ((part.end - part.start + 1 - part.progress.snapshot.current, future, part, lock)
                     for future, (_, part, lock) in parts.items() if part.end is not None),
                    key=lambda item: item[0], reverse=True,
                )
                split = False
                for _, future, part, lock in candidates:
                    async with lock:
                        if future.done():
                            continue
                        remaining = part.end - part.start + 1 - part.progress.snapshot.current
                        if remaining < context.options.min_part_size * 2:
                            continue
                        start = part.end + 1 - remaining // 2
                        end = part.end
                        part.end = start - 1
                        part.progress.set_total(part.end - part.start + 1)
                        child = DownloadSubTask(start, end, context.task.progress.new_task(end - start + 1))
                        index = len(context.task.subtasks)
                        LOGGER.info("Task %s split part %s: new part %s range=%s-%s",
                                    context.task.id, part.progress.task_id, index, start, end)
                        context.task.subtasks.append(child)
                        child_lock = asyncio.Lock()
                        child_future = asyncio.create_task(self._transfer(
                            context, storage, index, child, headers, validator, validator_name, child_lock
                        ))
                        parts[child_future] = (index, child, child_lock)
                        split = True
                        break
                if not split:
                    break

    async def _probe(self, context, headers):
        request = context.task.request
        if request.method.upper() != "GET" or any(key.lower() == "range" for key in headers):
            LOGGER.info("Task %s probe skipped: method or explicit Range", context.task.id)
            return None, None, None, False
        LOGGER.info("Task %s probe started", context.task.id)
        context.task.probe_progress = Progress(context.task._dispatch)
        probe_part = context.task.probe_progress.new_task()
        probe_part.update(status=TaskStatus.RUNNING)
        context.task.progress._notify()
        try:
            result = await self._probe_http(context, headers)
        except asyncio.CancelledError:
            probe_part.update(status=TaskStatus.CANCELLED)
            raise
        except Exception:
            probe_part.update(status=TaskStatus.FAILED)
            raise
        probe_part.update(status=TaskStatus.SUCCEEDED)
        return result

    async def _probe_http(self, context, headers):
        request = context.task.request
        probe = HttpRequest(request.url, "HEAD", headers, request.params, timeout=context.options.timeout,
                            follow_redirects=request.follow_redirects)
        try:
            async with self._stream(context, probe) as response:
                LOGGER.debug("Task %s probe HEAD response: status=%s", context.task.id, response.status_code)
                if not 200 <= response.status_code < 300:
                    return None, None, None, False
                total = _length(response.headers)
                etag = _header(response.headers, "etag")
                if etag and not etag.startswith("W/"):
                    validator, name = etag, "etag"
                else:
                    validator, name = _header(response.headers, "last-modified"), "last-modified"
                if (_header(response.headers, "accept-ranges") or "").lower() == "bytes":
                    return total, validator, name, True
                if not total:
                    return total, validator, name, False
            probe_headers = dict(headers)
            probe_headers["Range"] = "bytes=0-0"
            probe_request = HttpRequest(request.url, "GET", probe_headers, request.params,
                                        timeout=context.options.timeout,
                                        follow_redirects=request.follow_redirects)
            async with self._stream(context, probe_request) as response:
                content_range = _header(response.headers, "content-range") or ""
                LOGGER.debug("Task %s probe Range response: status=%s content_range=%s",
                             context.task.id, response.status_code, content_range)
                if response.status_code != 206 or content_range != f"bytes 0-0/{total}":
                    return total, validator, name, False
                probe_etag = _header(response.headers, "etag")
                probe_modified = _header(response.headers, "last-modified")
                if validator and _header(response.headers, name) != validator:
                    return None, None, None, False
                if not validator:
                    if probe_etag and not probe_etag.startswith("W/"):
                        validator, name = probe_etag, "etag"
                    elif probe_modified:
                        validator, name = probe_modified, "last-modified"
                return total, validator, name, True
        except (httpx.RequestError, OSError, DownloadError):
            LOGGER.debug("Task %s probe failed; using a single download", context.task.id, exc_info=True)
            return None, None, None, False

    async def _transfer(self, context, storage: TempFileBase, index, part, headers,
                        validator, validator_name, lock):
        request, options = context.task.request, context.options
        retries = options.max_retries
        current = 0
        attempt = 0
        LOGGER.info("Task %s part %s started: range=%s-%s", context.task.id, index, part.start, part.end)
        while retries is None or attempt <= retries:
            part.progress.update(status=TaskStatus.RUNNING, current=current, retry_count=attempt,
                                 response_received=False)
            try:
                if attempt == 0 or part.end is None:
                    try:
                        await storage.reset(index)
                    except OSError as error:
                        raise DownloadError("Could not reset temporary storage") from error
                part_headers = dict(headers)
                request_end = part.end
                request_start = part.start + current
                if request_end is not None:
                    part_headers["Range"] = f"bytes={request_start}-{request_end}"
                    if validator is not None:
                        part_headers["If-Range"] = validator
                LOGGER.debug("Task %s part %s request: attempt=%s range=%s-%s", context.task.id,
                             index, attempt + 1, request_start, request_end)
                http_request = HttpRequest(request.url, request.method, part_headers, request.params,
                                           request.body, options.timeout, request.follow_redirects, request.data)
                async with self._stream(context, http_request) as response:
                    status = response.status_code
                    LOGGER.debug("Task %s part %s response: status=%s", context.task.id, index, status)
                    if request.status_checker is not None:
                        try:
                            error = request.status_checker(part, response)
                        except Exception as rejected:
                            raise _RetryableError(f"HTTP {status} rejected by status checker") from rejected
                        if error is not None:
                            raise _RetryableError(f"HTTP {status} rejected by status checker") from error
                    elif status >= 400:
                        raise _RetryableError(f"HTTP {status}")
                    if (request_end is None and status == 206 and
                            not any(key.lower() == "range" for key in headers)):
                        raise DownloadError("Unexpected partial response")
                    encoding = _header(response.headers, "content-encoding")
                    if encoding and encoding.lower() != "identity":
                        raise DownloadError("Server returned an encoded response")
                    if request_end is not None:
                        if status == 200:
                            raise _RangeUnsupported("Server ignored Range")
                        content_range = _header(response.headers, "content-range") or ""
                        match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", content_range)
                        expected_total = context.task.progress.snapshot.total
                        if (status != 206 or not match or
                            tuple(map(int, match.groups())) != (request_start, request_end, expected_total) or
                            (validator is not None and _header(response.headers, validator_name) != validator)):
                            raise DownloadError("Invalid range response or changed resource")
                    expected = request_end - part.start + 1 if request_end is not None else _length(response.headers)
                    if request_end is None:
                        context.task.progress.set_total(expected)
                        part.progress.set_total(expected)
                    part.progress.update(response_received=True)
                    async for chunk in response.iter_bytes(options.chunk_size):
                        async with lock:
                            limit = part.end - part.start + 1 if part.end is not None else expected
                            was_split = request_end is not None and part.end < request_end
                            if limit is not None and current + len(chunk) > limit:
                                if not was_split:
                                    raise DownloadError("Response exceeds expected length")
                                chunk = chunk[:limit - current]
                            if chunk:
                                try:
                                    await storage.write(index, chunk)
                                except OSError as error:
                                    raise DownloadError("Could not write temporary storage") from error
                                current += len(chunk)
                                part.progress.update(current=current)
                            if was_split and current == limit:
                                break
                    if part.end is not None:
                        expected = part.end - part.start + 1
                    if expected is not None and current != expected:
                        raise _RetryableError("Incomplete response")
                part.progress.update(status=TaskStatus.SUCCEEDED)
                LOGGER.info("Task %s part %s completed: bytes=%s", context.task.id, index, current)
                return
            except asyncio.CancelledError:
                part.progress.update(status=TaskStatus.CANCELLED)
                LOGGER.info("Task %s part %s cancelled", context.task.id, index)
                raise
            except (httpx.RequestError, OSError, _RetryableError) as error:
                LOGGER.debug("Task %s part %s request failed", context.task.id, index, exc_info=True)
                if part.end is not None and current == part.end - part.start + 1:
                    part.progress.update(status=TaskStatus.SUCCEEDED)
                    LOGGER.info("Task %s part %s completed: bytes=%s", context.task.id, index, current)
                    return
                if retries is not None and attempt >= retries:
                    part.progress.update(status=TaskStatus.FAILED)
                    LOGGER.info("Task %s part %s failed after %s attempts: %s", context.task.id,
                                index, attempt + 1, type(error).__name__)
                    raise
                LOGGER.warning("Task %s part %s retry %s: %s", context.task.id, index,
                               attempt + 1, str(error) if isinstance(error, _RetryableError) else type(error).__name__)
                if part.end is None:
                    current = 0
                part.progress.update(status=TaskStatus.RETRYING, current=current, retry_count=attempt + 1,
                                     response_received=False)
                try:
                    await asyncio.sleep(min(0.25 * (2 ** min(attempt, 5)), 5.0))
                except asyncio.CancelledError:
                    part.progress.update(status=TaskStatus.CANCELLED)
                    raise
                attempt += 1
            except Exception as error:
                part.progress.update(status=TaskStatus.FAILED)
                LOGGER.info("Task %s part %s failed: %s", context.task.id, index, type(error).__name__)
                LOGGER.debug("Task %s part %s failure details", context.task.id, index, exc_info=True)
                raise