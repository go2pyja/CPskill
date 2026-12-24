"""同步和异步传输共用的增量 SSE 帧解析。"""

from __future__ import annotations

import json

from pydantic import ValidationError

from chain_parallelism.llm_gateway.errors import GatewayBusinessError, GatewayResponseError
from chain_parallelism.llm_gateway.schemas import BUSINESS_SUCCESS_CODE, GatewayStreamChunk

_MAX_EVENT_CHARS = 1_048_576


class SSEDecoder:
    """消费已解码的文本行；分段 UTF-8 和网络分帧由 httpx 处理。"""

    def __init__(self) -> None:
        self.done = False
        self._first_line = True
        self._data: list[str] = []
        self._size = 0
        self._event = "message"
        self._saw_choice = False

    def feed(self, line: str) -> GatewayStreamChunk | None:
        if self._first_line:
            line = line.removeprefix("\ufeff")
            self._first_line = False
        if self.done:
            raise GatewayResponseError("gateway sent data after SSE [DONE]")
        if not line:
            return self._dispatch()
        if line.startswith(":"):
            return None  # SSE 心跳或注释，不是模型输出。
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "data":
            self._size += len(value) + 1
            if self._size > _MAX_EVENT_CHARS:
                raise GatewayResponseError("gateway SSE event exceeds 1 MiB character limit")
            self._data.append(value)
        elif field == "event":
            self._event = value
        # id/retry/未知字段不意味着可以重连并重放付费 POST 请求。
        return None

    def _dispatch(self) -> GatewayStreamChunk | None:
        data, event = "\n".join(self._data), self._event
        self._data, self._size, self._event = [], 0, "message"
        if not data:
            return None
        if data.strip() == "[DONE]" and event != "error":
            if not self._saw_choice:
                raise GatewayResponseError("gateway SSE completed without choices")
            self.done = True
            return None
        try:
            payload = json.loads(data)
        except ValueError as exc:
            raise GatewayResponseError(
                "gateway returned invalid JSON in an SSE data event"
            ) from exc
        if isinstance(payload, dict):
            if "code" in payload and payload["code"] != BUSINESS_SUCCESS_CODE:
                code = payload["code"]
                if isinstance(code, int) and not isinstance(code, bool):
                    raise GatewayBusinessError(code, str(payload.get("message", ""))[:500])
            if event == "error" or "error" in payload or "code" in payload:
                raise GatewayResponseError(
                    f"gateway SSE error or unexpected envelope: {data[:500]}"
                )
        if event == "error":
            raise GatewayResponseError(f"gateway SSE error: {data[:500]}")
        try:
            chunk = GatewayStreamChunk.model_validate(payload)
        except ValidationError as exc:
            raise GatewayResponseError(f"unexpected gateway SSE chunk: {str(exc)[:500]}") from exc
        self._saw_choice = self._saw_choice or bool(chunk.choices)
        return chunk

    def finish(self) -> None:
        if not self.done:
            raise GatewayResponseError(
                "gateway SSE ended before [DONE]; output may be incomplete; not replayed"
            )
