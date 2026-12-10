import asyncio
import threading

import pytest

from auto_download.task.define import DownloadCancelledError, DownloadError, DownloadResult, DownloadTaskRequest
from auto_download.task.session import DownloadComponents, DownloadSession
from auto_download.task.strategy import DownloadStrategy


class ImmediateStrategy(DownloadStrategy):
    async def download(self, context):
        return DownloadResult(context.task.request, context.task.request.save_path, 0, 0)


class BlockingStrategy(DownloadStrategy):
    async def download(self, context):
        await asyncio.Event().wait()


def test_result_listener_and_async_wait(tmp_path):
    request = DownloadTaskRequest("https://example.test/", tmp_path / "file")
    with DownloadSession(components=DownloadComponents(strategy=ImmediateStrategy())) as session:
        task = session.rawRequest(request)
        assert task.event.wait(5)
        assert task.done and task.result().path == request.save_path
        called = threading.Event()
        seen = []
        task.addListener(lambda completed: (seen.append(completed), called.set()))
        assert called.wait(5)
        assert seen == [task]
        assert asyncio.run(task.wait()).path == request.save_path


def test_close_cancels_active_task(tmp_path):
    request = DownloadTaskRequest("https://example.test/", tmp_path / "file")
    session = DownloadSession(components=DownloadComponents(strategy=BlockingStrategy()))
    task = session.rawRequest(request)
    session.close()
    assert task.event.wait(5)
    with pytest.raises(DownloadCancelledError):
        task.result()
    with pytest.raises(RuntimeError, match="closed"):
        session.rawRequest(request)
    session.close()


def test_cancel_waiter_does_not_cancel_download(tmp_path):
    async def exercise():
        request = DownloadTaskRequest("https://example.test/", tmp_path / "file")
        async with DownloadSession(components=DownloadComponents(strategy=BlockingStrategy())) as session:
            task = session.rawRequest(request)
            waiter = asyncio.create_task(task.wait())
            await asyncio.sleep(0)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            assert not task.done
            assert task.cancel()
            with pytest.raises(DownloadCancelledError):
                await task.wait()

    asyncio.run(exercise())


def test_invalid_strategy_result_finishes_with_error(tmp_path):
    class InvalidStrategy(DownloadStrategy):
        async def download(self, context):
            return None

    request = DownloadTaskRequest("https://example.test/", str(tmp_path / "file"))
    with DownloadSession(components=DownloadComponents(strategy=InvalidStrategy())) as session:
        task = session.rawRequest(request)
        assert task.event.wait(5)
        with pytest.raises(DownloadError, match="invalid result"):
            task.result()
        assert request.save_path == tmp_path / "file"