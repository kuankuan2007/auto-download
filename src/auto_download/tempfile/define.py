"""Temporary storage interfaces."""

import abc
import pathlib


class TempFileBase(abc.ABC):
    supports_ordered_commit = False

    @abc.abstractmethod
    async def reset(self, index: int) -> None:
        """Discard an incomplete part before retrying."""

    @abc.abstractmethod
    async def write(self, index: int, data: bytes) -> None:
        """Append data to a part."""

    @abc.abstractmethod
    async def commit(self, count: int, overwrite: bool) -> None:
        """Merge the parts and publish the completed file."""

    async def commit_parts(self, indices: list[int], overwrite: bool) -> None:
        """Publish parts in the given order; older stores support creation order."""
        if indices != list(range(len(indices))):
            raise NotImplementedError("Temporary storage does not support ordered parts")
        await self.commit(len(indices), overwrite)

    def set_merge_listener(self, listener) -> None:
        """Optionally report cumulative bytes copied during commit."""

    @abc.abstractmethod
    async def clean(self) -> None:
        """Remove temporary data."""


class TempFileManagerBase(abc.ABC):
    @abc.abstractmethod
    async def create(self, target: pathlib.Path) -> TempFileBase:
        """Create temporary storage for one download."""

    async def aclose(self) -> None:
        """Release manager resources."""
