"""各阶段共用的协议选择与模型构建工厂。

为任务中的各步骤构建模型实例，共享进程级 ``httpx.AsyncClient`` 连接池。
"""

from __future__ import annotations

from collections.abc import Mapping

import httpx
from langchain_core.language_models.chat_models import BaseChatModel
from pydantic import SecretStr

from chain_parallelism.config import Settings, get_settings
from chain_parallelism.llm_gateway import ChatLLMGateway
from chain_parallelism.llm_gateway.params import GatewayProtocol, StepParams
from chain_parallelism.llm_gateway.responses import ChatGatewayResponses
from chain_parallelism.llm_gateway.responses.schemas import (
    DEFAULT_RESPONSES_PATH, DO_RESPONSES_PATH, ResponsesProvider, validate_model,
)

_shared_clients: dict[float, httpx.AsyncClient] = {}


def shared_async_client(*, timeout: float) -> httpx.AsyncClient:
    """返回进程级 HTTP 客户端；首次使用时创建。"""

    client = _shared_clients.get(timeout)
    if client is None or client.is_closed:
        client = _shared_clients[timeout] = httpx.AsyncClient(timeout=timeout)
    return client


async def close_shared_async_client() -> None:
    """释放共享连接池，用于测试清理和正常关闭服务。"""

    clients = list(_shared_clients.values())
    _shared_clients.clear()
    for client in clients:
        if not client.is_closed:
            await client.aclose()


def _require_gateway(settings: Settings) -> str:
    if not settings.llm_gateway_base_url:
        raise ValueError("LLM_GATEWAY_BASE_URL must be set to call the LLM gateway")
    credential = settings.llm_gateway_credential.get_secret_value()
    if not credential.strip():
        raise ValueError("LLM_GATEWAY_CREDENTIAL must be set to call the LLM gateway")
    return credential


def build_gateway_model(
    *,
    settings: Settings,
    model: str,
    temperature: float | None = None,
    top_p: float | None = None,
    max_completion_tokens: int | None = 4096,
    reasoning_effort: str | None = None,
    protocol: GatewayProtocol | None = None,
    responses_provider: ResponsesProvider | None = None,
    async_client: httpx.AsyncClient | None = None,
) -> BaseChatModel:
    selected = protocol or ("responses" if responses_provider else settings.llm_gateway_protocol)
    if selected not in {"chat_completions", "responses"}:
        raise ValueError(f"unsupported gateway protocol: {selected}")
    response_mode = selected == "responses"
    path = settings.llm_gateway_responses_path if response_mode else settings.llm_gateway_path
    base_url = settings.llm_gateway_base_url
    if responses_provider == "newapi":
        if not response_mode:
            raise ValueError("NewAPI requires the Responses protocol")
        if not settings.newapi_ready:
            raise ValueError("Set NEWAPI_BASE_URL and NEWAPI_API_KEY to use NewAPI")
        base_url = settings.newapi_base_url.removesuffix("/v1")
        path = "/v1/responses"
        credential = settings.newapi_api_key.get_secret_value()
    else:
        credential = _require_gateway(settings)
    if responses_provider in {"grok", "digitalocean"}:
        if not response_mode:
            raise ValueError("An explicit Responses provider requires the Responses protocol")
        validate_model(responses_provider, model)
        # 每次调用按已选通道绑定路径，共用网关凭据，不修改同进程其他任务的默认配置。
        path = DEFAULT_RESPONSES_PATH if responses_provider == "grok" else DO_RESPONSES_PATH
    if not response_mode and temperature is not None and temperature > 1:
        raise ValueError("TEMPERATURE must be between 0 and 1 for chat_completions")
    cls = ChatGatewayResponses if response_mode else ChatLLMGateway
    options = {"streaming": settings.llm_gateway_responses_stream, "provider": responses_provider} if response_mode else {}
    return cls(
        model=model,
        base_url=base_url,
        credential=SecretStr(credential),
        path=path,
        temperature=temperature,
        top_p=top_p,
        max_completion_tokens=max_completion_tokens,
        reasoning_effort=(reasoning_effort or "low") if response_mode else reasoning_effort,
        timeout=settings.llm_gateway_timeout,
        max_retries=settings.llm_gateway_max_retries,
        async_http_client=async_client,
        **options,
    )


def build_step_models(
    steps: Mapping[str, StepParams],
    *,
    settings: Settings | None = None,
    async_client: httpx.AsyncClient | None = None,
) -> dict[str, BaseChatModel]:
    """根据已解析的参数，为各步骤构建对应的网关模型。"""

    resolved = settings or get_settings()
    client = async_client or shared_async_client(timeout=resolved.llm_gateway_timeout)
    return {
        step: build_gateway_model(**params.model_dump(), settings=resolved, async_client=client)
        for step, params in steps.items()
    }


__all__ = [
    "build_gateway_model",
    "build_step_models",
    "close_shared_async_client",
    "shared_async_client",
]
