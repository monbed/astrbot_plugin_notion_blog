"""Minimal async client for the official Notion REST API.

The API version is fixed at ``2026-12-01`` and is not configurable: defaults
and accepted parameters differ between versions, and the plugin builds its
requests for this one only.
"""

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from .errors import BlogError, NotionError

NOTION_VERSION = "2026-12-01"
DEFAULT_BASE_URL = "https://api.notion.com/v1"

# How many times one call is retried after the first attempt.
MAX_RETRIES = 3
# A Retry-After longer than this is reported instead of awaited, because the
# tool call itself would time out first.
MAX_RETRY_AFTER = 30.0

_OVERLOAD_STATUSES = {429, 529}
_SERVER_ERROR_STATUSES = {500, 502, 503, 504}


class RateLimiter:
    """Space request starts evenly.

    Notion allows 180 requests per minute per connection on most plans and
    about three data source queries per second, so one request every 0.34 s
    stays inside both limits.
    """

    def __init__(
        self,
        min_interval: float = 0.34,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._min_interval = max(0.0, min_interval)
        self._sleep = sleep
        self._clock = clock
        self._next_start = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        """Wait until the next request may start."""
        async with self._lock:
            now = self._clock()
            delay = self._next_start - now
            if delay > 0:
                await self._sleep(delay)
                now = self._next_start
            self._next_start = now + self._min_interval


class NotionClient:
    """Send authenticated requests and turn failures into ``NotionError``."""

    def __init__(
        self,
        token: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        http: Any = None,
        logger: logging.Logger | None = None,
        limiter: RateLimiter | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._token = token.strip()
        self._base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self._http = http
        self._logger = logger or logging.getLogger(__name__)
        self._limiter = limiter or RateLimiter()
        self._sleep = sleep

    @property
    def configured(self) -> bool:
        """Whether a token is available."""
        return bool(self._token)

    async def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        idempotent: bool | None = None,
    ) -> dict[str, Any]:
        """Call the API and return the decoded JSON object.

        Args:
            method: HTTP method.
            path: Path below the API base, for example ``/pages/<id>``.
            body: JSON body.
            params: Query parameters; list values are sent as repeated keys.
            files: Multipart form files (used only by the file upload send
                endpoint, which must not receive a JSON body).
            idempotent: Whether repeating the call is harmless. Defaults to
                True for GET. Pass True for read-only POSTs such as queries.

        Raises:
            BlogError: The plugin is not configured.
            NotionError: The call failed.
        """
        if not self._token:
            raise BlogError(
                "还没有配置 Notion Token。请在 AstrBot 的插件配置里填写 notion_token。"
            )
        if self._http is None:
            raise BlogError("插件还没有完成初始化，请稍后再试。")
        method = method.upper()
        safe = method == "GET" if idempotent is None else idempotent
        url = f"{self._base_url}/{path.lstrip('/')}"
        # Content-Type is left to httpx: it differs for JSON and multipart.
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Notion-Version": NOTION_VERSION,
        }
        kwargs: dict[str, Any] = {"headers": headers}
        if params:
            kwargs["params"] = params
        if files is not None:
            kwargs["files"] = files
        elif body is not None:
            kwargs["json"] = body

        attempt = 0
        while True:
            attempt += 1
            await self._limiter.wait()
            try:
                response = await self._http.request(method, url, **kwargs)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                # The request never reached Notion, so any method may retry.
                if attempt <= MAX_RETRIES:
                    await self._sleep(self._backoff(attempt))
                    continue
                self._logger.error(
                    "Notion API %s %s: cannot connect (%s)",
                    method,
                    path,
                    type(exc).__name__,
                )
                raise NotionError(
                    "连接不上 Notion API，请检查网络、代理或 api_base_url 配置。"
                ) from exc
            except httpx.HTTPError as exc:
                if safe and attempt <= MAX_RETRIES:
                    await self._sleep(self._backoff(attempt))
                    continue
                self._logger.error(
                    "Notion API %s %s: %s", method, path, type(exc).__name__
                )
                reason = (
                    "请求超时"
                    if isinstance(exc, httpx.TimeoutException)
                    else f"网络错误（{type(exc).__name__}）"
                )
                raise NotionError(reason, uncertain=not safe) from exc

            status = response.status_code
            if 200 <= status < 300:
                return self._decode(response)

            error = self._error_from(response, uncertain=not safe and status >= 500)
            delay = self._retry_delay(error, response, safe, attempt)
            if delay is None:
                self._logger.warning(
                    "Notion API %s %s -> %s %s: %s",
                    method,
                    path,
                    status,
                    error.code,
                    error.message[:300],
                )
                raise error
            await self._sleep(delay)

    @staticmethod
    def _backoff(attempt: int) -> float:
        """Exponential backoff with jitter, in seconds."""
        return min(8.0, 2.0 ** (attempt - 1)) + random.uniform(0, 0.3)

    @staticmethod
    def _decode(response: Any) -> dict[str, Any]:
        """Return the JSON object of a successful response."""
        if not response.content:
            return {}
        try:
            data = response.json()
        except ValueError as exc:
            raise NotionError(
                "Notion 返回了无法解析的内容。", status=response.status_code
            ) from exc
        return data if isinstance(data, dict) else {"data": data}

    @staticmethod
    def _error_from(response: Any, *, uncertain: bool) -> NotionError:
        """Build a ``NotionError`` from an error response."""
        code = ""
        message = ""
        additional: dict[str, Any] = {}
        try:
            data = response.json()
        except ValueError:
            data = None
        if isinstance(data, dict):
            code = str(data.get("code") or "")
            message = str(data.get("message") or "")
            extra = data.get("additional_data")
            if isinstance(extra, dict):
                additional = extra
        if not message:
            message = str(getattr(response, "text", "") or "")[:300]
        return NotionError(
            message,
            status=response.status_code,
            code=code,
            additional_data=additional,
            uncertain=uncertain,
        )

    def _retry_delay(
        self, error: NotionError, response: Any, safe: bool, attempt: int
    ) -> float | None:
        """Return how long to wait before retrying, or None to give up.

        Follows the retry guidance in Notion's request limits reference:
        429 and 529 are always retryable (the request was not processed);
        other 5xx responses only for idempotent requests, because a write can
        be saved and still return 503.
        """
        if attempt > MAX_RETRIES:
            return None
        status = error.status
        if status in _OVERLOAD_STATUSES:
            reason = error.additional_data.get("rate_limit_reason")
            if reason == "public_api_request_blocked":
                return None
            wait = self._retry_after(error, response)
            if wait is None:
                wait = float(2**attempt)
            if wait > MAX_RETRY_AFTER:
                return None
            return wait + random.uniform(0, 0.3)
        if status == 409 and error.code == "conflict_error":
            # The transaction was not applied; a short pause usually clears it.
            return 0.5 * attempt if attempt <= 2 else None
        if status in _SERVER_ERROR_STATUSES and safe:
            return self._backoff(attempt)
        return None

    @staticmethod
    def _retry_after(error: NotionError, response: Any) -> float | None:
        """Read the wait time from the header or the error body."""
        candidates = [
            response.headers.get("Retry-After"),
            error.additional_data.get("retry_after"),
        ]
        for value in candidates:
            try:
                return max(0.0, float(value))
            except (TypeError, ValueError):
                continue
        return None
