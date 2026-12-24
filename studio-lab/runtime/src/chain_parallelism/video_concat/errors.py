"""Errors raised by the concat client. The Lambda image has its own copy."""

from __future__ import annotations


class ConcatError(RuntimeError):
    """Video concat failed. The graph node lets this surface to LangSmith."""


class ConcatConfigError(ConcatError):
    """The Runtime is missing CONCAT_LAMBDA_ARN or a well-formed job."""


class ConcatInvokeError(ConcatError):
    """Async Invoke did not accept the job."""


class ConcatJobError(ConcatError):
    """The worker wrote a failed status object."""


class ConcatTimeoutError(ConcatError):
    """The status object did not reach a terminal state in time."""


__all__ = [
    "ConcatConfigError",
    "ConcatError",
    "ConcatInvokeError",
    "ConcatJobError",
    "ConcatTimeoutError",
]
