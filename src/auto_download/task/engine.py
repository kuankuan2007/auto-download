"""Concurrent task orchestration."""

import asyncio

from .define import DownloadTaskStatus
from .strategy import DownloadContext


class DownloadEngine:
    def __init__(self, max_active_tasks: int = 8):
        if max_active_tasks < 1:
            raise ValueError("max_active_tasks must be positive")
        self._semaphore = asyncio.Semaphore(max_active_tasks)

    async def run(self, context: DownloadContext, strategy):
        async with self._semaphore:
            with context.task._lock:
                context.task._status = DownloadTaskStatus.RUNNING
            return await strategy.download(context)