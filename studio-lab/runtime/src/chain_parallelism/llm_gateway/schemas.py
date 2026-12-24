"""``POST /ai/llm/digitalocean/chat/completions`` 的请求与响应 schema。

网关字段使用 camelCase，Python 属性使用 snake_case，通过 Pydantic 别名映射。
请求设置 ``extra="forbid"``，字段拼写错误在本地报错，避免服务端静默丢弃；
响应设置 ``extra="ignore"``，兼容上游新增字段，不影响正在运行的 Runtime。

提示词长度、temperature/topP 范围和 token 上限与网关契约一致，
在发送请求前拦截不合法参数。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

#: 网关文档列出的模型 ID。上游名单会扩充，因此不强制限制，
#: 仅用于提前提示模型名中明显的拼写错误。
SUPPORTED_MODELS = frozenset(
    {
        "anthropic-claude-4.5-sonnet",
        "anthropic-claude-4.6-sonnet",
        "anthropic-claude-5-sonnet",
        "anthropic-claude-fable-5",
        "anthropic-claude-haiku-4.5",
        "anthropic-claude-opus-4.5",
        "anthropic-claude-opus-4.6",
        "anthropic-claude-opus-4.7",
        "anthropic-claude-opus-4.8",
        "anthropic-claude-opus-5",
    }
)

MAX_PROMPT_CHARS = 200_000
MAX_COMPLETION_TOKENS = 200_000
BUSINESS_SUCCESS_CODE = 200
ReasoningEffort = Literal["none", "low", "medium", "high", "max"]


class JsonSchemaSpec(BaseModel):
    """``responseFormat.jsonSchema``：结构化输出定义。"""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    name: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    description: str | None = Field(default=None, max_length=1024)
    # ``schema`` 会遮蔽 BaseModel 的成员，因此 Python 字段改名，
    # 仅在请求序列化时使用该别名。
    json_schema_body: dict[str, Any] = Field(
        validation_alias="schema",
        serialization_alias="schema",
        min_length=1,
    )
    strict: bool | None = None


class ReasoningConfig(BaseModel):
    """``reasoning``：DigitalOcean Chat Completions 的 Anthropic 格式推理强度配置。"""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    effort: ReasoningEffort
    max_tokens: int | None = Field(
        default=None,
        validation_alias="maxTokens",
        serialization_alias="maxTokens",
        ge=1,
        le=MAX_COMPLETION_TOKENS,
    )


class ResponseFormat(BaseModel):
    """``responseFormat``：此网关当前仅接受 ``json_schema``。"""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    type: Literal["json_schema"] = "json_schema"
    json_schema: JsonSchemaSpec = Field(
        validation_alias="jsonSchema",
        serialization_alias="jsonSchema",
    )


class GatewayChatRequest(BaseModel):
    """网关 Chat Completions 接口的请求体。"""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    model: str = Field(min_length=1)
    user_input: str = Field(
        validation_alias="userInput",
        serialization_alias="userInput",
        min_length=1,
        max_length=MAX_PROMPT_CHARS,
    )
    system_prompt: str | None = Field(
        default=None,
        validation_alias="systemPrompt",
        serialization_alias="systemPrompt",
        max_length=MAX_PROMPT_CHARS,
    )
    temperature: float | None = Field(default=None, ge=0.0, le=1.0)
    top_p: float | None = Field(
        default=None,
        validation_alias="topP",
        serialization_alias="topP",
        ge=0.0,
        le=1.0,
    )
    max_completion_tokens: int | None = Field(
        default=None,
        validation_alias="maxCompletionTokens",
        serialization_alias="maxCompletionTokens",
        ge=1,
        le=MAX_COMPLETION_TOKENS,
    )
    response_format: ResponseFormat | None = Field(
        default=None,
        validation_alias="responseFormat",
        serialization_alias="responseFormat",
    )
    reasoning: ReasoningConfig | None = None
    stream: bool = Field(
        default=False,
        strict=True,
        description="Opt-in SSE; existing graph calls remain non-streaming.",
    )

    def to_payload(self) -> dict[str, Any]:
        """使用 camelCase 别名序列化为 JSON 请求体，省略值为 None 的可选字段。"""

        payload = self.model_dump(by_alias=True, exclude_none=True)
        # 保持已有调用方的请求体不变；服务端的 stream 默认值为 false。
        if "stream" not in self.model_fields_set:
            payload.pop("stream", None)
        return payload


class GatewayMessage(BaseModel):
    """``data.choices[].message``：候选回答中的消息。"""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    role: str = "assistant"
    content: str = ""
    refusal: str | None = None


class GatewayChoice(BaseModel):
    """``data.choices[]``：候选回答。"""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    index: int = 0
    finish_reason: str | None = Field(default=None, validation_alias="finishReason")
    message: GatewayMessage = Field(default_factory=GatewayMessage)


class GatewayUsage(BaseModel):
    """``data.usage``：上游返回的 token 用量。"""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    prompt_tokens: int = Field(default=0, validation_alias="promptTokens")
    completion_tokens: int = Field(default=0, validation_alias="completionTokens")
    total_tokens: int = Field(default=0, validation_alias="totalTokens")


class GatewayChatData(BaseModel):
    """``data``：DigitalOcean Chat Completions 的响应数据。"""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id: str | None = None
    model: str | None = None
    object_type: str | None = Field(default=None, validation_alias="object")
    created: int | None = None
    service_tier: str | None = Field(default=None, validation_alias="serviceTier")
    choices: list[GatewayChoice] = Field(default_factory=list)
    usage: GatewayUsage | None = None


class GatewayChatResponse(BaseModel):
    """平台响应包装：``code`` / ``message`` / ``data``。"""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    code: int
    message: str | None = None
    data: GatewayChatData | None = None

    @property
    def is_success(self) -> bool:
        return self.code == BUSINESS_SUCCESS_CODE

    def first_choice(self) -> GatewayChoice | None:
        if self.data is None or not self.data.choices:
            return None
        return self.data.choices[0]


class GatewayStreamDelta(BaseModel):
    """增量输出，不是完整消息或累计内容快照。"""

    model_config = ConfigDict(extra="ignore")

    role: str | None = None
    content: str | None = None
    refusal: str | None = None


class GatewayStreamChoice(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    index: int = 0
    delta: GatewayStreamDelta = Field(default_factory=GatewayStreamDelta)
    finish_reason: str | None = Field(default=None, validation_alias="finishReason")


class GatewayStreamChunk(BaseModel):
    """实测 SSE 数据采用 snake_case 的 chat.completion.chunk，不含 code/data 包装。

    最后一个用量事件的 choices 为空，不能丢弃；finish_reason 也不代表流已结束。
    它之后还有用量事件，最终才出现 [DONE] 标记。
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    object_type: Literal["chat.completion.chunk"] = Field(validation_alias="object")
    id: str | None = None
    model: str | None = None
    created: int | None = None
    choices: list[GatewayStreamChoice]
    usage: GatewayUsage | None = None


__all__ = [
    "BUSINESS_SUCCESS_CODE",
    "GatewayChatData",
    "GatewayChatRequest",
    "GatewayChatResponse",
    "GatewayChoice",
    "GatewayMessage",
    "GatewayStreamChunk",
    "GatewayStreamChoice",
    "GatewayStreamDelta",
    "GatewayUsage",
    "JsonSchemaSpec",
    "MAX_COMPLETION_TOKENS",
    "MAX_PROMPT_CHARS",
    "ReasoningConfig",
    "ReasoningEffort",
    "ResponseFormat",
    "SUPPORTED_MODELS",
]
