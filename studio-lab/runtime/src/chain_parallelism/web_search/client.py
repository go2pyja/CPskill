"""仅调用 WebSearch 的异步 MCP 边界，不绑定模型或读取环境配置。"""

from __future__ import annotations

import asyncio
import codecs
import json
import math
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

_MAX_RESPONSE_BYTES = 1_048_576
_MAX_DISCOVERY_PAGES = 100


class WebSearchError(RuntimeError):
    """可安全传回工具观察的搜索服务异常，不包含远端响应正文。"""


@runtime_checkable
class WebSearchService(Protocol):
    """业务工具所需的最小搜索能力，便于离线注入。"""

    async def search(self, query: str, max_results: int = 5) -> dict: ...


def _validate_arguments(query: str, max_results: int) -> None:
    if not isinstance(query, str) or not query.strip() or len(query) > 200:
        raise ValueError("搜索 query 必须是 1 至 200 字符的非空字符串")
    if type(max_results) is not int or not 1 <= max_results <= 25:
        raise ValueError("搜索 max_results 必须是 1 至 25 的整数")


class AgentCoreWebSearchClient:
    """使用无入站鉴权的 Gateway；仅发现指定的搜索工具，不导入其他工具。"""

    def __init__(
        self,
        gateway_url: str,
        tool_name: str = "",
        protocol_version: str = "2025-03-26",
        timeout: float = 30,
        *,
        http_client: httpx.AsyncClient | None = None,
        iam_region: str | None = None,
    ) -> None:
        try:
            parsed = urlsplit(gateway_url)
            valid_url = (
                parsed.scheme in {"http", "https"}
                and parsed.hostname
                and parsed.username is None
                and parsed.password is None
                and not parsed.fragment
            )
        except (TypeError, ValueError):
            valid_url = False
        if not valid_url:
            raise ValueError("搜索 Gateway URL 必须是无内嵌凭据的完整 HTTP(S) 地址")
        if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("搜索超时必须是大于零的有限秒数")
        if not protocol_version.strip():
            raise ValueError("搜索 MCP 协议版本不能为空")
        self.gateway_url = gateway_url
        self.tool_name = tool_name
        self.protocol_version = protocol_version
        self.timeout = timeout
        self._http = http_client
        self._iam_region = iam_region
        self._owns_http = http_client is None
        self._resolved_name: str | None = None
        self._discovery_lock = asyncio.Lock()
        self._closed = False

    def _client(self) -> httpx.AsyncClient:
        if self._closed:
            raise WebSearchError("web_search_closed: 搜索客户端已经关闭")
        if self._http is None:
            from chain_parallelism.web_search.signing import GatewayAuth

            auth = GatewayAuth(self._iam_region) if self._iam_region else None
            self._http = httpx.AsyncClient(timeout=self.timeout, follow_redirects=False, auth=auth)
        return self._http

    async def aclose(self) -> None:
        """只释放自身创建的连接池，外部注入的连接池由调用方管理。"""
        self._closed = True
        if self._owns_http and self._http is not None:
            await self._http.aclose()
            self._http = None

    @staticmethod
    def _result(payload: Any, request_id: str, *, allow_notification: bool = False) -> dict | None:
        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
            raise WebSearchError("web_search_protocol_error: MCP 响应格式不正确")
        if allow_notification and "id" not in payload and isinstance(payload.get("method"), str):
            return None
        if payload.get("id") != request_id:
            raise WebSearchError("web_search_protocol_error: MCP 响应 ID 不匹配")
        if "error" in payload:
            # 远端错误正文可能包含请求头或凭据，只暴露稳定的错误代码。
            error = payload["error"]
            code = error.get("code") if isinstance(error, dict) else None
            suffix = f"（代码 {code}）" if type(code) is int else ""
            raise WebSearchError(f"web_search_rpc_error: MCP 请求失败{suffix}")
        result = payload.get("result")
        if not isinstance(result, dict):
            raise WebSearchError("web_search_protocol_error: MCP 缺少结果对象")
        if "isError" in result and type(result["isError"]) is not bool:
            raise WebSearchError("web_search_protocol_error: MCP 错误标记不正确")
        if result.get("isError"):
            raise WebSearchError("web_search_tool_error: Gateway 搜索工具执行失败")
        return result

    @staticmethod
    def _json(body: str | bytes) -> Any:
        try:
            return json.loads(body)
        except (ValueError, UnicodeError):
            raise WebSearchError("web_search_protocol_error: MCP 返回了无效 JSON") from None

    async def _read_response(self, response: httpx.Response, request_id: str) -> dict:
        kind = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if kind not in {"application/json", "text/event-stream"}:
            raise WebSearchError("web_search_protocol_error: MCP 响应类型不受支持")
        if kind == "application/json":
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > _MAX_RESPONSE_BYTES:
                    raise WebSearchError("web_search_response_too_large: MCP 响应超过大小上限")
            result = self._result(self._json(bytes(body)), request_id)
            assert result is not None
            return result

        decoder = codecs.getincrementaldecoder("utf-8")()
        pending, lines, size = "", [], 0

        def consume(line: str) -> dict | None:
            line = line.rstrip("\r")
            if not line:
                if not lines:
                    return None
                data = "\n".join(lines)
                lines.clear()
                return self._result(self._json(data), request_id, allow_notification=True)
            if line.startswith("data:"):
                lines.append(line[5:].removeprefix(" "))
            return None

        try:
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > _MAX_RESPONSE_BYTES:
                    raise WebSearchError("web_search_response_too_large: MCP 响应超过大小上限")
                pending += decoder.decode(chunk)
                while "\n" in pending:
                    line, pending = pending.split("\n", 1)
                    result = consume(line)
                    if result is not None:
                        # SSE 可能保持连接；收到当前请求结果后立即结束读取。
                        return result
            pending += decoder.decode(b"", final=True)
        except UnicodeError:
            raise WebSearchError("web_search_protocol_error: MCP SSE 不是有效 UTF-8") from None
        if pending:
            consume(pending)
        result = consume("")
        if result is None:
            raise WebSearchError("web_search_protocol_error: MCP SSE 提前结束，未收到结果")
        return result

    async def _rpc(self, method: str, params: dict) -> dict:
        request_id = uuid4().hex
        params = dict(params)
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": self.protocol_version,
        }
        if self.protocol_version == "2026-07-28":
            headers["Mcp-Method"] = method
            if method == "tools/call":
                headers["Mcp-Name"] = params["name"]
            params["_meta"] = {
                "io.modelcontextprotocol/protocolVersion": self.protocol_version,
                "io.modelcontextprotocol/clientInfo": {
                    "name": "chain-parallelism-web-search", "version": "1.0.0",
                },
                "io.modelcontextprotocol/clientCapabilities": {},
            }
        payload = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        try:
            # 同时限制总体时长，避免持续发送心跳的 SSE 无限占用执行轮次。
            async with asyncio.timeout(self.timeout):
                async with self._client().stream(
                    "POST", self.gateway_url, json=payload, headers=headers,
                    timeout=self.timeout, follow_redirects=False,
                ) as response:
                    if not 200 <= response.status_code < 300:
                        raise WebSearchError(
                            f"web_search_http_error: Gateway 返回 HTTP {response.status_code}"
                        )
                    return await self._read_response(response, request_id)
        except (TimeoutError, httpx.TimeoutException):
            raise WebSearchError("web_search_timeout: Gateway 搜索请求超时，未自动重试") from None
        except httpx.HTTPError:
            raise WebSearchError("web_search_connection_error: Gateway 连接失败，未自动重试") from None

    async def discover(self) -> str:
        """分页发现唯一的 WebSearch 名称；缓存名称，不暴露其他网关工具。"""
        if self._closed:
            raise WebSearchError("web_search_closed: 搜索客户端已经关闭")
        async with self._discovery_lock:
            if self._resolved_name is not None:
                return self._resolved_name
            matches: set[str] = set()
            cursor: str | None = None
            seen_cursors: set[str] = set()
            for _ in range(_MAX_DISCOVERY_PAGES):
                result = await self._rpc("tools/list", {"cursor": cursor} if cursor else {})
                tools = result.get("tools")
                if not isinstance(tools, list):
                    raise WebSearchError("web_search_protocol_error: MCP 工具列表不正确")
                for tool in tools:
                    name = tool.get("name") if isinstance(tool, dict) else None
                    if not isinstance(name, str):
                        raise WebSearchError("web_search_protocol_error: MCP 工具名称不正确")
                    selected = (
                        name == self.tool_name if self.tool_name
                        else name == "WebSearch" or name.rsplit("___", 1)[-1] == "WebSearch"
                    )
                    if selected:
                        matches.add(name)
                cursor = result.get("nextCursor")
                if cursor is None:
                    break
                if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
                    raise WebSearchError("web_search_protocol_error: MCP 工具分页游标不正确")
                seen_cursors.add(cursor)
            else:
                raise WebSearchError("web_search_protocol_error: MCP 工具分页超过上限")
            if not matches:
                raise WebSearchError("web_search_not_found: Gateway 中未找到指定 WebSearch 工具")
            if len(matches) != 1:
                raise WebSearchError("web_search_ambiguous: Gateway 中存在多个 WebSearch，请指定完整工具名")
            self._resolved_name = next(iter(matches))
            return self._resolved_name

    async def search(self, query: str, max_results: int = 5) -> dict:
        """执行一次搜索并保留来源字段；不自动重放可能已经计费的调用。"""
        _validate_arguments(query, max_results)
        name = await self.discover()
        result = await self._rpc(
            "tools/call", {"name": name, "arguments": {"query": query, "maxResults": max_results}},
        )
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        content = result.get("content")
        if not isinstance(content, list):
            raise WebSearchError("web_search_protocol_error: MCP 搜索结果缺少内容")
        if len(content) == 1 and isinstance(content[0], dict) and content[0].get("type") == "text":
            text = content[0].get("text")
            if not isinstance(text, str):
                raise WebSearchError("web_search_protocol_error: MCP 搜索文本格式不正确")
            try:
                decoded = json.loads(text)
            except ValueError:
                pass
            else:
                if isinstance(decoded, dict):
                    return decoded
        # 非结构化内容也按原样保留，不能丢失来源链接或误当成空搜索结果。
        return {"content": content}
