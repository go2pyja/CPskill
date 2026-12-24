"""LLM 网关的 HTTP 传输层。

不依赖 LangChain 类型，可通过 ``httpx.MockTransport`` 单测，
也可在图之外的脚本、健康检查中复用。

设计说明：

* 每个实例复用一个长连接 ``httpx`` 客户端；AgentCore Runtime 进程常驻，
  因此连接池和 TLS 连接复用很重要。
* 重试仅针对传输错误和临时 HTTP 状态码。400/401 等错误通常来自请求问题
  或无效凭证，应立即失败。
* 写入异常消息前截断错误响应体，避免上游大型 HTML 错误页淹没 CloudWatch 日志。
"""

from __future__ import annotations

import asyncio
import base64
import logging
import random
import threading
import time
from collections.abc import AsyncIterator, Iterator
from typing import Any, Final

import httpx
from pydantic import ValidationError

from chain_parallelism.llm_gateway.errors import (
    GatewayAuthError,
    GatewayBusinessError,
    GatewayConnectionError,
    GatewayHTTPError,
    GatewayRateLimitError,
    GatewayResponseError,
)
from chain_parallelism.llm_gateway.schemas import (
    GatewayChatRequest,
    GatewayChatResponse,
    GatewayStreamChunk,
)
from chain_parallelism.llm_gateway.sse import SSEDecoder

logger = logging.getLogger("chain_parallelism.llm_gateway")

DEFAULT_CHAT_COMPLETIONS_PATH: Final = "/ai/llm/digitalocean/chat/completions"
DEFAULT_TIMEOUT_SECONDS: Final = 120.0
DEFAULT_MAX_RETRIES: Final = 2
DEFAULT_BACKOFF_SECONDS: Final = 0.5

#: 可重试状态码：请求超时、请求过早、限流以及网关／负载均衡器临时故障。
RETRYABLE_STATUS: Final = frozenset({408, 425, 429, 500, 502, 503, 504})
_MAX_ERROR_BODY_CHARS: Final = 500
_MAX_BACKOFF_SECONDS: Final = 8.0


