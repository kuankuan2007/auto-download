# auto-download

An asynchronous, interface-based downloader for Python 3.10 and later.
The 0.2 API is different from the legacy implementation in `auto_download._old`.

## Installation

```bash
pip install auto-download
```

## Python API

```python
from pathlib import Path
import auto_download as ad

request = ad.DownloadTaskRequest("https://example.com/file.zip", Path("file.zip"))
result = ad.request(request, max_retries=2, timeout=30.0)
print(result.path, result.bytes_written)
ad.shutdown()
```

`await ad.asyncRequest(request)` provides the asynchronous equivalent.
`ad.callbackRequest(request, callback)` returns a `DownloadTask` and calls
`callback(task)` once at completion. `ad.rawRequest(request)` also returns a
task immediately. Call `task.result(timeout)` or `await task.wait()` to obtain
the result or raise the download error. `task.done`, `task.status`,
`task.event`, `task.addListener(callback)`, and `task.cancel()` provide polling,
thread waiting, notification, and cancellation. The `threading.Event` signals
every terminal state, not just success. Listeners execute on callback threads.
The underlying `task.task` belongs to the session's event loop; use `wait()`
instead of awaiting it from another loop. Cancelling a waiter does not cancel
the download. Synchronous waiting must not run on an event loop thread.

## Session And Progress

```python
import httpx
import auto_download as ad

options = ad.DownloadOptions(
    max_retries=3,
    timeout=httpx.Timeout(30.0, connect=5.0),
    max_connections=4,
    min_part_size=4 * 1024 * 1024,
)
with ad.RichProgressView(show_parts=True) as view:
    components = ad.DownloadComponents(progress_view=view)
    with ad.DownloadSession(options=options, components=components) as session:
        result = session.request(request, timeout=None)
```

Per-request `options`, `max_retries`, `timeout`, and `components` override
session defaults. `max_retries` and `timeout` can also be passed directly to
`DownloadSession`. Timeout accepts HTTPX `Timeout` objects, numbers, tuples,
or `None`; `None` disables HTTPX timeouts. `max_retries=None` retries requests
indefinitely. Like the legacy version, retries also apply to POST and other
methods and may repeat side effects; use `max_retries=0` when this is unsafe.
A session shares a connection limit across its tasks,
configured by `max_total_connections` (default: the session's
`options.max_connections`); `max_connections` limits each individual task.
Inject a custom
`HttpClient`, `DownloadStrategy`, `TempFileManagerBase`, `ProgressView`, or
`progress_factory` through `DownloadComponents`. Injected resources are owned
and closed by the caller; session-created resources are closed by the session.
For asynchronous code use `async with DownloadSession(...)` and `await
session.asyncRequest(request)`. Closing a session cancels active downloads and
waits for cleanup. The module-level default session is lazily created and can
be closed with `shutdown()`.

HTTP interfaces are in `auto_download.clint.define`; `HttpxClient` is in
`auto_download.clint.httpd`. Temporary storage interfaces are exported by
`auto_download.tempfile`. A session owns one background event loop and can
run multiple tasks; each task owns its subtasks and progress model.
`DownloadTaskRequest` supports raw `body`, form `data`, and an optional
`status_checker(subtask, response)` that returns `None` to accept a response
or an exception to reject and retry it. To configure proxies, TLS verification,
or client certificates, inject an `HttpxClient` wrapping an appropriately
configured `httpx.AsyncClient` and close that client after the session.

Each task has a `Progress` and each subtask has a `ProgressTask`; snapshots
contain effective bytes, recent speed and integer retry counts. Idle connections
split the largest eligible remaining range, subject to `min_part_size`.
Range retries retain completed bytes; single-stream retries restart the stream.
Range support is probed when necessary, and unsupported ranges fall back to a
single stream. If the server supplies no strong ETag or Last-Modified header,
same-length resource changes during a multi-range download cannot be detected.
Existing targets
are protected unless `overwrite=True`; the destination directory must already
exist. Temporary files are created on the destination filesystem. Atomic
non-overwriting publication requires hard-link support on that filesystem. No
resume across process restarts is currently provided.

Custom temporary stores may enable dynamic splitting by setting
`supports_ordered_commit = True` and implementing `commit_parts(indices, overwrite)`
to merge part indices in the specified order. Stores without this capability
continue to use the original fixed-part commit contract.

## Command Line

```bash
auto-download https://example.com/file.zip -f file.zip -m 4 -r 3
auto-download https://example.com/file.zip --log-file download.log --file-log-level DEBUG --console-log-level INFO
auto-download --help
```

The Python library uses standard `auto_download` loggers and does not install
handlers or configure logging. Configure that logger in the host application
to receive session and download events. INFO records include probing, parts,
splitting and merging; WARNING records identify important recoveries such as
retries and fallback. DEBUG includes diagnostic request and failure details.

The CLI appends detailed INFO logs to `./auto-download.log` and displays
WARNING and above on the console by default. `--log-file`, `--file-log-level`,
and `--console-log-level` configure these independently; levels are DEBUG,
INFO, WARNING, ERROR and CRITICAL. `--quiet` hides progress, not logs.
`--rich-traceback` displays complete exception tracebacks on the console.
Unexpected failures report the log location and the DEBUG option. Logs can
contain sensitive exception details; review them before sharing.
Exit codes are 0 for success, 1 for failure, 2 for invalid arguments, and 130
for Ctrl+C (active downloads are cancelled and cleaned up).

## Development

```bash
uv sync --extra dev
uv run pytest
uv run pylint src/auto_download tests
```

End-to-end tests generate random files and verify their SHA-256 after download.
The regular suite covers 8 B, 8 KiB and 8 MiB files, including non-rangeable
8 KiB and 8 MiB responses. The 800 MiB and 8 GiB throttled-network cases are
opt-in and require enough temporary disk space for both source and destination:

```powershell
$env:AUTO_DOWNLOAD_RUN_LARGE_TESTS = "1"
uv run pytest tests/test_business_download.py -m large
```

The local server limits each response connection to 128 MiB/s and adds up to
0.5 ms of random jitter after each 1 MiB chunk.

## License

[Mulan Public License 2.0](./LICENSE).
