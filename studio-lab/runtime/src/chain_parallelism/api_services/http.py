"""Async HTTP transport for the media gateway.

Host and Basic credential are injected (from settings in production). Paths
come from the catalogs. Retries cover dropped connections and 429/5xx only.
"""

from __future__ import annotations

import asyncio
import logging
import random
from typing import Any, Final, Literal
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import ConfigDict, ValidationError

from chain_parallelism.api_services.errors import (
    MediaAuthError,
    MediaBusinessError,
    MediaConnectionError,
    MediaHTTPError,
    MediaRateLimitError,
    MediaResponseError,
)
from chain_parallelism.api_services.schemas import BUSINESS_SUCCESS_CODE, MediaEnvelope
from chain_parallelism.llm_gateway.client import build_authorization

logger = logging.getLogger("chain_parallelism.api_services")

DEFAULT_MAX_RETRIES: Final = 2
DEFAULT_BACKOFF_SECONDS: Final = 0.5
RETRYABLE_STATUS: Final = frozenset({408, 425, 429, 500, 502, 503, 504})
_MAX_ERROR_BODY_CHARS: Final = 500
_MAX_BACKOFF_SECONDS: Final = 8.0

HttpMethod = Literal["GET", "POST"]


class _RecordedMediaEnvelope(MediaEnvelope):
    """严格同步接口保留额外响应字段，供业务层单独归档，不写普通日志。"""

    model_config = ConfigDict(populate_by_name=True, extra="allow")


def _truncate(body: str) -> str:
    if len(body) <= _MAX_ERROR_BODY_CHARS:
        return body
    return f"{body[:_MAX_ERROR_BODY_CHARS]}...[truncated]"


def parse_envelope(
    response: httpx.Response, *, expected_status: int | None = None,
) -> MediaEnvelope:
    status = response.status_code
    if status in (401, 403):
        raise MediaAuthError(status, _truncate(response.text))
    if status == 429:
        raise MediaRateLimitError(status, _truncate(response.text))
    if status >= 400:
        raise MediaHTTPError(status, _truncate(response.text))
    # 同步付费接口可要求准确的成功状态，防止把 202 受理当成最终结果。
    if expected_status is not None and status != expected_status:
        raise MediaResponseError(f"media API expected HTTP {expected_status}, got {status}")

    try:
        payload: Any = response.json()
    except ValueError as exc:
        raise MediaResponseError(
            f"media API returned a non-JSON body: {_truncate(response.text)}"
        ) from exc

    if expected_status is not None and (
        not isinstance(payload, dict) or type(payload.get("code")) is not int
    ):
        raise MediaResponseError("media API success code must be an integer")

    try:
        envelope_type = _RecordedMediaEnvelope if expected_status is not None else MediaEnvelope
        parsed = envelope_type.model_validate(payload)
    except ValidationError as exc:
        raise MediaResponseError(f"unexpected media API payload: {exc}") from exc

    if parsed.code != BUSINESS_SUCCESS_CODE:
        raise MediaBusinessError(parsed.code, parsed.message or "")
    return parsed


