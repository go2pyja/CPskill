"""将宿主配置装配成任务级搜索依赖，统一管理 HTTP 客户端生命周期。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from chain_parallelism.config import Settings
from chain_parallelism.web_search.client import AgentCoreWebSearchClient, WebSearchService


@asynccontextmanager
async def web_search_context(
    enabled: bool,
    settings: Settings,
    *,
    service: WebSearchService | None = None,
) -> AsyncIterator[WebSearchService | None]:
    """关闭时完全跳过 MCP；注入的服务由调用方持有，不在这里关闭。"""
    if not enabled:
        yield None
        return
    if service is not None:
        yield service
        return
    if not settings.web_search_gateway_url:
        raise ValueError("启用联网搜索需要配置 WEB_SEARCH_GATEWAY_URL")
    client = AgentCoreWebSearchClient(
        gateway_url=settings.web_search_gateway_url,
        tool_name=settings.web_search_tool_name,
        protocol_version=settings.web_search_mcp_protocol_version,
        timeout=settings.web_search_timeout,
        iam_region=settings.aws_region if settings.web_search_iam_auth else None,
    )
    try:
        # 在花费模型额度之前确认搜索工具存在；失败时不悄悄退化为无搜索模式。
        await client.discover()
        yield client
    finally:
        await client.aclose()
