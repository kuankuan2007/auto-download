import asyncio
import logging
import re

import httpx
import pytest

from auto_download.clint.httpd import HttpxClient
from auto_download.task.define import DownloadError, DownloadOptions, DownloadTask, DownloadTaskRequest
from auto_download.task.strategy import DefaultDownloadStrategy, DownloadContext
from auto_download.tempfile import TempFileManager


class ByteStream(httpx.AsyncByteStream):
    def __init__(self, content):
        self.content = content

    async def __aiter__(self):
        yield self.content


def test_ranges_and_retry(tmp_path, caplog):
    content = b"abcdefghijkl"
    attempts = {}
    caplog.set_level(logging.DEBUG, logger="auto_download.task.strategy")

    def handler(request):
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": "12", "Accept-Ranges": "bytes", "ETag": '"v1"'})
        value = request.headers["Range"]
        attempts[value] = attempts.get(value, 0) + 1
        if value == "bytes=0-5" and attempts[value] == 1:
            return httpx.Response(503, stream=ByteStream(b""))
        start, end = map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", value).groups())
        return httpx.Response(206, headers={"Content-Range": f"bytes {start}-{end}/12", "ETag": '"v1"'},
                              stream=ByteStream(content[start:end + 1]))

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            task = DownloadTask(DownloadTaskRequest("https://example.test/", tmp_path / "file"), lambda *_: None)
            context = DownloadContext(task, DownloadOptions(max_connections=2, min_part_size=6),
                                      HttpxClient(client), TempFileManager())
            result = await DefaultDownloadStrategy().download(context)
            assert result.path.read_bytes() == content
            assert result.bytes_written == 12
            assert len(task.subtasks) == 2
            assert task.subtasks[0].progress.retry_count == 1
            assert task.progress.snapshot.current == 12

    asyncio.run(exercise())
    assert any(record.levelno == logging.WARNING and "retry 1: HTTP 503" in record.message
               for record in caplog.records)
    assert any(record.levelno == logging.DEBUG and "request failed" in record.message
               and record.exc_info for record in caplog.records)


def test_changed_resource_is_not_published(tmp_path):
    def handler(request):
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": "4", "Accept-Ranges": "bytes", "ETag": '"v1"'})
        start, end = map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers["Range"]).groups())
        return httpx.Response(206, headers={"Content-Range": f"bytes {start}-{end}/4", "ETag": '"v2"'},
                              stream=ByteStream(b"new!"[start:end + 1]))

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            target = tmp_path / "file"
            task = DownloadTask(DownloadTaskRequest("https://example.test/", target), lambda *_: None)
            context = DownloadContext(task, DownloadOptions(max_connections=2, min_part_size=2),
                                      HttpxClient(client), TempFileManager())
            with pytest.raises(DownloadError, match="Invalid range"):
                await DefaultDownloadStrategy().download(context)
            assert not target.exists()
            assert list(tmp_path.iterdir()) == []

    asyncio.run(exercise())


def test_ignored_range_falls_back_to_single_stream(tmp_path, caplog):
    def handler(request):
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": "4", "Accept-Ranges": "bytes", "ETag": '"v1"'})
        return httpx.Response(200, headers={"Content-Length": "4"}, stream=ByteStream(b"data"))

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            task = DownloadTask(DownloadTaskRequest("https://example.test/", tmp_path / "file"), lambda *_: None)
            context = DownloadContext(task, DownloadOptions(max_connections=2, min_part_size=2),
                                      HttpxClient(client), TempFileManager())
            result = await DefaultDownloadStrategy().download(context)
            assert result.path.read_bytes() == b"data"
            assert len(task.subtasks) == 1

    asyncio.run(exercise())
    assert any(record.levelno == logging.WARNING and "falling back" in record.message
               for record in caplog.records)


