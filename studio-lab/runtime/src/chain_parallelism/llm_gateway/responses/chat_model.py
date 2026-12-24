"""Responses 的 LangChain 适配器，保留原生历史和工具调用 ID。"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import aclosing, closing
from operator import itemgetter
from typing import Any, ClassVar, Literal

from langchain_core.language_models.chat_models import BaseChatModel, LangSmithParams
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.output_parsers import JsonOutputParser, PydanticOutputParser
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.runnables import RunnablePassthrough
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, SecretStr

from chain_parallelism.llm_gateway.client import (
    DEFAULT_BACKOFF_SECONDS,
    DEFAULT_MAX_RETRIES,
    DEFAULT_TIMEOUT_SECONDS,
)
from chain_parallelism.llm_gateway.errors import GatewayRefusalError, ResponsesProtocolError
from chain_parallelism.llm_gateway.responses.client import ResponsesClient
from chain_parallelism.llm_gateway.responses.events import completed_result
from chain_parallelism.llm_gateway.responses.schemas import (
    DEFAULT_RESPONSES_PATH,
    ResponsesFormat,
    ResponsesModel,
    ResponsesProvider,
    ResponsesRequest,
    ResponsesResult,
    responses_provider,
    validate_model,
)
from chain_parallelism.llm_gateway.schemas import JsonSchemaSpec, ResponseFormat
from chain_parallelism.messages import message_text

NATIVE_OUTPUT_KEY = "responses_output"
PREVIEW_TEXT_KEY = "responses_text_delta"
_OVERRIDES = {
    "model",
    "temperature",
    "top_p",
    "max_completion_tokens",
    "reasoning_effort",
    "response_format",
    "tools",
    "tool_choice",
    "previous_response_id",
    "stream",
}


def _human_content(content):
    if isinstance(content, str):
        return content
    blocks = []
    for block in content:
        if isinstance(block, str):
            blocks.append({"type": "input_text", "text": block})
        elif block.get("type") == "text":
            blocks.append({"type": "input_text", "text": block["text"]})
        elif block.get("type") == "image_url":
            image = block["image_url"]
            blocks.append(
                {
                    "type": "input_image",
                    "image_url": image["url"] if isinstance(image, dict) else image,
                }
            )
        elif block.get("type") in {"input_text", "input_image"}:
            blocks.append(copy.deepcopy(block))
        else:
            raise ValueError(f"unsupported Responses human content block: {block.get('type')}")
    return blocks


def render_messages(messages: Sequence[BaseMessage]) -> tuple[str | None, list[dict[str, Any]]]:
    system, items = [], []
    for message in messages:
        if isinstance(message, SystemMessage):
            if not isinstance(message.content, str):
                raise ValueError("Responses system messages must be text")
            system.append(message.content)
        elif isinstance(message, HumanMessage):
            items.append({"role": "user", "content": _human_content(message.content)})
        elif isinstance(message, ToolMessage):
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": message.tool_call_id,
                    "output": message_text(message),
                }
            )
        elif isinstance(message, AIMessage):
            native = message.additional_kwargs.get(NATIVE_OUTPUT_KEY)
            if native is not None:
                if not isinstance(native, list) or any(
                    not isinstance(item, dict) for item in native
                ):
                    raise ValueError("responses_output must contain native objects")
                items.extend(copy.deepcopy(native))
            else:
                if message.content:
                    items.append({"role": "assistant", "content": message_text(message)})
                for call in message.tool_calls:
                    if not call.get("id"):
                        raise ValueError("Responses tool calls require a call ID")
                    items.append(
                        {
                            "type": "function_call",
                            "call_id": call["id"],
                            "name": call["name"],
                            "arguments": json.dumps(call["args"], ensure_ascii=False),
                        }
                    )
        else:
            raise ValueError(f"unsupported Responses message type: {message.type}")
    if not items:
        raise ValueError("Responses requires at least one non-system message")
    return "\n\n".join(system) or None, items


def to_message(response: ResponsesResult) -> AIMessage:
    calls = []
    for call in response.function_calls:
        try:
            args = json.loads(call["arguments"])
            if not isinstance(args, dict) or not call.get("call_id") or not call.get("name"):
                raise ValueError("invalid function call fields")
        except (KeyError, ValueError, TypeError) as exc:
            raise ResponsesProtocolError(
                "Responses returned invalid function-call arguments or ID"
            ) from exc
        calls.append(
            {"name": call["name"], "args": args, "id": call["call_id"], "type": "tool_call"}
        )
    refusals = [
        block.get("refusal", "refused")
        for item in response.output
        if item.get("type") == "message"
        for block in item.get("content", [])
        if block.get("type") == "refusal"
    ]
    if not response.text and not calls:
        if refusals:
            raise GatewayRefusalError("; ".join(refusals))
        raise ResponsesProtocolError("Responses completed without text or function calls")
    usage = response.usage
    metadata = None
    if usage is not None:
        try:
            metadata = {
                key: usage[key] for key in ("input_tokens", "output_tokens", "total_tokens")
            }
            if any(type(value) is not int or value < 0 for value in metadata.values()):
                raise ValueError("invalid token counts")
            cached = (usage.get("input_tokens_details") or {}).get("cached_tokens")
            reasoning = (usage.get("output_tokens_details") or {}).get("reasoning_tokens")
            if cached is not None:
                metadata["input_token_details"] = {"cache_read": cached}
            if reasoning is not None:
                metadata["output_token_details"] = {"reasoning": reasoning}
        except (KeyError, ValueError, TypeError) as exc:
            raise ResponsesProtocolError("Responses returned invalid usage") from exc
    return AIMessage(
        content=response.text,
        tool_calls=calls,
        usage_metadata=metadata,
        additional_kwargs={NATIVE_OUTPUT_KEY: copy.deepcopy(response.output)},
        response_metadata={
            "model_name": response.model or "",
            "response_id": response.id,
            "status": response.status,
            "finish_reason": "tool_calls" if calls else "stop",
            "native_usage": usage,
            "refusal": refusals or None,
        },
    )


def _event_chunk(event: dict[str, Any]) -> ChatGenerationChunk | None:
    """Emit transient previews and one authoritative message from the completed response."""
    kind = event["type"]
    if kind == "response.output_text.delta":
        # LangChain adds chunk contents together. A per-chunk extra field lets
        # consumers display previews without appending them to the saved reply.
        return ChatGenerationChunk(
            message=AIMessageChunk(content="", **{PREVIEW_TEXT_KEY: event["delta"]})
        )
    if kind == "response.reasoning_summary_text.delta":
        return ChatGenerationChunk(
            message=AIMessageChunk(
                content="", additional_kwargs={"reasoning_summary": event.get("delta", "")}
            )
        )
    if kind == "response.completed":
        message = to_message(completed_result(event["response"]))
        return ChatGenerationChunk(
            message=AIMessageChunk(
                content=message.content,
                additional_kwargs=message.additional_kwargs,
                response_metadata=message.response_metadata,
                usage_metadata=message.usage_metadata,
                tool_call_chunks=[
                    {
                        "index": i,
                        "id": call["id"],
                        "name": call["name"],
                        "args": json.dumps(call["args"], ensure_ascii=False),
                    }
                    for i, call in enumerate(message.tool_calls)
                ],
                chunk_position="last",
            )
        )
    return None


class ChatGatewayResponses(BaseChatModel):
    model_config = ConfigDict(arbitrary_types_allowed=True, populate_by_name=True)

    # 发给模型的 schema 提示允许保留嵌套联合类型；本地完整校验不变。
    schema_dialect: ClassVar[str] = "permissive"
    model: ResponsesModel = "grok-4.6"
    base_url: str
    credential: SecretStr
    path: str = DEFAULT_RESPONSES_PATH
    provider: ResponsesProvider | None = None
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, ge=0, le=1)
    max_completion_tokens: int | None = Field(default=4096, ge=1, le=100_000)
    reasoning_effort: Literal["low", "medium", "high"] | None = "low"
    streaming: bool = False
    timeout: float = DEFAULT_TIMEOUT_SECONDS
    max_retries: int = DEFAULT_MAX_RETRIES
    backoff_seconds: float = DEFAULT_BACKOFF_SECONDS
    http_client: Any = Field(default=None, exclude=True)
    async_http_client: Any = Field(default=None, exclude=True)
    _client: ResponsesClient = PrivateAttr()

    def model_post_init(self, __context):
        validate_model(self.provider or responses_provider(self.path), self.model)
        self._client = ResponsesClient(
            base_url=self.base_url,
            credential=self.credential.get_secret_value(),
            path=self.path,
            provider=self.provider,
            timeout=self.timeout,
            max_retries=self.max_retries,
            backoff_seconds=self.backoff_seconds,
            http_client=self.http_client,
            async_http_client=self.async_http_client,
        )

    @property
    def _llm_type(self):
        return "llm-gateway-responses"

    @property
    def _identifying_params(self):
        return {
            "model": self.model,
            "endpoint": self._client.url,
            "temperature": self.temperature,
            "max_completion_tokens": self.max_completion_tokens,
            "reasoning_effort": self.reasoning_effort,
        }

    def _get_ls_params(self, stop=None, **kwargs):
        return LangSmithParams(
            ls_provider="llm_gateway_responses",
            ls_model_name=kwargs.get("model", self.model),
            ls_model_type="chat",
            ls_temperature=kwargs.get("temperature", self.temperature),
            ls_max_tokens=kwargs.get("max_completion_tokens", self.max_completion_tokens),
        )

    def _build_request(self, messages, stop=None, **kwargs):
        if stop:
            raise ValueError("Responses gateway does not support stop sequences")
        if unknown := set(kwargs) - _OVERRIDES:
            raise ValueError(f"unsupported Responses call parameters: {sorted(unknown)}")
        system, items = render_messages(messages)
        values = {
            key: kwargs.get(key, getattr(self, key))
            for key in (
                "model",
                "temperature",
                "top_p",
                "max_completion_tokens",
                "reasoning_effort",
            )
        }
        fmt = kwargs.get("response_format")
        if isinstance(fmt, ResponseFormat):
            fmt = fmt.model_dump(by_alias=True, exclude_none=True)
        values.update(
            provider=self._client.provider,
            response_format=fmt, tools=kwargs.get("tools"), tool_choice=kwargs.get("tool_choice")
        )
        previous = kwargs.get("previous_response_id")
        if previous is not None:
            if (
                len(messages) != 1
                or not isinstance(messages[0], HumanMessage)
                or not isinstance(messages[0].content, str)
            ):
                raise ValueError(
                    "previous_response_id accepts only one new text HumanMessage, without system/history"
                )
            return ResponsesRequest(
                **values, previous_response_id=previous, user_input=messages[0].content
            )
        return ResponsesRequest(**values, system_prompt=system, input=items)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        result = self._client.complete(self._build_request(messages, stop, **kwargs))
        return ChatResult(generations=[ChatGeneration(message=to_message(result))])

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        result = await self._client.acomplete(self._build_request(messages, stop, **kwargs))
        return ChatResult(generations=[ChatGeneration(message=to_message(result))])

    def _stream(
        self, messages, stop=None, run_manager=None, **kwargs
    ) -> Iterator[ChatGenerationChunk]:
        with closing(self._client.stream(self._build_request(messages, stop, **kwargs))) as events:
            for event in events:
                chunk = _event_chunk(event)
                if chunk is not None:
                    if run_manager:
                        run_manager.on_llm_new_token(chunk.text, chunk=chunk)
                    yield chunk

    async def _astream(
        self, messages, stop=None, run_manager=None, **kwargs
    ) -> AsyncIterator[ChatGenerationChunk]:
        async with aclosing(
            self._client.astream(self._build_request(messages, stop, **kwargs))
        ) as events:
            async for event in events:
                chunk = _event_chunk(event)
                if chunk is not None:
                    if run_manager:
                        await run_manager.on_llm_new_token(chunk.text, chunk=chunk)
                    yield chunk

    def bind_tools(self, tools, *, tool_choice=None, **kwargs):
        native = []
        for tool in tools:
            if isinstance(tool, dict) and tool.get("type") and "function" not in tool:
                native.append(copy.deepcopy(tool))
            else:
                converted = convert_to_openai_tool(tool)
                native.append({"type": "function", **converted["function"]})
        return self.bind(tools=native, tool_choice=tool_choice, **kwargs)

    def with_structured_output(
        self, schema, *, include_raw=False, strict=True, name=None, description=None, **kwargs
    ):
        if kwargs:
            raise ValueError(f"unsupported structured-output options: {sorted(kwargs)}")
        if isinstance(schema, type) and issubclass(schema, BaseModel):
            body, title = schema.model_json_schema(), schema.__name__
            parser = PydanticOutputParser(pydantic_object=schema)
        elif isinstance(schema, dict):
            body, title = copy.deepcopy(schema), schema.get("title", "response")
            parser = JsonOutputParser()
        else:
            raise TypeError("schema must be a Pydantic model or JSON Schema dict")
        fmt = ResponsesFormat(
            type="json_schema",
            json_schema=JsonSchemaSpec(
                name=(re.sub(r"[^A-Za-z0-9_-]", "-", name or title) or "response")[:64],
                description=description,
                json_schema_body=body,
                strict=strict,
            ),
        )
        llm = self.bind(response_format=fmt)
        if not include_raw:
            return llm | parser
        parsed = RunnablePassthrough.assign(
            parsed=itemgetter("raw") | parser, parsing_error=lambda _: None
        )
        unparsed = RunnablePassthrough.assign(parsed=lambda _: None)
        return {"raw": llm} | parsed.with_fallbacks([unparsed], exception_key="parsing_error")

    def close(self):
        self._client.close()

    async def aclose(self):
        await self._client.aclose()
