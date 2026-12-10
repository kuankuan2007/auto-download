from .define import HttpClient, HttpResponse, HttpRequest
import httpx
import io

class HttpxClient(HttpClient):
    client: httpx.AsyncClient
    def __init__(self, client: httpx.AsyncClient = httpx.AsyncClient()):
        self.client = client
    async def request(self, req: HttpRequest) -> HttpResponse:
        resp = await self.client.send(httpx.Request(
            method=req.method,
            url=req.url,
            headers=req.headers,
            content=req.body if isinstance(req.body, bytes) else None
        ))
        return HttpResponse(
            status_code=resp.status_code,
            headers=dict(resp.headers),
            body=io.BytesIO(resp.content),
        )