def build_authorization(credential: str) -> str:
    """构造 ``Authorization: Basic ...`` 请求头。

    ``LLM_GATEWAY_CREDENTIAL`` 通常保存平台提供的 Base64 字符串；也支持原始
    ``user:password``，在此进行编码（Base64 本身不含 ``:``），两种形式均可填写到 ``.env``。
    """

    token = credential.strip()
    if not token:
        raise ValueError("gateway credential must not be empty")
    if ":" in token:
        token = base64.b64encode(token.encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def _truncate(body: str) -> str:
    if len(body) <= _MAX_ERROR_BODY_CHARS:
        return body
    return f"{body[:_MAX_ERROR_BODY_CHARS]}...[truncated]"


def parse_response(response: httpx.Response) -> GatewayChatResponse:
    """将 HTTP 响应转换为 ``GatewayChatResponse``，失败时抛出 ``GatewayError``。"""

    status = response.status_code
    if status in (401, 403):
        raise GatewayAuthError(status, _truncate(response.text))
    if status == 429:
        raise GatewayRateLimitError(status, _truncate(response.text))
    if status >= 400:
        raise GatewayHTTPError(status, _truncate(response.text))

    try:
        payload: Any = response.json()
    except ValueError as exc:
        raise GatewayResponseError(
            f"gateway returned a non-JSON body: {_truncate(response.text)}"
        ) from exc

    try:
        parsed = GatewayChatResponse.model_validate(payload)
    except ValidationError as exc:
        raise GatewayResponseError(f"unexpected gateway payload: {exc}") from exc

    # HTTP 200 搭配业务错误码是网关常见的失败返回形式。
    if not parsed.is_success:
        raise GatewayBusinessError(parsed.code, parsed.message or "")
    if parsed.first_choice() is None:
        raise GatewayResponseError("gateway returned no choices")
    return parsed


class GatewayClient:
    """用于网关 Chat Completions 接口的轻量 HTTP 客户端，内置有限重试。"""

    def __init__(
        self,
        *,
        base_url: str,
        credential: str,
        path: str = DEFAULT_CHAT_COMPLETIONS_PATH,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff_seconds: float = DEFAULT_BACKOFF_SECONDS,
        http_client: httpx.Client | None = None,
        async_http_client: httpx.AsyncClient | None = None,
    ) -> None:
        if not base_url.strip():
            raise ValueError("gateway base_url must not be empty")
        self.url = f"{base_url.rstrip('/')}/{path.lstrip('/')}"
        self._headers = {
            "Authorization": build_authorization(credential),
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        self._timeout = timeout
        self._max_retries = max(0, max_retries)
        self._backoff_seconds = backoff_seconds
        # 外部注入的客户端由调用方管理，这里不负责关闭。
        self._sync = http_client
        self._async = async_http_client
        self._owns_sync = http_client is None
        self._owns_async = async_http_client is None
        self._lock = threading.Lock()

    # -- 客户端生命周期 -----------------------------------------------------

    def _sync_client(self) -> httpx.Client:
        if self._sync is None:
            with self._lock:
                if self._sync is None:
                    self._sync = httpx.Client(timeout=self._timeout)
        return self._sync

    def _async_client(self) -> httpx.AsyncClient:
        # 在运行中的事件循环内延迟创建，允许进程在没有事件循环时启动。
        if self._async is None:
            self._async = httpx.AsyncClient(timeout=self._timeout)
        return self._async

    def close(self) -> None:
        if self._sync is not None and self._owns_sync:
            self._sync.close()
            self._sync = None

    async def aclose(self) -> None:
        if self._async is not None and self._owns_async:
            await self._async.aclose()
            self._async = None

    # -- 重试辅助方法 -------------------------------------------------------

    def _should_retry(self, status_code: int, attempt: int) -> bool:
        return attempt < self._max_retries and status_code in RETRYABLE_STATUS

    def _delay(self, attempt: int, retry_after: str | None) -> float:
        """采用带随机抖动的指数退避；响应提供 ``Retry-After`` 时优先遵循。"""

        if retry_after:
            try:
                return min(float(retry_after), _MAX_BACKOFF_SECONDS)
            except ValueError:
                pass  # Retry-After 使用日期格式时，回退到退避等待。
        base = min(self._backoff_seconds * (2**attempt), _MAX_BACKOFF_SECONDS)
        return base * (0.5 + random.random() / 2)

    def _connection_error(self, attempts: int, error: Exception | None) -> GatewayConnectionError:
        return GatewayConnectionError(f"gateway unreachable after {attempts} attempt(s): {error}")

    # -- 请求调用 -----------------------------------------------------------

    def complete(self, request: GatewayChatRequest) -> GatewayChatResponse:
        """同步阻塞式聊天调用。"""

        if request.stream:
            raise ValueError("use GatewayClient.stream() for stream=True")
        payload = request.to_payload()
        client = self._sync_client()
        last_error: Exception | None = None

        for attempt in range(self._max_retries + 1):
            try:
                response = client.post(self.url, json=payload, headers=self._headers)
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt >= self._max_retries:
                    break
                time.sleep(self._delay(attempt, None))
                continue

            if self._should_retry(response.status_code, attempt):
                logger.warning(
                    "gateway returned %s, retrying (attempt %s/%s)",
                    response.status_code,
                    attempt + 1,
                    self._max_retries,
                )
                time.sleep(self._delay(attempt, response.headers.get("Retry-After")))
                continue
            return parse_response(response)

        raise self._connection_error(self._max_retries + 1, last_error) from last_error

    async def acomplete(self, request: GatewayChatRequest) -> GatewayChatResponse:
        """异步聊天调用，也是 LangGraph 节点使用的调用路径。"""

        if request.stream:
            raise ValueError("use GatewayClient.astream() for stream=True")
        payload = request.to_payload()
        client = self._async_client()
        last_error: Exception | None = None

        for attempt in range(self._max_retries + 1):
            try:
                response = await client.post(self.url, json=payload, headers=self._headers)
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt >= self._max_retries:
                    break
                await asyncio.sleep(self._delay(attempt, None))
                continue

            if self._should_retry(response.status_code, attempt):
                logger.warning(
                    "gateway returned %s, retrying (attempt %s/%s)",
                    response.status_code,
                    attempt + 1,
                    self._max_retries,
                )
                await asyncio.sleep(self._delay(attempt, response.headers.get("Retry-After")))
                continue
            return parse_response(response)

        raise self._connection_error(self._max_retries + 1, last_error) from last_error

    @staticmethod
    def _is_sse(response: httpx.Response) -> bool:
        return response.status_code < 400 and (
            response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            == "text/event-stream"
        )

    def stream(self, request: GatewayChatRequest) -> Iterator[GatewayStreamChunk]:
        """显式启用 SSE 的 POST 调用；提前结束消费时必须关闭迭代器。

        仅重试连接建立失败或临时 HTTP 状态码，不重放已经打开的 SSE 响应。
        重放部分完成的生成可能造成重复输出与重复计费。
        """
        payload = request.model_copy(update={"stream": True}).to_payload()
        headers = {**self._headers, "Accept": "text/event-stream"}
        for attempt in range(self._max_retries + 1):
            opened = False
            try:
                with self._sync_client().stream(
                    "POST", self.url, json=payload, headers=headers
                ) as response:
                    if self._should_retry(response.status_code, attempt):
                        delay = self._delay(attempt, response.headers.get("Retry-After"))
                    else:
                        if not self._is_sse(response):
                            response.read()
                            parse_response(response)  # 保留原有 HTTP 错误与业务错误映射。
                            raise GatewayResponseError("stream=True returned JSON instead of SSE")
                        opened = True
                        response.encoding = "utf-8"
                        decoder = SSEDecoder()
                        for line in response.iter_lines():
                            chunk = decoder.feed(line)
                            if chunk is not None:
                                yield chunk
                            if decoder.done:
                                break
                        decoder.finish()
                        return
            except httpx.HTTPError as exc:
                if opened:
                    raise GatewayConnectionError(
                        f"gateway SSE interrupted ({type(exc).__name__}); partial output not replayed"
                    ) from exc
                if attempt >= self._max_retries:
                    raise self._connection_error(attempt + 1, exc) from exc
                delay = self._delay(attempt, None)
            time.sleep(delay)

    async def astream(self, request: GatewayChatRequest) -> AsyncIterator[GatewayStreamChunk]:
        """显式启用 SSE 的异步调用；提前结束时使用 aclose()/contextlib.aclosing 关闭。"""
        payload = request.model_copy(update={"stream": True}).to_payload()
        headers = {**self._headers, "Accept": "text/event-stream"}
        for attempt in range(self._max_retries + 1):
            opened = False
            try:
                async with self._async_client().stream(
                    "POST", self.url, json=payload, headers=headers
                ) as response:
                    if self._should_retry(response.status_code, attempt):
                        delay = self._delay(attempt, response.headers.get("Retry-After"))
                    else:
                        if not self._is_sse(response):
                            await response.aread()
                            parse_response(response)
                            raise GatewayResponseError("stream=True returned JSON instead of SSE")
                        opened = True
                        response.encoding = "utf-8"
                        decoder = SSEDecoder()
                        async for line in response.aiter_lines():
                            chunk = decoder.feed(line)
                            if chunk is not None:
                                yield chunk
                            if decoder.done:
                                break
                        decoder.finish()
                        return
            except httpx.HTTPError as exc:
                if opened:
                    raise GatewayConnectionError(
                        f"gateway SSE interrupted ({type(exc).__name__}); partial output not replayed"
                    ) from exc
                if attempt >= self._max_retries:
                    raise self._connection_error(attempt + 1, exc) from exc
                delay = self._delay(attempt, None)
            await asyncio.sleep(delay)


__all__ = [
    "DEFAULT_BACKOFF_SECONDS",
    "DEFAULT_CHAT_COMPLETIONS_PATH",
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_TIMEOUT_SECONDS",
    "GatewayClient",
    "RETRYABLE_STATUS",
    "build_authorization",
    "parse_response",
]
