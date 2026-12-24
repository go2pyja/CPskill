"""基于 LLM 网关的 LangChain 聊天模型适配器。

此网关不兼容 OpenAI 消息数组协议：它接收单个 ``userInput`` 字符串和可选的
``systemPrompt``，并用 ``code`` / ``message`` / ``data`` 包装上游响应。
实现 ``BaseChatModel`` 后，图层仍可使用标准 LangChain 接口
（``ainvoke``、``with_structured_output``、LangSmith 追踪等）。

传输层可显式使用 GatewayClient.stream()/astream()，但本适配器及其生产调用
保留非流式方式。这里的 BaseChatModel.stream() 仍只返回一次完整响应，
未启用逐 token 流式输出。

接口不支持以下能力，因此不做模拟：

* 工具调用 / function calling —— 明确报错
* ``stop`` 停止序列 —— 明确报错，不静默丢弃
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from operator import itemgetter
from typing import Any

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel, LangSmithParams
from langchain_core.messages import AIMessage, BaseMessage, SystemMessage, ToolMessage
from langchain_core.messages.ai import UsageMetadata
from langchain_core.output_parsers import JsonOutputParser, PydanticOutputParser
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable, RunnablePassthrough
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, SecretStr

from chain_parallelism.llm_gateway.client import (
    DEFAULT_BACKOFF_SECONDS,
    DEFAULT_CHAT_COMPLETIONS_PATH,
    DEFAULT_MAX_RETRIES,
    DEFAULT_TIMEOUT_SECONDS,
    GatewayClient,
)
from chain_parallelism.llm_gateway.errors import GatewayRefusalError, GatewayResponseError
from chain_parallelism.llm_gateway.schemas import (
    SUPPORTED_MODELS,
    GatewayChatRequest,
    GatewayChatResponse,
    JsonSchemaSpec,
    ReasoningConfig,
    ReasoningEffort,
    ResponseFormat,
)
from chain_parallelism.messages import message_text

logger = logging.getLogger("chain_parallelism.llm_gateway")

#: 网关文档建议为 Anthropic 模型显式设置输出上限。
DEFAULT_MAX_COMPLETION_TOKENS = 4096

_ROLE_LABELS = {"human": "Human", "ai": "Assistant"}
#: ``bind()`` / ``invoke(**kwargs)`` 允许按次覆盖的参数。
_CALL_OVERRIDES = frozenset(
    {"model", "temperature", "top_p", "max_completion_tokens", "response_format", "reasoning_effort"}
)


def render_messages(messages: Sequence[BaseMessage]) -> tuple[str | None, str]:
    """将消息列表合并为 ``(systemPrompt, userInput)``。

    系统消息合并到 ``systemPrompt``。其余消息若只有一条则原样发送；多轮历史
    按角色标签串成文本，这是单字符串接口保留历史内容的方式。
    """

    system_parts: list[str] = []
    turns: list[tuple[str, str]] = []

    for message in messages:
        text = message_text(message)
        if isinstance(message, SystemMessage):
            if text.strip():
                system_parts.append(text)
            continue
        if isinstance(message, ToolMessage) or getattr(message, "tool_calls", None):
            raise ValueError("the LLM gateway does not support tool calling")
        label = _ROLE_LABELS.get(message.type)
        if label is None:
            raise ValueError(f"unsupported message type for the LLM gateway: {message.type}")
        turns.append((label, text))

    if not turns:
        raise ValueError("at least one human or ai message is required")

    if len(turns) == 1:
        user_input = turns[0][1]
    else:
        user_input = "\n\n".join(f"{label}: {text}" for label, text in turns)

    system_prompt = "\n\n".join(system_parts) or None
    return system_prompt, user_input


def _schema_name(candidate: str) -> str:
    """将名称规范化为网关要求的 ``[A-Za-z0-9_-]{1,64}`` 格式。"""

    cleaned = re.sub(r"[^A-Za-z0-9_-]", "-", candidate).strip("-")
    return (cleaned or "response")[:64]


def _forbid_extra_properties(node: Any) -> None:
    """递归为对象 schema 添加 ``additionalProperties: false``。

    严格结构化输出要求对象禁止额外字段；Pydantic 生成的 schema 可能省略此标记，
    因此在发送前原地补充。
    """

    if isinstance(node, dict):
        if node.get("type") == "object" and "additionalProperties" not in node:
            node["additionalProperties"] = False
        for value in node.values():
            _forbid_extra_properties(value)
    elif isinstance(node, list):
        for item in node:
            _forbid_extra_properties(item)


def _reasoning_config(effort: object) -> ReasoningConfig | None:
    if not isinstance(effort, str):
        return None
    name = effort.strip()
    if name not in {"low", "medium", "high", "max"}:
        return None
    return ReasoningConfig(effort=name)


class ChatLLMGateway(BaseChatModel):
    """调用 ``POST {base_url}{path}`` 的聊天模型。

    示例::

        chat = ChatLLMGateway(
            model="anthropic-claude-4.6-sonnet",
            base_url="https://gateway.example.com",
            credential=SecretStr("<Base64 凭证>"),
        )
        await chat.ainvoke("写一个两幕短剧。")
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, populate_by_name=True)

    model: str
    base_url: str
    credential: SecretStr
    path: str = DEFAULT_CHAT_COMPLETIONS_PATH
    temperature: float | None = Field(default=None, ge=0.0, le=1.0)
    top_p: float | None = Field(default=None, ge=0.0, le=1.0)
    max_completion_tokens: int | None = DEFAULT_MAX_COMPLETION_TOKENS
    #: Anthropic 格式的推理强度；``none`` 或空值表示请求体不包含 ``reasoning``。
    reasoning_effort: ReasoningEffort | None = None
    timeout: float = DEFAULT_TIMEOUT_SECONDS
    max_retries: int = DEFAULT_MAX_RETRIES
    backoff_seconds: float = DEFAULT_BACKOFF_SECONDS
    #: 可选的外部 ``httpx`` 客户端，用于测试或自定义传输。
    http_client: Any = Field(default=None, exclude=True)
    async_http_client: Any = Field(default=None, exclude=True)

    _client: GatewayClient = PrivateAttr()

    def model_post_init(self, __context: Any) -> None:
        if self.model not in SUPPORTED_MODELS:
            logger.warning(
                "model %r is not in the documented gateway model list; sending it anyway",
                self.model,
            )
        self._client = GatewayClient(
            base_url=self.base_url,
            credential=self.credential.get_secret_value(),
            path=self.path,
            timeout=self.timeout,
            max_retries=self.max_retries,
            backoff_seconds=self.backoff_seconds,
            http_client=self.http_client,
            async_http_client=self.async_http_client,
        )

    # -- LangChain 元数据 ---------------------------------------------------

    @property
    def _llm_type(self) -> str:
        return "llm-gateway-chat"

    @property
    def _identifying_params(self) -> dict[str, Any]:
        # 绝不能暴露凭证：此字典会进入追踪记录和日志。
        return {
            "model": self.model,
            "endpoint": self._client.url,
            "temperature": self.temperature,
            "top_p": self.top_p,
            "max_completion_tokens": self.max_completion_tokens,
            "reasoning_effort": self.reasoning_effort,
        }

    def _get_ls_params(self, stop: list[str] | None = None, **kwargs: Any) -> LangSmithParams:
        return LangSmithParams(
            ls_provider="llm_gateway",
            ls_model_name=self.model,
            ls_model_type="chat",
            ls_temperature=self.temperature,
            ls_max_tokens=self.max_completion_tokens,
        )

    # -- 请求与响应映射 -----------------------------------------------------

    def _build_request(
        self,
        messages: Sequence[BaseMessage],
        stop: list[str] | None,
        **kwargs: Any,
    ) -> GatewayChatRequest:
        if stop:
            raise ValueError("the LLM gateway does not support stop sequences")
        unknown = set(kwargs) - _CALL_OVERRIDES
        if unknown:
            raise ValueError(f"unsupported call parameters for the LLM gateway: {sorted(unknown)}")

        system_prompt, user_input = render_messages(messages)
        response_format = kwargs.get("response_format", None)
        if isinstance(response_format, dict):
            response_format = ResponseFormat.model_validate(response_format)

        return GatewayChatRequest(
            model=kwargs.get("model") or self.model,
            user_input=user_input,
            system_prompt=system_prompt,
            temperature=kwargs.get("temperature", self.temperature),
            top_p=kwargs.get("top_p", self.top_p),
            max_completion_tokens=kwargs.get("max_completion_tokens", self.max_completion_tokens),
            response_format=response_format,
            reasoning=_reasoning_config(kwargs.get("reasoning_effort", self.reasoning_effort)),
        )

    @staticmethod
    def _to_chat_result(response: GatewayChatResponse) -> ChatResult:
        choice = response.first_choice()
        if choice is None:  # pragma: no cover - parse_response 已提前检查此情况
            raise GatewayResponseError("gateway returned no choices")

        content = choice.message.content or ""
        refusal = (choice.message.refusal or "").strip()
        # 只有拒绝信息、没有正文时直接失败；若同时有真实正文，
        # 则保留拒绝信息作为元数据，由调用方决定如何处理。
        if not content and refusal:
            raise GatewayRefusalError(refusal)

        data = response.data
        usage = data.usage if data else None
        usage_metadata = (
            UsageMetadata(
                input_tokens=usage.prompt_tokens,
                output_tokens=usage.completion_tokens,
                total_tokens=usage.total_tokens,
            )
            if usage
            else None
        )
        message = AIMessage(
            content=content,
            usage_metadata=usage_metadata,
            response_metadata={
                "model_name": (data.model if data else None) or "",
                "response_id": (data.id if data else None) or "",
                "created": data.created if data else None,
                "service_tier": (data.service_tier if data else None) or "",
                "finish_reason": choice.finish_reason,
                "refusal": refusal or None,
                # 旧 usage_metadata 保持兼容；计量入库保留未上报分项为未知。
                "reported_usage": {
                    target: getattr(usage, source) if source in usage.model_fields_set else None
                    for source, target in (
                        ("prompt_tokens", "input_tokens"),
                        ("completion_tokens", "output_tokens"),
                        ("total_tokens", "total_tokens"),
                    )
                } if usage is not None else None,
            },
        )
        generation = ChatGeneration(
            message=message,
            generation_info={"finish_reason": choice.finish_reason},
        )
        return ChatResult(
            generations=[generation],
            llm_output={
                "model_name": (data.model if data else None) or "",
                "token_usage": usage.model_dump() if usage else {},
            },
        )

    # -- BaseChatModel 调用钩子 ----------------------------------------------

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        request = self._build_request(messages, stop, **kwargs)
        return self._to_chat_result(self._client.complete(request))

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        request = self._build_request(messages, stop, **kwargs)
        return self._to_chat_result(await self._client.acomplete(request))

    # -- 结构化输出 ---------------------------------------------------------

    def with_structured_output(
        self,
        schema: dict[str, Any] | type,
        *,
        include_raw: bool = False,
        strict: bool = True,
        name: str | None = None,
        description: str | None = None,
        **kwargs: Any,
    ) -> Runnable[Any, dict[str, Any] | BaseModel]:
        """绑定 ``responseFormat.json_schema`` 并解析 JSON 回答。

        ``schema`` 可以是 Pydantic 模型（解析后返回该模型实例），也可以是原始
        JSON Schema 字典（解析后返回字典）。此接口不支持基于工具调用的结构化输出，
        因此这里只提供 JSON Schema 方式。
        """

        if kwargs:
            raise ValueError(f"unsupported structured-output options: {sorted(kwargs)}")

        parser: Runnable[Any, Any]
        if isinstance(schema, type) and issubclass(schema, BaseModel):
            json_schema_body = schema.model_json_schema()
            schema_name = name or schema.__name__
            parser = PydanticOutputParser(pydantic_object=schema)
        elif isinstance(schema, dict):
            json_schema_body = dict(schema)
            schema_name = name or str(json_schema_body.get("title") or "response")
            parser = JsonOutputParser()
        else:
            raise TypeError("schema must be a pydantic model class or a JSON Schema dict")

        if strict:
            _forbid_extra_properties(json_schema_body)

        response_format = ResponseFormat(
            json_schema=JsonSchemaSpec(
                name=_schema_name(schema_name),
                description=description,
                json_schema_body=json_schema_body,
                strict=strict,
            )
        )
        llm = self.bind(response_format=response_format)

        if not include_raw:
            return llm | parser

        # 同时保留原始 AIMessage 与解析结果，并将解析失败作为结果返回，
        # 而不是直接抛出，以符合 LangChain 的约定。
        parsed = RunnablePassthrough.assign(
            parsed=itemgetter("raw") | parser,
            parsing_error=lambda _: None,
        )
        unparsed = RunnablePassthrough.assign(parsed=lambda _: None)
        return {"raw": llm} | parsed.with_fallbacks([unparsed], exception_key="parsing_error")

    # -- 生命周期 -----------------------------------------------------------

    def close(self) -> None:
        """释放内部创建的同步连接池；不关闭外部注入的客户端。"""

        self._client.close()

    async def aclose(self) -> None:
        """释放内部创建的异步连接池；不关闭外部注入的客户端。"""

        await self._client.aclose()


__all__ = ["DEFAULT_MAX_COMPLETION_TOKENS", "ChatLLMGateway", "render_messages"]
