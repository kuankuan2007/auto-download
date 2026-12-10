import asyncio
import http.server
import io
import logging
import re
import subprocess
import sys
import threading

import httpx
import pytest
from rich.console import Console

import auto_download as download
from auto_download.clint.httpd import HttpxClient


@pytest.fixture
def server():
    data = b"complete download" * 512

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", '"version-1"')
            self.end_headers()

        def do_GET(self):
            value = self.headers.get("Range")
            if value:
                start, end = map(int, value[6:].split("-"))
                body = data[start:end + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            else:
                body = data
                self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("ETag", '"version-1"')
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_port}/file", data
    httpd.shutdown()
    thread.join()
    httpd.server_close()


def test_real_http_session_and_callback(server, tmp_path):
    url, content = server
    request = download.DownloadTaskRequest(url, tmp_path / "file")
    options = download.DownloadOptions(max_connections=3, min_part_size=1024)
    notified = threading.Event()
    with download.DownloadSession(options=options) as session:
        task = session.callbackRequest(request, lambda _: notified.set())
        assert task.event.wait(10)
        assert task.result().path.read_bytes() == content
        assert notified.wait(5)
        assert len(task.subtasks) == 3
        assert task.progress.snapshot.current == len(content)


@pytest.mark.parametrize(("timeout", "expected"), [
    (None, {"connect": None, "read": None, "write": None, "pool": None}),
    ((1.0, 2.0, 3.0, 4.0), {"connect": 1.0, "read": 2.0, "write": 3.0, "pool": 4.0}),
    (httpx.Timeout(5.0, connect=1.0), {"connect": 1.0, "read": 5.0, "write": 5.0, "pool": 5.0}),
])
def test_module_api_overrides_timeout_and_retries(tmp_path, timeout, expected):
    attempts = []

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"ok"

    def handler(request):
        attempts.append(request.extensions["timeout"])
        return httpx.Response(200, headers={"Content-Length": "2"}, stream=Stream())

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    components = download.DownloadComponents(http_client=HttpxClient(async_client))
    request = download.DownloadTaskRequest("https://example.test/", tmp_path / "file", method="POST")
    try:
        result = download.request(request, components=components, timeout=timeout, max_retries=0)
        assert result.path.read_bytes() == b"ok"
        assert attempts == [expected]
    finally:
        download.shutdown()
        asyncio.run(async_client.aclose())


def test_slow_progress_listener_does_not_block_download(tmp_path):
    started = threading.Event()
    release = threading.Event()
    observed = threading.Event()

    class Strategy(download.DownloadStrategy):
        async def download(self, context):
            started.set()
            await asyncio.to_thread(release.wait)
            part = context.task.progress.new_task(2)
            part.update(current=2)
            return download.DownloadResult(context.task.request, context.task.request.save_path, 2, 0)

    request = download.DownloadTaskRequest("https://example.test/", tmp_path / "file")
    with download.DownloadSession(components=download.DownloadComponents(strategy=Strategy())) as session:
        task = session.rawRequest(request)
        assert started.wait(5)
        gate = threading.Event()

        def listener(_):
            observed.set()
            gate.wait(5)

        task.progress.add_listener(listener)
        release.set()
        try:
            assert task.event.wait(5)
            assert observed.wait(5)
        finally:
            gate.set()


def test_command_line_download(server, tmp_path, monkeypatch, capsys):
    from auto_download.__main__ import main

    url, content = server
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "cli-file"
    assert main([url, "-f", str(target), "--quiet"]) == 0
    assert target.read_bytes() == content
    assert "probe" in (tmp_path / "auto-download.log").read_text(encoding="utf-8").lower()
    assert "INFO" not in capsys.readouterr().err


