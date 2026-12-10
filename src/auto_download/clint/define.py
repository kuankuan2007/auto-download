import abc
import dataclasses
import io


@dataclasses.dataclass
class HttpRequest:
    url: str
    method: str = "GET"
    headers: dict[str, str] = dataclasses.field(default_factory=dict)
    body: bytes | io.BytesIO | None = None


@dataclasses.dataclass
class HttpResponse:
    status_code: int
    headers: dict[str, str]
    body: io.BytesIO


class HttpClient(abc.ABC):
    @abc.abstractmethod
    async def request(self, req: HttpRequest) -> HttpResponse:
        ...