def test_retry_discards_partially_received_bytes(tmp_path):
    attempts = 0

    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"ab"
            raise httpx.ReadError("connection lost")

    def handler(request):
        nonlocal attempts
        if request.method == "HEAD":
            return httpx.Response(405)
        attempts += 1
        return httpx.Response(200, headers={"Content-Length": "4"},
                              stream=BrokenStream() if attempts == 1 else ByteStream(b"abcd"))

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            task = DownloadTask(DownloadTaskRequest("https://example.test/", tmp_path / "file"),
                                lambda function, *args: function(*args))
            seen = []
            task.progress.add_listener(lambda snapshot: seen.append(snapshot.current))
            context = DownloadContext(task, DownloadOptions(chunk_size=2), HttpxClient(client), TempFileManager())
            result = await DefaultDownloadStrategy().download(context)
            assert result.path.read_bytes() == b"abcd"
            assert task.subtasks[0].progress.retry_count == 1
            assert 2 in seen and 0 in seen[seen.index(2):]
            assert task.subtasks[0].progress.snapshot.total == 4

    asyncio.run(exercise())


def test_idle_connection_splits_largest_remaining_part(tmp_path, caplog):
    content = b"0123456789abcdefghijklmnopqrstuv"
    ranges = []
    caplog.set_level(logging.INFO, logger="auto_download.task.strategy")

    async def exercise():
        slow_started = asyncio.Event()
        split_started = asyncio.Event()

        class ControlledStream(httpx.AsyncByteStream):
            def __init__(self, start, end):
                self.start = start
                self.end = end

            async def __aiter__(self):
                if self.start == 0:
                    await slow_started.wait()
                elif self.start == 16:
                    slow_started.set()
                    await split_started.wait()
                yield content[self.start:self.end + 1]

        def handler(request):
            if request.method == "HEAD":
                return httpx.Response(200, headers={"Content-Length": "32", "Accept-Ranges": "bytes", "ETag": '"v1"'})
            start, end = map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers["Range"]).groups())
            ranges.append((start, end))
            if start >= 24:
                split_started.set()
            return httpx.Response(206, headers={"Content-Range": f"bytes {start}-{end}/32", "ETag": '"v1"'},
                                  stream=ControlledStream(start, end))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            task = DownloadTask(DownloadTaskRequest("https://example.test/", tmp_path / "file"), lambda *_: None)
            context = DownloadContext(task, DownloadOptions(max_connections=2, min_part_size=8, chunk_size=4),
                                      HttpxClient(client), TempFileManager())
            result = await asyncio.wait_for(DefaultDownloadStrategy().download(context), 2)
            assert (24, 31) in ranges
            assert result.path.read_bytes() == content
            assert task.progress.snapshot.current == len(content)
            assert len(task.subtasks) == 3

    asyncio.run(exercise())
    assert any("split part" in record.message for record in caplog.records)


def test_splits_largest_remaining_after_partial_writes(tmp_path):
    content = bytes(range(48))
    ranges = []

    async def exercise():
        middle_ready = asyncio.Event()
        last_ready = asyncio.Event()
        split_started = asyncio.Event()

        class ControlledStream(httpx.AsyncByteStream):
            def __init__(self, start, end):
                self.start = start
                self.end = end

            async def __aiter__(self):
                if self.start == 0:
                    await middle_ready.wait()
                    await last_ready.wait()
                elif self.start in (16, 32):
                    initial = 4 if self.start == 16 else 8
                    yield content[self.start:self.start + initial]
                    (middle_ready if self.start == 16 else last_ready).set()
                    await split_started.wait()
                    yield content[self.start + initial:self.end + 1]
                    return
                yield content[self.start:self.end + 1]

        def handler(request):
            if request.method == "HEAD":
                return httpx.Response(200, headers={"Content-Length": "48", "Accept-Ranges": "bytes", "ETag": '"v1"'})
            start, end = map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers["Range"]).groups())
            ranges.append((start, end))
            if start == 26:
                split_started.set()
            return httpx.Response(206, headers={"Content-Range": f"bytes {start}-{end}/48", "ETag": '"v1"'},
                                  stream=ControlledStream(start, end))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            task = DownloadTask(DownloadTaskRequest("https://example.test/", tmp_path / "file"), lambda *_: None)
            context = DownloadContext(task, DownloadOptions(max_connections=3, min_part_size=4, chunk_size=4),
                                      HttpxClient(client), TempFileManager())
            result = await asyncio.wait_for(DefaultDownloadStrategy().download(context), 2)
            assert (26, 31) in ranges
            assert result.path.read_bytes() == content
            assert task.progress.snapshot.current == len(content)

    asyncio.run(exercise())


