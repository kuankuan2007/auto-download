"""Command-line interface for downloads."""

import argparse
import copy
import logging
import pathlib
import sys
from contextlib import contextmanager
from urllib.parse import unquote, urlsplit

from rich.console import Console
from rich.logging import RichHandler

from .progress import RichProgressView
from .task import DownloadComponents, DownloadOptions, DownloadSession, DownloadTaskRequest

LOGGER = logging.getLogger("auto_download.cli")
EXIT_SUCCESS = 0
EXIT_FAILURE = 1
EXIT_INTERRUPTED = 130


class _ConsoleHandler(RichHandler):
    def __init__(self, *, console, rich_traceback):
        super().__init__(console=console, show_time=False, show_path=False,
                         rich_tracebacks=rich_traceback, tracebacks_max_frames=0)
        self._show_traceback = rich_traceback

    def emit(self, record):
        if getattr(record, "file_only", False):
            return
        record = copy.copy(record)
        if not self._show_traceback:
            record.exc_info = None
            record.exc_text = None
        super().emit(record)


@contextmanager
def _logging(log_path, file_level, console_level, console, rich_traceback):
    logger = logging.getLogger("auto_download")
    previous_level, previous_propagate = logger.level, logger.propagate
    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    console_handler = _ConsoleHandler(console=console, rich_traceback=rich_traceback)
    file_handler.setLevel(file_level)
    file_handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-8s %(name)s [%(threadName)s] %(filename)s:%(lineno)d %(message)s"))
    console_handler.setLevel(console_level)
    console_handler.setFormatter(logging.Formatter("%(message)s"))
    logger.setLevel(min(file_level, console_level))
    logger.propagate = False
    logger.addHandler(file_handler)
    logger.addHandler(console_handler)
    try:
        yield
    finally:
        logger.removeHandler(console_handler)
        logger.removeHandler(file_handler)
        console_handler.close()
        file_handler.close()
        logger.setLevel(previous_level)
        logger.propagate = previous_propagate


def _wait_for_download(session, request):
    task = session.rawRequest(request)
    while not task.event.wait(0.25):
        pass
    return task.result()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="auto-download")
    parser.add_argument("url")
    parser.add_argument("-f", "--file", type=pathlib.Path)
    parser.add_argument("-m", "--max-connections", type=int, default=4)
    parser.add_argument("-r", "--retries", type=int, default=3)
    parser.add_argument("-H", "--header", action="append", default=[])
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--log-file", type=pathlib.Path, default=pathlib.Path("auto-download.log"),
                        help="log file path (default: ./auto-download.log)")
    levels = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
    parser.add_argument("--file-log-level", type=str.upper, choices=levels, default="INFO",
                        help="minimum file log level (default: INFO)")
    parser.add_argument("--console-log-level", type=str.upper, choices=levels, default="WARNING",
                        help="minimum console log level (default: WARNING)")
    parser.add_argument("--rich-traceback", action="store_true", help="show complete Rich tracebacks")
    arguments = parser.parse_args(argv)
    headers = {}
    for header in arguments.header:
        name, separator, value = header.partition(":")
        if not separator or not name.strip():
            parser.error("headers must have the form NAME: VALUE")
        headers[name.strip()] = value.strip()
    if arguments.max_connections < 1:
        parser.error("--max-connections must be positive")
    if arguments.retries < 0:
        parser.error("--retries must not be negative")
    if arguments.timeout < 0:
        parser.error("--timeout must not be negative")
    filename = pathlib.PurePosixPath(unquote(urlsplit(arguments.url).path)).name or "download"
    target = arguments.file or pathlib.Path(filename)
    console = Console(stderr=True)
    log_path = arguments.log_file.absolute()
    if (log_path.resolve() == target.resolve() or
            (log_path.exists() and target.exists() and log_path.samefile(target))):
        parser.error("--log-file must differ from the download destination")
    try:
        with _logging(log_path, logging.getLevelName(arguments.file_log_level),
                      logging.getLevelName(arguments.console_log_level), console, arguments.rich_traceback):
            try:
                options = DownloadOptions(max_connections=arguments.max_connections,
                                          max_retries=arguments.retries, timeout=arguments.timeout)
                request = DownloadTaskRequest(arguments.url, target, headers=headers,
                                              overwrite=arguments.overwrite)
                if arguments.quiet:
                    with DownloadSession(options=options) as session:
                        _wait_for_download(session, request)
                else:
                    with RichProgressView(console=console) as view:
                        with DownloadSession(options=options,
                                             components=DownloadComponents(progress_view=view)) as session:
                            _wait_for_download(session, request)
                return EXIT_SUCCESS
            except KeyboardInterrupt:
                LOGGER.info("Download interrupted by user")
                console.print("Interrupted by user.")
                return EXIT_INTERRUPTED
            except Exception as error:
                LOGGER.exception("Download failed", extra={"file_only": True})
                console.print(f"Download failed: {error}", markup=False, highlight=False)
                console.print(f"Log: {log_path}", markup=False, highlight=False, soft_wrap=True)
                console.print("For more detail, retry with --file-log-level DEBUG.")
                if arguments.rich_traceback:
                    console.print_exception(max_frames=0)
                return EXIT_FAILURE
    except KeyboardInterrupt:
        console.print("Interrupted by user.")
        return EXIT_INTERRUPTED
    except OSError as error:
        console.print(f"Cannot open log file {log_path}: {error}", markup=False, highlight=False, soft_wrap=True)
        console.print("Choose a writable path with --log-file.")
        return EXIT_FAILURE


if __name__ == "__main__":
    sys.exit(main())