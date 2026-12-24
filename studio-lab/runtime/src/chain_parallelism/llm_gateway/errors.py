"""LLM 网关的异常类型层级。

网关客户端抛出的失败均继承 :class:`GatewayError`，LangGraph 节点可用一个
``except`` 统一捕获，也可按具体子类区分鉴权、限流和响应格式错误。
"""

from __future__ import annotations


class GatewayError(RuntimeError):
    """所有网关错误的基类。"""


class GatewayConnectionError(GatewayError):
    """耗尽重试额度后仍未恢复的网络故障或超时。"""

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


class GatewayHTTPError(GatewayError):
    """网关返回了非 2xx 的 HTTP 状态码。"""

    def __init__(self, status_code: int, body: str) -> None:
        super().__init__(f"gateway returned HTTP {status_code}: {body}")
        self.status_code = status_code
        self.body = body


class GatewayAuthError(GatewayHTTPError):
    """401 / 403：Basic 凭证缺失、错误或已过期。"""


class GatewayRateLimitError(GatewayHTTPError):
    """429：耗尽重试额度后仍被限流。"""


class GatewayBusinessError(GatewayError):
    """HTTP 状态为 200，但响应中的业务 ``code`` 不为 200。"""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"gateway business error {code}: {message}")
        self.code = code
        self.detail = message


class GatewayResponseError(GatewayError):
    """响应体无法解码，或缺少调用方依赖的字段。"""


class ResponsesProtocolError(GatewayResponseError):
    """生成可能已经执行；传输层和图层均不得自动重放请求。"""

    retryable = False


class GatewayRefusalError(GatewayError):
    """模型拒绝回答，且未返回可用内容。"""

    def __init__(self, refusal: str) -> None:
        super().__init__(f"model refused to answer: {refusal}")
        self.refusal = refusal


def is_retryable_gateway_error(exc: Exception) -> bool:
    """统一识别可重试的网关错误；已耗尽阶段预算的异常不得被图层重放。"""
    return isinstance(exc, (GatewayConnectionError, GatewayRateLimitError, GatewayResponseError)) and getattr(exc, "retryable", True)


__all__ = [
    "GatewayAuthError",
    "GatewayBusinessError",
    "GatewayConnectionError",
    "GatewayError",
    "GatewayHTTPError",
    "GatewayRateLimitError",
    "GatewayRefusalError",
    "GatewayResponseError",
    "ResponsesProtocolError",
    "is_retryable_gateway_error",
]
