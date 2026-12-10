"""Interfaces for streaming HTTP requests."""

from __future__ import annotations

import abc
import dataclasses
from collections.abc import AsyncIterator, Mapping
from typing import AsyncContextManager

import httpx

Timeout = httpx.Timeout | float | None | tuple[float | None, ...]


@dataclasses.dataclass(frozen=True)
class HttpRequest:
    url: str
    method: str = "GET"
    headers: Mapping[str, str] = dataclasses.field(default_factory=dict)
    params: Mapping[str, str] | None = None
    body: bytes | None = None
    timeout: Timeout = 30.0
    follow_redirects: bool = True
    data: Mapping[str, str] | None = None


class HttpResponse(abc.ABC):
    status_code: int
    headers: Mapping[str, str]

    @abc.abstractmethod
    def iter_bytes(self, chunk_size: int) -> AsyncIterator[bytes]:
        """Iterate without buffering the whole body."""


class HttpClient(abc.ABC):
    @abc.abstractmethod
    def stream(self, request: HttpRequest) -> AsyncContextManager[HttpResponse]:
        """Open a response, closing it on context exit."""

    async def aclose(self) -> None:
        """Release client resources."""
