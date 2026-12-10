"""End-to-end download tests against a throttled local HTTP server."""

import hashlib
import http.server
import os
import random
import threading
import time

import pytest

import auto_download as download

CHUNK_SIZE = 1024 * 1024
SINGLE_CONNECTION_RATE = 128 * 1024 * 1024
JITTER_SECONDS = 0.0005
LARGE_TESTS_ENABLED = os.environ.get("AUTO_DOWNLOAD_RUN_LARGE_TESTS") == "1"


def _create_random_file(path, size):
    digest = hashlib.sha256()
    remaining = size
    with path.open("wb") as output:
        while remaining:
            chunk = os.urandom(min(CHUNK_SIZE, remaining))
            output.write(chunk)
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()


class _ThrottledFileServer:
    def __init__(self, source, *, rangeable, bytes_per_second=SINGLE_CONNECTION_RATE,
                 jitter_seconds=JITTER_SECONDS):
        self.source = source
        self.rangeable = rangeable
        self.bytes_per_second = bytes_per_second
        self.jitter_seconds = jitter_seconds

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_HEAD(self):
                self.send_response(200)
                self.send_header("Content-Length", str(source.stat().st_size))
                if rangeable:
                    self.send_header("Accept-Ranges", "bytes")
                self.end_headers()

            def do_GET(self):
                size = source.stat().st_size
                range_header = self.headers.get("Range")
                if rangeable and range_header:
                    unit, _, selected = range_header.partition("=")
                    start_text, _, end_text = selected.partition("-")
                    if unit != "bytes" or not start_text.isdigit():
                        self.send_error(400)
                        return
                    start = int(start_text)
                    end = min(int(end_text), size - 1) if end_text else size - 1
                    if start >= size or end < start:
                        self.send_error(416)
                        return
                    status = 206
                    content_length = end - start + 1
                else:
                    start, end = 0, size - 1
                    status = 200
                    content_length = size

                self.send_response(status)
                self.send_header("Content-Length", str(content_length))
                if rangeable:
                    self.send_header("Accept-Ranges", "bytes")
                if status == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.end_headers()

                remaining = content_length
                try:
                    with source.open("rb") as input_file:
                        input_file.seek(start)
                        while remaining:
                            chunk = input_file.read(min(CHUNK_SIZE, remaining))
                            if not chunk:
                                break
                            started = time.monotonic()
                            self.wfile.write(chunk)
                            self.wfile.flush()
                            remaining -= len(chunk)
                            delay = max(len(chunk) / bytes_per_second - (time.monotonic() - started), 0)
                            delay += random.uniform(0, jitter_seconds)
                            if delay:
                                time.sleep(delay)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

            def log_message(self, *_args):
                pass

        class ThreadingServer(http.server.ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.server = ThreadingServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_port}/payload"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_args):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()


