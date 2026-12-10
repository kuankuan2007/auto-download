import asyncio

import pytest

from auto_download.tempfile import TempFileBase, TempFileManager


def test_atomic_commit_and_existing_target(tmp_path):
    async def exercise():
        target = tmp_path / "file"
        storage = await TempFileManager().create(target)
        await storage.reset(0)
        await storage.write(0, b"hello")
        await storage.commit(1, False)
        await storage.clean()
        assert target.read_bytes() == b"hello"
        storage = await TempFileManager().create(target)
        await storage.reset(0)
        await storage.write(0, b"new")
        with pytest.raises(FileExistsError):
            await storage.commit(1, False)
        await storage.clean()
        assert target.read_bytes() == b"hello"

    asyncio.run(exercise())


def test_legacy_storage_supports_fixed_part_commit():
    class LegacyStore(TempFileBase):
        def __init__(self):
            self.committed = None

        async def reset(self, index):
            pass

        async def write(self, index, data):
            pass

        async def commit(self, count, overwrite):
            self.committed = (count, overwrite)

        async def clean(self):
            pass

    async def exercise():
        storage = LegacyStore()
        await storage.commit_parts([0, 1], False)
        assert storage.committed == (2, False)
        assert not storage.supports_ordered_commit
        with pytest.raises(NotImplementedError):
            await storage.commit_parts([1, 0], False)

    asyncio.run(exercise())