def test_range_retry_resumes_partial_part(tmp_path):
    content = b"abcdefghijkl"
    ranges = []

    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"ab"
            raise httpx.ReadError("connection lost")

    def handler(request):
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": "12", "Accept-Ranges": "bytes", "ETag": '"v1"'})
        start, end = map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers["Range"]).groups())
        ranges.append((start, end))
        stream = BrokenStream() if (start, end) == (0, 5) else ByteStream(content[start:end + 1])
        return httpx.Response(206, headers={"Content-Range": f"bytes {start}-{end}/12", "ETag": '"v1"'},
                              stream=stream)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            task = DownloadTask(DownloadTaskRequest("https://example.test/", tmp_path / "file"), lambda *_: None)
            context = DownloadContext(task, DownloadOptions(max_connections=2, min_part_size=6, chunk_size=2),
                                      HttpxClient(client), TempFileManager())
            result = await DefaultDownloadStrategy().download(context)
            assert (2, 5) in ranges
            assert result.path.read_bytes() == content
            assert task.subtasks[0].progress.retry_count == 1
            assert task.progress.snapshot.current == len(content)

    asyncio.run(exercise())


@pytest.mark.parametrize("advertise_range", [True, False])
def test_range_download_without_validator(tmp_path, advertise_range):
    content = b"abcdefghijkl"
    ranges = []

    def handler(request):
        if request.method == "HEAD":
            headers = {"Content-Length": str(len(content))}
            if advertise_range:
                headers["Accept-Ranges"] = "bytes"
            return httpx.Response(200, headers=headers)
        start, end = map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers["Range"]).groups())
        ranges.append((start, end))
        assert "If-Range" not in request.headers
        return httpx.Response(206, headers={"Content-Range": f"bytes {start}-{end}/12"},
                              stream=ByteStream(content[start:end + 1]))

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            task = DownloadTask(DownloadTaskRequest("https://example.test/", tmp_path / "file"), lambda *_: None)
            context = DownloadContext(task, DownloadOptions(max_connections=2, min_part_size=6),
                                      HttpxClient(client), TempFileManager())
            result = await DefaultDownloadStrategy().download(context)
            assert result.path.read_bytes() == content
            assert (0, 5) in ranges and (6, 11) in ranges
            assert ((0, 0) in ranges) is not advertise_range

    asyncio.run(exercise())


def test_unlimited_retries(tmp_path):
    attempts = 0

    def handler(request):
        nonlocal attempts
        if request.method == "HEAD":
            return httpx.Response(405)
        attempts += 1
        if attempts < 3:
            return httpx.Response(503, stream=ByteStream(b""))
        return httpx.Response(200, headers={"Content-Length": "2"}, stream=ByteStream(b"ok"))

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            task = DownloadTask(DownloadTaskRequest("https://example.test/", tmp_path / "file"), lambda *_: None)
            context = DownloadContext(task, DownloadOptions(max_retries=None), HttpxClient(client), TempFileManager())
            result = await DefaultDownloadStrategy().download(context)
            assert result.path.read_bytes() == b"ok"
            assert task.subtasks[0].progress.retry_count == 2

    asyncio.run(exercise())


def test_minimum_part_size_prevents_small_initial_ranges(tmp_path):
    content = b"abcdefg"
    ranges = []

    def handler(request):
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": "7", "Accept-Ranges": "bytes"})
        ranges.append(request.headers.get("Range"))
        return httpx.Response(200, headers={"Content-Length": "7"}, stream=ByteStream(content))

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            task = DownloadTask(DownloadTaskRequest("https://example.test/", tmp_path / "file"), lambda *_: None)
            context = DownloadContext(task, DownloadOptions(max_connections=2, min_part_size=4),
                                      HttpxClient(client), TempFileManager())
            assert (await DefaultDownloadStrategy().download(context)).path.read_bytes() == content
            assert ranges == [None]

    asyncio.run(exercise())


