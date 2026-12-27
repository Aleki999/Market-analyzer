"""HTTP with retries, rate limits and errors that never contain keys."""

import time
from collections.abc import Callable

import httpx


class SourceError(RuntimeError):
    """A source could not be read. The message is safe to log."""


class Http:
    def __init__(self, *, headers: dict[str, str] | None = None, min_interval: float = 0,
                 attempts: int = 4, transport: httpx.BaseTransport | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        self._client = httpx.Client(headers=headers, timeout=30, follow_redirects=True,
                                    transport=transport)
        self._min_interval, self._attempts, self._sleep = min_interval, attempts, sleep
        self._last = -float("inf")

    def request(self, method: str, url: str, *,
                stop: Callable[[bytes], bool] | None = None, **kwargs) -> httpx.Response:
        """Send a request. `stop` ends a long download early, once enough of it has arrived."""
        where = f"{method} {httpx.URL(url).copy_with(query=None)}"  # queries can hold keys
        for attempt in range(1, self._attempts + 1):
            if (wait := self._last + self._min_interval - time.monotonic()) > 0:
                self._sleep(wait)
            self._last = time.monotonic()
            delay = 2.0 ** attempt
            try:
                with self._client.stream(method, url, **kwargs) as response:
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        body += chunk
                        if stop and response.is_success and stop(bytes(body[-len(chunk) - 64:])):
                            break
            except httpx.TransportError as e:
                problem = type(e).__name__
            else:
                if response.is_success:
                    response._content = bytes(body)
                    return response
                problem = f"status {response.status_code}"
                if response.status_code != 429 and response.status_code < 500:
                    raise SourceError(f"{where}: {problem}: {bytes(body[:200]).decode(errors='replace')}")
                if response.status_code == 429:
                    delay = 15.0 * attempt  # limits are often per minute
                try:
                    delay = max(delay, float(response.headers.get("retry-after", 0)))
                except ValueError:
                    pass
                if delay > 120:
                    break  # let the next scheduled run try instead
            if attempt < self._attempts:
                self._sleep(delay)
        raise SourceError(f"{where}: {problem} after {attempt} attempts") from None

    def get(self, url: str, **kwargs) -> httpx.Response:
        return self.request("GET", url, **kwargs)

    def json(self, url: str, *, method: str = "GET", **kwargs):
        response = self.request(method, url, **kwargs)
        try:
            return response.json()
        except ValueError:
            where = httpx.URL(url).copy_with(query=None)
            raise SourceError(f"{method} {where}: not JSON: {response.text[:200]!r}") from None
