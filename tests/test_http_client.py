import asyncio

import httpx

from auto_download.clint.define import HttpRequest
from auto_download.clint.httpd import HttpxClient


def test_httpx_stream_closes_response():
    class ByteStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"abcdef"

    async def exercise():
        response = httpx.Response(200, stream=ByteStream())
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
            adapter = HttpxClient(client)
            async with adapter.stream(HttpRequest("https://example.test/")) as stream:
                assert stream.status_code == 200
                assert b"".join([part async for part in stream.iter_bytes(2)]) == b"abcdef"
            assert response.is_closed
            await adapter.aclose()
            assert not client.is_closed

    asyncio.run(exercise())