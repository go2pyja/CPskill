"""独立的 Responses 传输层；复用连接池的客户端不保存任何对话状态。"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx

from chain_parallelism.llm_gateway.client import (
    DEFAULT_BACKOFF_SECONDS,
    DEFAULT_MAX_RETRIES,
    DEFAULT_TIMEOUT_SECONDS,
    RETRYABLE_STATUS,
    build_authorization,
)
from chain_parallelism.llm_gateway.errors import (
    GatewayAuthError,
    GatewayBusinessError,
    GatewayConnectionError,
    GatewayHTTPError,
    GatewayRateLimitError,
    ResponsesProtocolError,
)
from chain_parallelism.llm_gateway.responses.events import ResponsesSSEDecoder, completed_result
from chain_parallelism.llm_gateway.responses.schemas import (
    DEFAULT_RESPONSES_PATH,
    ResponsesProvider,
    ResponsesRequest,
    ResponsesResult,
    responses_provider,
)

_SETUP_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


def parse_response(response: httpx.Response, *, native: bool = False) -> ResponsesResult:
    status, body = response.status_code, response.text[:500]
    if status in (401, 403):
        raise GatewayAuthError(status, body)
    if status == 429:
        raise GatewayRateLimitError(status, body)
    if not 200 <= status < 300:
        raise GatewayHTTPError(status, body)
    try:
        payload = response.json()
    except ValueError as exc:
        raise ResponsesProtocolError("Responses endpoint returned non-JSON body") from exc
    if native:
        return completed_result(payload)
    if not isinstance(payload, dict) or type(payload.get("code")) is not int:
        raise ResponsesProtocolError("invalid Responses gateway envelope")
    if payload["code"] != 200:
        raise GatewayBusinessError(payload["code"], str(payload.get("message") or "")[:500])
    return completed_result(payload.get("data"))


class ResponsesClient:
    def __init__(
        self,
        *,
        base_url: str,
        credential: str,
        path: str = DEFAULT_RESPONSES_PATH,
        provider: ResponsesProvider | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff_seconds: float = DEFAULT_BACKOFF_SECONDS,
        http_client: httpx.Client | None = None,
        async_http_client: httpx.AsyncClient | None = None,
    ):
        if not base_url.strip():
            raise ValueError("gateway base_url must not be empty")
        self.url = f"{base_url.rstrip('/')}/{path.lstrip('/')}"
        self.provider = provider or responses_provider(path)
        self._headers = {
            "Authorization": f"Bearer {credential.strip()}" if self.provider == "newapi" else build_authorization(credential),
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        self._timeout, self._max_retries = timeout, max(0, max_retries)
        self._backoff = max(0, backoff_seconds)
        self._sync, self._async = http_client, async_http_client
        self._owns_sync, self._owns_async = http_client is None, async_http_client is None
        self._lock = threading.Lock()

    def _sync_client(self):
        if self._sync is None:
            with self._lock:
                if self._sync is None:
                    self._sync = httpx.Client(timeout=self._timeout)
        return self._sync

    def _async_client(self):
        if self._async is None:
            self._async = httpx.AsyncClient(timeout=self._timeout)
        return self._async

    def close(self):
        if self._sync is not None and self._owns_sync:
            self._sync.close()
            self._sync = None

    async def aclose(self):
        if self._async is not None and self._owns_async:
            await self._async.aclose()
            self._async = None

    def _retry(self, response: httpx.Response, attempt: int) -> bool:
        return attempt < self._max_retries and response.status_code in RETRYABLE_STATUS

    def _payload(self, request: ResponsesRequest, *, stream: bool = False):
        if request.provider != self.provider:
            raise ValueError("Responses request provider does not match the endpoint path")
        return request.model_copy(update={"stream": stream}).to_payload()

    def _delay(self, attempt: int, response: httpx.Response | None = None) -> float:
        if response is not None:
            try:
                return max(0, min(float(response.headers["Retry-After"]), 8))
            except (KeyError, ValueError):
                pass
        return min(self._backoff * 2**attempt, 8)

    @staticmethod
    def _connection_error(exc: httpx.HTTPError, *, opened: bool = False):
        return GatewayConnectionError(
            f"Responses {'SSE interrupted' if opened else 'request failed'} "
            f"({type(exc).__name__}); request not replayed",
            retryable=not opened and isinstance(exc, _SETUP_ERRORS),
        )

    def complete(self, request: ResponsesRequest) -> ResponsesResult:
        if request.stream:
            raise ValueError("use ResponsesClient.stream() for stream=True")
        payload = self._payload(request)
        for attempt in range(self._max_retries + 1):
            try:
                response = self._sync_client().post(
                    self.url, json=payload, headers=self._headers
                )
            except httpx.HTTPError as exc:
                if not isinstance(exc, _SETUP_ERRORS) or attempt == self._max_retries:
                    raise self._connection_error(exc) from exc
                time.sleep(self._delay(attempt))
                continue
            if not self._retry(response, attempt):
                return parse_response(response, native=self.provider == "newapi")
            time.sleep(self._delay(attempt, response))
        raise AssertionError("unreachable")

    async def acomplete(self, request: ResponsesRequest) -> ResponsesResult:
        if request.stream:
            raise ValueError("use ResponsesClient.astream() for stream=True")
        payload = self._payload(request)
        for attempt in range(self._max_retries + 1):
            try:
                response = await self._async_client().post(
                    self.url, json=payload, headers=self._headers
                )
            except httpx.HTTPError as exc:
                if not isinstance(exc, _SETUP_ERRORS) or attempt == self._max_retries:
                    raise self._connection_error(exc) from exc
                await asyncio.sleep(self._delay(attempt))
                continue
            if not self._retry(response, attempt):
                return parse_response(response, native=self.provider == "newapi")
            await asyncio.sleep(self._delay(attempt, response))
        raise AssertionError("unreachable")

    @staticmethod
    def _is_sse(response):
        return (
            200 <= response.status_code < 300
            and response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            == "text/event-stream"
        )

    def stream(self, request: ResponsesRequest) -> Iterator[dict[str, Any]]:
        payload = self._payload(request, stream=True)
        for attempt in range(self._max_retries + 1):
            opened = False
            try:
                with self._sync_client().stream(
                    "POST",
                    self.url,
                    json=payload,
                    headers={**self._headers, "Accept": "text/event-stream"},
                ) as response:
                    if self._retry(response, attempt):
                        delay = self._delay(attempt, response)
                    else:
                        if not self._is_sse(response):
                            response.read()
                            parse_response(response, native=self.provider == "newapi")
                            raise ResponsesProtocolError(
                                "Responses stream=True returned JSON instead of SSE"
                            )
                        opened = True
                        response.encoding = "utf-8"
                        decoder = ResponsesSSEDecoder()
                        for line in response.iter_lines():
                            event = decoder.feed(line)
                            if event is not None:
                                yield event
                            if decoder.done:
                                break
                        decoder.finish()
                        return
            except httpx.HTTPError as exc:
                if opened or not isinstance(exc, _SETUP_ERRORS) or attempt == self._max_retries:
                    raise self._connection_error(exc, opened=opened) from exc
                delay = self._delay(attempt)
            time.sleep(delay)

    async def astream(self, request: ResponsesRequest) -> AsyncIterator[dict[str, Any]]:
        payload = self._payload(request, stream=True)
        for attempt in range(self._max_retries + 1):
            opened = False
            try:
                async with self._async_client().stream(
                    "POST",
                    self.url,
                    json=payload,
                    headers={**self._headers, "Accept": "text/event-stream"},
                ) as response:
                    if self._retry(response, attempt):
                        delay = self._delay(attempt, response)
                    else:
                        if not self._is_sse(response):
                            await response.aread()
                            parse_response(response, native=self.provider == "newapi")
                            raise ResponsesProtocolError(
                                "Responses stream=True returned JSON instead of SSE"
                            )
                        opened = True
                        response.encoding = "utf-8"
                        decoder = ResponsesSSEDecoder()
                        async for line in response.aiter_lines():
                            event = decoder.feed(line)
                            if event is not None:
                                yield event
                            if decoder.done:
                                break
                        decoder.finish()
                        return
            except httpx.HTTPError as exc:
                if opened or not isinstance(exc, _SETUP_ERRORS) or attempt == self._max_retries:
                    raise self._connection_error(exc, opened=opened) from exc
                delay = self._delay(attempt)
            await asyncio.sleep(delay)
