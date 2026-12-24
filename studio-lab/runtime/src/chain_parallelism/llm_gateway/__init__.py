"""LLM 网关适配层（``/ai/llm/digitalocean/chat/completions``）。

从 HTTP 协议到图调用的分层如下：

* :mod:`schemas` —— Pydantic 请求与响应契约
* :mod:`errors` —— 异常类型层级
* :mod:`client` —— 基于 ``httpx`` 的鉴权、重试及错误映射
* :mod:`chat_model` —— 供图调用的 LangChain ``BaseChatModel`` 适配器
"""

from chain_parallelism.llm_gateway.chat_model import (
    DEFAULT_MAX_COMPLETION_TOKENS,
    ChatLLMGateway,
    render_messages,
)
from chain_parallelism.llm_gateway.client import (
    DEFAULT_CHAT_COMPLETIONS_PATH,
    GatewayClient,
    build_authorization,
    parse_response,
)
from chain_parallelism.llm_gateway.errors import (
    GatewayAuthError,
    GatewayBusinessError,
    GatewayConnectionError,
    GatewayError,
    GatewayHTTPError,
    GatewayRateLimitError,
    GatewayRefusalError,
    GatewayResponseError,
)
from chain_parallelism.llm_gateway.schemas import (
    SUPPORTED_MODELS,
    GatewayChatData,
    GatewayChatRequest,
    GatewayChatResponse,
    GatewayChoice,
    GatewayMessage,
    GatewayStreamChoice,
    GatewayStreamChunk,
    GatewayStreamDelta,
    GatewayUsage,
    JsonSchemaSpec,
    ReasoningConfig,
    ResponseFormat,
)

__all__ = [
    "DEFAULT_CHAT_COMPLETIONS_PATH",
    "DEFAULT_MAX_COMPLETION_TOKENS",
    "SUPPORTED_MODELS",
    "ChatLLMGateway",
    "GatewayAuthError",
    "GatewayBusinessError",
    "GatewayChatData",
    "GatewayChatRequest",
    "GatewayChatResponse",
    "GatewayChoice",
    "GatewayClient",
    "GatewayConnectionError",
    "GatewayError",
    "GatewayHTTPError",
    "GatewayMessage",
    "GatewayRateLimitError",
    "GatewayRefusalError",
    "GatewayResponseError",
    "GatewayStreamChunk",
    "GatewayStreamChoice",
    "GatewayStreamDelta",
    "GatewayUsage",
    "JsonSchemaSpec",
    "ReasoningConfig",
    "ResponseFormat",
    "build_authorization",
    "parse_response",
    "render_messages",
]