def test_range_error_after_all_bytes_does_not_repeat_invalid_range(tmp_path):
    content = b"abcdefghijkl"
    ranges = []

    class CompleteThenError(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield content[:6]
            raise httpx.ReadError("connection closed after part")

    def handler(request):
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": "12", "Accept-Ranges": "bytes", "ETag": '"v1"'})
        start, end = map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers["Range"]).groups())
        ranges.append((start, end))
        stream = CompleteThenError() if start == 0 else ByteStream(content[start:end + 1])
        return httpx.Response(206, headers={"Content-Range": f"bytes {start}-{end}/12", "ETag": '"v1"'},
                              stream=stream)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            task = DownloadTask(DownloadTaskRequest("https://example.test/", tmp_path / "file"), lambda *_: None)
            context = DownloadContext(task, DownloadOptions(max_connections=2, min_part_size=6, chunk_size=2),
                                      HttpxClient(client), TempFileManager())
            result = await DefaultDownloadStrategy().download(context)
            assert result.path.read_bytes() == content
            assert sorted(ranges) == [(0, 5), (6, 11)]

    asyncio.run(exercise())


def test_oversized_range_response_is_rejected(tmp_path):
    def handler(request):
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": "12", "Accept-Ranges": "bytes", "ETag": '"v1"'})
        start, end = map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers["Range"]).groups())
        return httpx.Response(206, headers={"Content-Range": f"bytes {start}-{end}/12", "ETag": '"v1"'},
                              stream=ByteStream(b"12345678"))

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            target = tmp_path / "file"
            task = DownloadTask(DownloadTaskRequest("https://example.test/", target), lambda *_: None)
            context = DownloadContext(task, DownloadOptions(max_connections=2, min_part_size=6, chunk_size=2),
                                      HttpxClient(client), TempFileManager())
            with pytest.raises(DownloadError, match="exceeds expected"):
                await DefaultDownloadStrategy().download(context)
            assert not target.exists()

    asyncio.run(exercise())


def test_post_retries_match_legacy_behavior(tmp_path):
    attempts = 0

    def handler(request):
        nonlocal attempts
        assert request.method == "POST"
        attempts += 1
        if attempts == 1:
            return httpx.Response(503, stream=ByteStream(b""))
        return httpx.Response(200, headers={"Content-Length": "2"}, stream=ByteStream(b"ok"))

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            task = DownloadTask(DownloadTaskRequest("https://example.test/", tmp_path / "file", method="POST"),
                                lambda *_: None)
            context = DownloadContext(task, DownloadOptions(max_retries=1), HttpxClient(client), TempFileManager())
            assert (await DefaultDownloadStrategy().download(context)).path.read_bytes() == b"ok"
            assert attempts == 2
            assert task.subtasks[0].progress.retry_count == 1

    asyncio.run(exercise())


def test_form_data_and_custom_status_checker(tmp_path):
    seen = []

    def handler(request):
        assert request.method == "POST"
        assert request.content == b"name=value"
        return httpx.Response(404, headers={"Content-Length": "2"}, stream=ByteStream(b"ok"))

    def accept_not_found(part, response):
        seen.append((part.start, response.status_code))
        return None

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            request = DownloadTaskRequest("https://example.test/", tmp_path / "file", method="POST",
                                          data={"name": "value"}, status_checker=accept_not_found)
            task = DownloadTask(request, lambda *_: None)
            context = DownloadContext(task, DownloadOptions(), HttpxClient(client), TempFileManager())
            assert (await DefaultDownloadStrategy().download(context)).path.read_bytes() == b"ok"
            assert seen == [(0, 404)]

    asyncio.run(exercise())


def test_http_client_error_is_retried_like_legacy(tmp_path):
    attempts = 0

    def handler(_request):
        nonlocal attempts
        attempts += 1
        return httpx.Response(404, stream=ByteStream(b"missing"))

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            request = DownloadTaskRequest("https://example.test/", tmp_path / "file", method="POST")
            task = DownloadTask(request, lambda *_: None)
            context = DownloadContext(task, DownloadOptions(max_retries=1), HttpxClient(client), TempFileManager())
            with pytest.raises(DownloadError, match="HTTP 404"):
                await DefaultDownloadStrategy().download(context)
            assert attempts == 2
            assert not request.save_path.exists()

    asyncio.run(exercise())