class MediaHttpClient:
    """One pooled ``AsyncClient`` for image POSTs and Wan POST/GET."""

    def __init__(
        self,
        *,
        base_url: str,
        credential: str,
        timeout: float,
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff_seconds: float = DEFAULT_BACKOFF_SECONDS,
        async_http_client: httpx.AsyncClient | None = None,
    ) -> None:
        host = base_url.strip().rstrip("/")
        if not host:
            raise ValueError("media API base_url must not be empty")
        self._base_url = host
        self._headers = {
            "Authorization": build_authorization(credential),
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        self._timeout = timeout
        self._max_retries = max(0, max_retries)
        self._backoff_seconds = backoff_seconds
        self._async = async_http_client
        self._owns_async = async_http_client is None

    def url(self, path: str, *, origin_relative: bool = False) -> str:
        if origin_relative:
            # 只允许同源根路径，不能借此把 Basic 凭证发送到另一个域名。
            base, target = urlsplit(self._base_url), urlsplit(path)
            if (
                base.scheme not in {"http", "https"}
                or not base.hostname
                or base.username
                or base.password
                or target.scheme
                or target.netloc
                or not path.startswith("/")
                or path.startswith("//")
                or "\\" in path
                or target.query
                or target.fragment
            ):
                raise ValueError("origin-relative media route must be a same-origin absolute path")
            return urlunsplit((base.scheme, base.netloc, target.path, "", ""))
        return f"{self._base_url}/{path.lstrip('/')}"

    def _client(self) -> httpx.AsyncClient:
        if self._async is None:
            self._async = httpx.AsyncClient(timeout=self._timeout)
        return self._async

    async def aclose(self) -> None:
        if self._async is not None and self._owns_async:
            await self._async.aclose()
            self._async = None

    def _should_retry(self, status_code: int, attempt: int) -> bool:
        return attempt < self._max_retries and status_code in RETRYABLE_STATUS

    def _delay(self, attempt: int, retry_after: str | None) -> float:
        if retry_after:
            try:
                return min(float(retry_after), _MAX_BACKOFF_SECONDS)
            except ValueError:
                pass
        base = min(self._backoff_seconds * (2**attempt), _MAX_BACKOFF_SECONDS)
        return base * (0.5 + random.random() / 2)

    async def request(
        self,
        method: HttpMethod,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        timeout: float | None = None,
        max_retries: int | None = None,
        origin_relative: bool = False,
        expected_status: int | None = None,
    ) -> MediaEnvelope:
        url = self.url(path, origin_relative=origin_relative)
        client = self._client()
        last_error: Exception | None = None
        request_timeout = timeout if timeout is not None else self._timeout
        retries = self._max_retries if max_retries is None else max(0, max_retries)

        for attempt in range(retries + 1):
            try:
                response = await client.request(
                    method,
                    url,
                    json=json_body,
                    headers=self._headers,
                    timeout=request_timeout,
                )
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt >= retries:
                    break
                await asyncio.sleep(self._delay(attempt, None))
                continue

            if attempt < retries and response.status_code in RETRYABLE_STATUS:
                logger.warning(
                    "media API returned %s, retrying (attempt %s/%s)",
                    response.status_code,
                    attempt + 1,
                    retries,
                )
                await asyncio.sleep(self._delay(attempt, response.headers.get("Retry-After")))
                continue
            return parse_envelope(response, expected_status=expected_status)

        raise MediaConnectionError(
            f"media API unreachable after {retries + 1} attempt(s): {last_error}"
        ) from last_error

    async def post_json(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        timeout: float | None = None,
        max_retries: int | None = None,
        origin_relative: bool = False,
        expected_status: int | None = None,
    ) -> MediaEnvelope:
        return await self.request(
            "POST",
            path,
            json_body=payload,
            timeout=timeout,
            max_retries=max_retries,
            origin_relative=origin_relative,
            expected_status=expected_status,
        )

    async def get_json(self, path: str, *, timeout: float | None = None) -> MediaEnvelope:
        return await self.request("GET", path, timeout=timeout)

    async def get_bytes(self, url: str, *, timeout: float | None = None) -> tuple[bytes, str]:
        """GET an absolute image URL. Does not send the media-API Authorization header."""

        target = url.strip()
        if not target.lower().startswith(("http://", "https://")):
            raise MediaResponseError("image URL must be http or https")
        client = self._client()
        last_error: Exception | None = None
        request_timeout = timeout if timeout is not None else self._timeout
        headers = {"Accept": "image/*,*/*;q=0.8"}

        for attempt in range(self._max_retries + 1):
            try:
                response = await client.get(target, headers=headers, timeout=request_timeout)
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt >= self._max_retries:
                    break
                await asyncio.sleep(self._delay(attempt, None))
                continue

            if self._should_retry(response.status_code, attempt):
                logger.warning(
                    "image URL returned %s, retrying (attempt %s/%s)",
                    response.status_code,
                    attempt + 1,
                    self._max_retries,
                )
                await asyncio.sleep(self._delay(attempt, response.headers.get("Retry-After")))
                continue
            if response.status_code >= 400:
                raise MediaHTTPError(response.status_code, _truncate(response.text))
            body = response.content
            if not body:
                raise MediaResponseError("image URL returned empty body")
            return body, response.headers.get("content-type", "")

        raise MediaConnectionError(
            f"image URL unreachable after {self._max_retries + 1} attempt(s): {last_error}"
        ) from last_error


__all__ = [
    "DEFAULT_BACKOFF_SECONDS",
    "DEFAULT_MAX_RETRIES",
    "MediaHttpClient",
    "RETRYABLE_STATUS",
    "parse_envelope",
]