def _assert_download_hash(source, target, expected_hash):
    digest = hashlib.sha256()
    with target.open("rb") as downloaded:
        for chunk in iter(lambda: downloaded.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    assert target.stat().st_size == source.stat().st_size
    assert digest.hexdigest() == expected_hash


def _report_download(size, *, rangeable, task, elapsed):
    transfer_type = "分片" if task.is_multipart else "单流"
    capability = "支持分片" if rangeable else "不支持分片"
    print(f"下载完成 | 大小: {size} B | 类型: {capability}/{transfer_type} | "
          f"分片数: {len(task.subtasks)} | 总耗时: {elapsed:.2f}s")


@pytest.fixture(autouse=True)
def cleanup_large_test_files(tmp_path, request):
    yield
    if "large" in request.node.keywords:
        for name in ("random-source.bin", "downloaded.bin"):
            (tmp_path / name).unlink(missing_ok=True)


@pytest.mark.parametrize("size", [8, 8 * 1024, 8 * 1024 * 1024], ids=["8B", "8KB", "8MB"])
def test_rangeable_download_business_flow(tmp_path, size):
    source = tmp_path / "random-source.bin"
    expected_hash = _create_random_file(source, size)
    target = tmp_path / "downloaded.bin"
    options = download.DownloadOptions(max_connections=4, min_part_size=1024 * 1024,
                                       chunk_size=CHUNK_SIZE)

    with _ThrottledFileServer(source, rangeable=True) as server:
        with download.DownloadSession(options=options) as session:
            task = session.rawRequest(download.DownloadTaskRequest(server.url, target))
            started = time.monotonic()
            result = task.result()
            elapsed = time.monotonic() - started

    assert result.bytes_written == size
    _assert_download_hash(source, target, expected_hash)
    _report_download(size, rangeable=True, task=task, elapsed=elapsed)


@pytest.mark.parametrize("size", [8 * 1024, 8 * 1024 * 1024], ids=["8KB", "8MB"])
def test_non_rangeable_download_business_flow(tmp_path, size):
    source = tmp_path / "random-source.bin"
    expected_hash = _create_random_file(source, size)
    target = tmp_path / "downloaded.bin"
    options = download.DownloadOptions(max_connections=4, min_part_size=1024,
                                       chunk_size=CHUNK_SIZE)

    with _ThrottledFileServer(source, rangeable=False) as server:
        with download.DownloadSession(options=options) as session:
            task = session.rawRequest(download.DownloadTaskRequest(server.url, target))
            started = time.monotonic()
            result = task.result()
            elapsed = time.monotonic() - started

    assert result.bytes_written == size
    assert task.is_multipart is False
    assert len(task.subtasks) == 1
    _assert_download_hash(source, target, expected_hash)
    _report_download(size, rangeable=False, task=task, elapsed=elapsed)


@pytest.mark.large
@pytest.mark.parametrize("size", [800 * 1024 * 1024, 8 * 1024 * 1024 * 1024],
                         ids=["800MB", "8GB"])
@pytest.mark.skipif(not LARGE_TESTS_ENABLED,
                    reason="set AUTO_DOWNLOAD_RUN_LARGE_TESTS=1 to run large disk and network tests")
def test_large_rangeable_download_business_flow(tmp_path, size):
    source = tmp_path / "random-source.bin"
    expected_hash = _create_random_file(source, size)
    target = tmp_path / "downloaded.bin"
    options = download.DownloadOptions(max_connections=4, min_part_size=8 * 1024 * 1024,
                                       chunk_size=CHUNK_SIZE)

    with _ThrottledFileServer(source, rangeable=True) as server:
        with download.DownloadSession(options=options) as session:
            task = session.rawRequest(download.DownloadTaskRequest(server.url, target))
            started = time.monotonic()
            result = task.result()
            elapsed = time.monotonic() - started

    assert result.bytes_written == size
    _assert_download_hash(source, target, expected_hash)
    _report_download(size, rangeable=True, task=task, elapsed=elapsed)


@pytest.mark.large
@pytest.mark.parametrize("size", [800 * 1024 * 1024, 8 * 1024 * 1024 * 1024],
                         ids=["800MB", "8GB"])
@pytest.mark.skipif(not LARGE_TESTS_ENABLED,
                    reason="set AUTO_DOWNLOAD_RUN_LARGE_TESTS=1 to run large disk and network tests")
def test_large_non_rangeable_download_business_flow(tmp_path, size):
    source = tmp_path / "random-source.bin"
    expected_hash = _create_random_file(source, size)
    target = tmp_path / "downloaded.bin"
    options = download.DownloadOptions(max_connections=4, min_part_size=8 * 1024 * 1024,
                                       chunk_size=CHUNK_SIZE)

    with _ThrottledFileServer(source, rangeable=False) as server:
        with download.DownloadSession(options=options) as session:
            task = session.rawRequest(download.DownloadTaskRequest(server.url, target))
            started = time.monotonic()
            result = task.result()
            elapsed = time.monotonic() - started

    assert result.bytes_written == size
    assert task.is_multipart is False
    assert len(task.subtasks) == 1
    _assert_download_hash(source, target, expected_hash)
    _report_download(size, rangeable=False, task=task, elapsed=elapsed)