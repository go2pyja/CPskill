"""Responses SSE 生命周期解析；与 Chat 的 choices/[DONE] 解码器保持独立。"""

from __future__ import annotations

import json
from typing import Any

from pydantic import ValidationError

from chain_parallelism.llm_gateway.errors import ResponsesProtocolError
from chain_parallelism.llm_gateway.responses.schemas import ResponsesResult


class ResponsesStatusError(ResponsesProtocolError):
    def __init__(self, response: ResponsesResult):
        self.response_id = response.id
        self.status = response.status
        self.detail = response.error or response.incomplete_details
        super().__init__(
            f"Responses status={self.status}, id={self.response_id}: {str(self.detail)[:500]}"
        )


def completed_result(payload: Any) -> ResponsesResult:
    try:
        result = ResponsesResult.model_validate(payload)
    except ValidationError as exc:
        # 不把完整原生输出或加密历史写入异常消息。
        raise ResponsesProtocolError("invalid native Responses result") from exc
    if result.status != "completed":
        raise ResponsesStatusError(result)
    return result


class ResponsesSSEDecoder:
    def __init__(self):
        self.done = False
        self._first = True
        self._data: list[str] = []
        self._event = "message"
        self._size = 0

    def feed(self, line: str) -> dict[str, Any] | None:
        if self._first:
            line = line.removeprefix("\ufeff")
            self._first = False
        if self.done:
            raise ResponsesProtocolError("Responses data after completed event")
        if line.startswith(":"):
            return None
        if line:
            field, _, value = line.partition(":")
            value = value.removeprefix(" ")
            if field == "data":
                self._size += len(value) + 1
                if self._size > 4_194_304:
                    raise ResponsesProtocolError(
                        "Responses SSE event exceeds 4 MiB character limit"
                    )
                self._data.append(value)
            elif field == "event":
                self._event = value
            return None
        raw, name = "\n".join(self._data), self._event
        self._data, self._event, self._size = [], "message", 0
        if not raw:
            return None
        try:
            event = json.loads(raw)
        except ValueError as exc:
            raise ResponsesProtocolError("invalid Responses SSE JSON; not replayed") from exc
        if not isinstance(event, dict):
            raise ResponsesProtocolError("Responses SSE data must be an object")
        kind = event.get("type", name)
        if not isinstance(kind, str) or kind == "message":
            raise ResponsesProtocolError("Responses SSE event has no type")
        if name not in ("message", kind):
            raise ResponsesProtocolError("Responses SSE event name/type mismatch")
        event["type"] = kind
        if kind == "error":
            detail = event.get("error", event.get("message", "upstream stream failure"))
            raise ResponsesProtocolError(f"Responses SSE error: {str(detail)[:500]}")
        if kind in {"response.completed", "response.failed", "response.incomplete"}:
            result = completed_result(event.get("response"))
            if kind != "response.completed":
                raise ResponsesProtocolError(f"Responses terminal event/status mismatch: {kind}")
            self.done = result.status == "completed"
        if kind == "response.output_text.delta" and not isinstance(event.get("delta"), str):
            raise ResponsesProtocolError("Responses text delta must be a string")
        return event

    def finish(self):
        if not self.done:
            raise ResponsesProtocolError(
                "Responses SSE ended before response.completed; not replayed"
            )
