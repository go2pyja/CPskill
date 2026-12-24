"""通过 AgentCore Gateway 提供可选联网搜索。"""

from chain_parallelism.web_search.client import (
    AgentCoreWebSearchClient,
    WebSearchError,
    WebSearchService,
)

__all__ = ["AgentCoreWebSearchClient", "WebSearchError", "WebSearchService"]
