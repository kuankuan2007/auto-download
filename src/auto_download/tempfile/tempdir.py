"""Local temporary storage with same-filesystem atomic publication."""

import asyncio
import os
import pathlib
import shutil
import tempfile

from .define import TempFileManagerBase, TempFileBase


async def run_io(function, *args):
    operation = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(operation)
    except asyncio.CancelledError:
        await operation
        raise


class TempFile(TempFileBase):
    supports_ordered_commit = True

    def __init__(self, target: pathlib.Path, root: pathlib.Path):
        self.target = target
        self.root = root
        self._merge_listener = None

    def set_merge_listener(self, listener) -> None:
        self._merge_listener = listener

    def _part(self, index: int) -> pathlib.Path:
        return self.root / str(index)

    async def reset(self, index: int) -> None:
        await run_io(self._part(index).write_bytes, b"")

    async def write(self, index: int, data: bytes) -> None:
        def append():
            with self._part(index).open("ab") as stream:
                stream.write(data)
        await run_io(append)

    async def commit(self, count: int, overwrite: bool) -> None:
        await self.commit_parts(list(range(count)), overwrite)

    async def commit_parts(self, indices: list[int], overwrite: bool) -> None:
        def publish():
            merged = self.root / "merged"
            copied = 0
            with merged.open("wb") as output:
                for index in indices:
                    with self._part(index).open("rb") as part:
                        while True:
                            data = part.read(1024 * 1024)
                            if not data:
                                break
                            output.write(data)
                            copied += len(data)
                            if self._merge_listener is not None:
                                self._merge_listener(copied)
            if overwrite:
                os.replace(merged, self.target)
            else:
                os.link(merged, self.target)
                merged.unlink()
        await run_io(publish)

    async def clean(self) -> None:
        await run_io(shutil.rmtree, self.root)


class TempFileManager(TempFileManagerBase):
    async def create(self, target: pathlib.Path) -> TempFile:
        target = pathlib.Path(target).absolute()
        operation = asyncio.create_task(asyncio.to_thread(
            tempfile.mkdtemp, ".tmp", ".auto-download-", target.parent))
        try:
            root = await asyncio.shield(operation)
        except asyncio.CancelledError:
            root = await operation
            await run_io(shutil.rmtree, root)
            raise
        return TempFile(target, pathlib.Path(root))
