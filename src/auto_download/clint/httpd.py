"""HTTPX implementation of the streaming client interface."""

from contextlib import asynccontextmanager

import httpx

from .define import HttpClient, HttpRequest, HttpResponse


class HttpxResponse(HttpResponse):
    def __init__(self, response: httpx.Response):
        self._response = response
        self.status_code = response.status_code
        self.headers = response.headers

    def iter_bytes(self, chunk_size: int):
        return self._response.aiter_raw(chunk_size)


class HttpxClient(HttpClient):
    def __init__(self, client: httpx.AsyncClient | None = None):
        self._client = client
        self._owns_client = client is None

    def stream(self, request: HttpRequest):
        return self._stream(request)

    @asynccontextmanager
    async def _stream(self, request: HttpRequest):
        if self._client is None:
            self._client = httpx.AsyncClient()
        timeout = request.timeout
        if isinstance(timeout, tuple):
            timeout = httpx.Timeout(connect=timeout[0], read=timeout[1],
                                    write=timeout[2] if len(timeout) > 2 else None,
                                    pool=timeout[3] if len(timeout) > 3 else None)
        async with self._client.stream(
            request.method,
            request.url,
            headers=request.headers,
            params=request.params,
            content=request.body,
            data=request.data,
            timeout=timeout,
            follow_redirects=request.follow_redirects,
        ) as response:
            yield HttpxResponse(response)

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None