def test_command_line_logging_levels(server, tmp_path, capsys):
    from auto_download.__main__ import main

    url, content = server
    target = tmp_path / "cli-logged-file"
    log_path = tmp_path / "download.log"
    assert main([url, "-f", str(target), "--quiet", "--log-file", str(log_path),
                 "--file-log-level", "DEBUG", "--console-log-level", "INFO"]) == 0
    assert target.read_bytes() == content
    output = log_path.read_text(encoding="utf-8")
    assert "auto_download.task.strategy" in output
    assert "probe" in output.lower()
    assert "merge" in output.lower()
    assert "INFO" in capsys.readouterr().err


def test_library_logging_preserves_configuration(server, tmp_path, caplog):
    url, content = server
    logger = logging.getLogger("auto_download")
    original_handlers = tuple(logger.handlers)
    caplog.set_level(logging.INFO, logger="auto_download")
    with download.DownloadSession(options=download.DownloadOptions(max_connections=2, min_part_size=1024)) as session:
        task = session.rawRequest(download.DownloadTaskRequest(
            f"{url}?token=secret", tmp_path / "logged", headers={"Authorization": "secret"}))
        assert task.result().path.read_bytes() == content
    assert tuple(logger.handlers) == original_handlers
    messages = [record.getMessage() for record in caplog.records if record.name.startswith("auto_download.")]
    assert any("probe result" in message and task.id in message for message in messages)
    assert any("part 0 started" in message for message in messages)
    assert any("merge completed" in message for message in messages)
    assert all("secret" not in message for message in messages)


def test_cli_console_and_file_thresholds_are_independent(server, tmp_path, capsys):
    from auto_download.__main__ import main

    url, _ = server
    log_path = tmp_path / "warning.log"
    assert main([url, "-f", str(tmp_path / "file"), "--quiet", "--log-file", str(log_path),
                 "--file-log-level", "WARNING", "--console-log-level", "DEBUG"]) == 0
    assert log_path.read_text(encoding="utf-8") == ""
    output = capsys.readouterr().err
    assert "INFO" in output
    assert "DEBUG" in output


def test_cli_rejects_log_file_as_download_destination(tmp_path):
    from auto_download.__main__ import main

    target = tmp_path / "existing"
    target.write_text("original", encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        main(["https://example.test/", "-f", str(target), "--log-file", str(target)])
    assert error.value.code == 2
    assert target.read_text(encoding="utf-8") == "original"


@pytest.mark.parametrize("rich_traceback", [False, True])
def test_cli_failure_reports_log_and_optional_traceback(tmp_path, monkeypatch, capsys, rich_traceback):
    import auto_download.__main__ as cli

    def fail(_session, _request):
        raise RuntimeError("unexpected failure")

    monkeypatch.setattr(cli, "_wait_for_download", fail)
    log_path = tmp_path / "failure.log"
    args = ["https://example.test/", "--quiet", "--log-file", str(log_path),
            "--console-log-level", "CRITICAL"]
    if rich_traceback:
        args.append("--rich-traceback")
    assert cli.main(args) == 1
    output = capsys.readouterr().err
    assert "unexpected failure" in output
    assert str(log_path) in output
    assert "--file-log-level DEBUG" in output
    assert ("Traceback" in output) is rich_traceback
    assert "RuntimeError: unexpected failure" in log_path.read_text(encoding="utf-8")


def test_cli_interrupt_cancels_active_download(tmp_path, monkeypatch, capsys):
    import auto_download.__main__ as cli

    started = threading.Event()
    active_tasks = []

    class BlockingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            started.set()
            await asyncio.Event().wait()
            yield b""

    def handler(request):
        if request.method == "HEAD":
            return httpx.Response(405)
        return httpx.Response(200, stream=BlockingStream())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    raw_request = download.DownloadSession.rawRequest

    def submit(session, request):
        session.components.http_client = HttpxClient(client)
        task = raw_request(session, request)
        active_tasks.append(task)
        def interrupt(_timeout):
            assert started.wait(5)
            raise KeyboardInterrupt
        monkeypatch.setattr(task.event, "wait", interrupt)
        return task

    monkeypatch.setattr(download.DownloadSession, "rawRequest", submit)
    try:
        log_path = tmp_path / "interrupt.log"
        assert cli.main(["https://example.test/", "-f", str(tmp_path / "file"), "--quiet",
                 "--log-file", str(log_path)]) == 130
        assert active_tasks[0].done
        assert active_tasks[0].status == download.DownloadTaskStatus.CANCELLED
        assert not (tmp_path / "file").exists()
        assert "Interrupted by user" in capsys.readouterr().err
        assert "Traceback" not in log_path.read_text(encoding="utf-8")
    finally:
        asyncio.run(client.aclose())


def test_cli_wait_is_interruptible():
    from auto_download.__main__ import _wait_for_download

    class Event:
        def __init__(self):
            self.waits = []

        def wait(self, timeout):
            self.waits.append(timeout)
            return len(self.waits) == 2

    class Task:
        event = Event()

        def result(self):
            return "done"

    class Session:
        def rawRequest(self, _request):
            return Task()

    assert _wait_for_download(Session(), object()) == "done"
    assert Task.event.waits == [0.25, 0.25]


def test_cli_entrypoint_failure_and_argument_status(tmp_path):
    log_path = tmp_path / "entrypoint.log"
    result = subprocess.run([sys.executable, "-m", "auto_download", "ftp://example.test/file",
                             "--quiet", "--retries", "0", "--log-file", str(log_path)],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 1
    assert str(log_path) in result.stderr
    assert "--file-log-level DEBUG" in result.stderr
    assert "auto_download.cli" in log_path.read_text(encoding="utf-8")
    invalid = subprocess.run([sys.executable, "-m", "auto_download", "https://example.test/",
                              "--max-connections", "0"], capture_output=True, text=True, check=False)
    assert invalid.returncode == 2
    assert "must be positive" in invalid.stderr


def test_cli_progress_and_logs_share_console(server, tmp_path, monkeypatch):
    import auto_download.__main__ as cli

    output = io.StringIO()
    console = Console(file=output, force_terminal=True, width=160)
    monkeypatch.setattr(cli, "Console", lambda **_kwargs: console)
    url, content = server
    target = tmp_path / "progress-file"
    assert cli.main([url, "-f", str(target), "--log-file", str(tmp_path / "progress.log"),
                     "--console-log-level", "INFO"]) == 0
    assert target.read_bytes() == content
    rendered = output.getvalue()
    assert "probe started" in rendered
    assert "merge completed" in rendered
    assert "Download" in rendered
    assert "\x1b[" in rendered


def test_rich_view_and_session_options(server, tmp_path):
    url, content = server
    output = io.StringIO()
    request = download.DownloadTaskRequest(url, tmp_path / "rich-file")
    with download.RichProgressView(console=Console(file=output, force_terminal=False, width=200)) as view:
        components = download.DownloadComponents(progress_view=view)
        options = download.DownloadOptions(max_connections=2, min_part_size=1024)
        with download.DownloadSession(components=components, options=options,
                          max_retries=0, timeout=None) as session:
            assert session.options.max_retries == 0
            assert session.options.timeout is None
            assert session.request(request).path.read_bytes() == content
    assert "Download" in output.getvalue()
    assert "Part-0" in output.getvalue()
    assert "Part-1" in output.getvalue()
    assert "Merge" in output.getvalue()
    assert "Fulfilled" in output.getvalue()
    assert "100.00%" in output.getvalue()
    assert "/s" in output.getvalue()


@pytest.mark.parametrize(("connections", "configured_connections", "total_limit"),
                         [(1, 1, None), (1, 2, 1), (2, 2, None)])
def test_rich_view_waits_for_http_responses(tmp_path, connections, configured_connections, total_limit):
    data = b"abcdefgh"
    probe_started = threading.Event()
    release_probe = threading.Event()
    request_started = [threading.Event() for _ in range(connections)]
    release_request = [threading.Event() for _ in range(connections)]
    body_started = [threading.Event() for _ in range(connections)]
    release_body = threading.Event()

    class Stream(httpx.AsyncByteStream):
        def __init__(self, index, body):
            self.index = index
            self.body = body

        async def __aiter__(self):
            body_started[self.index].set()
            await asyncio.to_thread(release_body.wait)
            yield self.body

    async def handler(request):
        if request.method == "HEAD":
            probe_started.set()
            await asyncio.to_thread(release_probe.wait)
            return httpx.Response(200, headers={"Content-Length": "8", "Accept-Ranges": "bytes"})
        value = request.headers.get("Range")
        start, end = map(int, value[6:].split("-")) if value else (0, 7)
        index = start // 4 if value else 0
        request_started[index].set()
        await asyncio.to_thread(release_request[index].wait)
        headers = {"Content-Length": str(end - start + 1)}
        if value:
            headers["Content-Range"] = f"bytes {start}-{end}/8"
        return httpx.Response(206 if value else 200, headers=headers,
                              stream=Stream(index, data[start:end + 1]))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with download.RichProgressView(console=Console(file=io.StringIO(), width=200)) as view:
            components = download.DownloadComponents(http_client=HttpxClient(client), progress_view=view)
            options = download.DownloadOptions(max_connections=configured_connections, min_part_size=4)
            with download.DownloadSession(components=components, options=options,
                                          max_total_connections=total_limit) as session:
                try:
                    task = session.rawRequest(download.DownloadTaskRequest(
                        "https://example.test/", tmp_path / "file"))
                    assert probe_started.wait(5)
                    view.refresh()
                    rows = [row for row in view._progress.tasks if row.visible]
                    assert [row.description for row in rows] == ["Sniffer"]
                    sniffer_id = rows[0].id
                    assert view._progress.columns[1].render(rows[0]).total is None
                    release_probe.set()
                    assert all(event.wait(5) for event in request_started)
                    view.refresh()
                    rows = {row.description: row for row in view._progress.tasks if row.visible}
                    names = ["Download"] if connections == 1 else ["Part-0", "Part-1"]
                    assert set(rows) == set(names) | ({"Download"} if connections > 1 else set())
                    assert rows[names[0]].id == sniffer_id
                    assert all(view._progress.columns[1].render(rows[name]).total is None for name in names)
                    release_request[0].set()
                    assert body_started[0].wait(5)
                    view.refresh()
                    assert view._progress.columns[1].render(rows[names[0]]).total == (8 if connections == 1 else 4)
                    if connections > 1:
                        assert view._progress.columns[1].render(rows["Part-1"]).total is None
                    for event in release_request:
                        event.set()
                    release_body.set()
                    assert task.result().path.read_bytes() == data
                finally:
                    release_probe.set()
                    for event in release_request:
                        event.set()
                    release_body.set()
    finally:
        asyncio.run(client.aclose())


def test_rich_view_range_fallback_reuses_sniffer_row(tmp_path):
    single_started = threading.Event()
    release_single = threading.Event()

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"abcdefgh"

    async def handler(request):
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": "8", "Accept-Ranges": "bytes"})
        if "Range" in request.headers:
            return httpx.Response(200, headers={"Content-Length": "8"}, stream=Stream())
        single_started.set()
        await asyncio.to_thread(release_single.wait)
        return httpx.Response(200, headers={"Content-Length": "8"}, stream=Stream())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with download.RichProgressView(console=Console(file=io.StringIO(), width=200)) as view:
            components = download.DownloadComponents(http_client=HttpxClient(client), progress_view=view)
            options = download.DownloadOptions(max_connections=2, min_part_size=4)
            with download.DownloadSession(components=components, options=options) as session:
                try:
                    task = session.rawRequest(download.DownloadTaskRequest(
                        "https://example.test/", tmp_path / "file"))
                    assert single_started.wait(5)
                    view.refresh()
                    rows = [row for row in view._progress.tasks if row.visible]
                    assert [row.description for row in rows] == ["Download"]
                    assert rows[0].fields["indeterminate"]
                    release_single.set()
                    assert task.result().path.read_bytes() == b"abcdefgh"
                finally:
                    release_single.set()
    finally:
        asyncio.run(client.aclose())


def test_cancel_removes_incomplete_files(tmp_path):
    started = threading.Event()

    class BlockingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"a"
            started.set()
            await asyncio.Event().wait()

    def handler(request):
        if request.method == "HEAD":
            return httpx.Response(405)
        return httpx.Response(200, stream=BlockingStream())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    components = download.DownloadComponents(http_client=HttpxClient(client))
    request = download.DownloadTaskRequest("https://example.test/", tmp_path / "file")
    try:
        with download.DownloadSession(options=download.DownloadOptions(chunk_size=1),
                                      components=components) as session:
            task = session.rawRequest(request)
            assert started.wait(5)
            assert task.cancel()
            assert task.event.wait(5)
            with pytest.raises(download.DownloadCancelledError):
                task.result()
            assert list(tmp_path.iterdir()) == []
    finally:
        asyncio.run(client.aclose())


def test_session_limits_connections_across_downloads(tmp_path):
    current = 0
    peak = 0
    gate = asyncio.Event()

    class TrackedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal current, peak
            current += 1
            peak = max(peak, current)
            if current == 2:
                gate.set()
            try:
                await gate.wait()
                yield b"ok"
            finally:
                current -= 1

    def handler(_request):
        return httpx.Response(200, headers={"Content-Length": "2"}, stream=TrackedStream())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    components = download.DownloadComponents(http_client=HttpxClient(client))
    try:
        with download.DownloadSession(components=components, max_total_connections=2) as session:
            tasks = [session.rawRequest(download.DownloadTaskRequest(
                "https://example.test/", tmp_path / str(index), method="POST")) for index in range(4)]
            for task in tasks:
                assert task.event.wait(5)
                assert task.result().path.read_bytes() == b"ok"
        assert peak == 2
    finally:
        asyncio.run(client.aclose())


def test_cancel_after_dynamic_split_cleans_all_parts(tmp_path):
    slow_started = asyncio.Event()
    never = asyncio.Event()
    split_started = threading.Event()
    content = bytes(range(32))

    class BlockingRange(httpx.AsyncByteStream):
        def __init__(self, start, end):
            self.start = start
            self.end = end

        async def __aiter__(self):
            if self.start == 0:
                await slow_started.wait()
                yield content[:16]
            else:
                if self.start == 16:
                    slow_started.set()
                else:
                    split_started.set()
                await never.wait()
                yield b""

    def handler(request):
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Content-Length": "32", "Accept-Ranges": "bytes", "ETag": '"v1"'})
        start, end = map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers["Range"]).groups())
        return httpx.Response(206, headers={"Content-Range": f"bytes {start}-{end}/32", "ETag": '"v1"'},
                              stream=BlockingRange(start, end))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    components = download.DownloadComponents(http_client=HttpxClient(client))
    options = download.DownloadOptions(max_connections=2, min_part_size=8, chunk_size=4)
    try:
        with download.DownloadSession(options=options, components=components) as session:
            task = session.rawRequest(download.DownloadTaskRequest("https://example.test/", tmp_path / "file"))
            assert split_started.wait(5)
            assert task.cancel()
            assert task.event.wait(5)
            with pytest.raises(download.DownloadCancelledError):
                task.result()
            assert len(task.subtasks) == 3
            assert all(part.progress.snapshot.status.value in ("succeeded", "cancelled") for part in task.subtasks)
            assert list(tmp_path.iterdir()) == []
    finally:
        asyncio.run(client.aclose())