"""Async Lambda Invoke (``Event``). The second module allowed to import boto3.

``invoke`` is blocking, so every call goes through ``asyncio.to_thread`` the
same way S3 uploads do. Callers never import boto3 themselves.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger("chain_parallelism.observability.lambda_invoke")

# Event Invoke has no idempotency token: a lost response may already represent
# accepted work. Include the initial request in this limit, even when AWS retry
# settings are present in the environment. Status polling uses the S3 client.
_BOTO_CONFIG = Config(retries={"total_max_attempts": 1, "mode": "standard"})


class LambdaInvokeError(RuntimeError):
    """Invocation was not confirmed; the worker may already have started."""


class LambdaInvoker:
    """``InvocationType=Event`` — fire and poll S3 for the result."""

    def __init__(
        self,
        *,
        region: str,
        endpoint_url: str = "",
        client: Any = None,
    ) -> None:
        if not region.strip():
            raise ValueError("region must not be empty")
        self.region = region.strip()
        self._endpoint_url = endpoint_url.strip() or None
        self._client = client
        self._owns_client = client is None
        self._lock = threading.Lock()

    def client(self) -> Any:
        if self._client is None:
            with self._lock:
                if self._client is None:
                    kwargs: dict[str, Any] = {
                        "region_name": self.region,
                        "config": _BOTO_CONFIG,
                    }
                    if self._endpoint_url:
                        kwargs["endpoint_url"] = self._endpoint_url
                    self._client = boto3.client("lambda", **kwargs)
        return self._client

    def close(self) -> None:
        if self._client is not None and self._owns_client:
            self._client.close()
            self._client = None

    def _invoke_event(self, function_name: str, payload: dict[str, Any]) -> str:
        name = function_name.strip()
        if not name:
            raise ValueError("function name must not be empty")
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            response = self.client().invoke(
                FunctionName=name,
                InvocationType="Event",
                Payload=body,
            )
        except (BotoCoreError, ClientError, OSError) as exc:
            raise LambdaInvokeError(f"lambda invoke failed for {name}: {exc}") from exc
        status = int(response.get("StatusCode") or 0)
        # Event invoke returns 202. A 200 here would mean a sync invoke leaked through.
        if status not in {202, 200}:
            raise LambdaInvokeError(f"lambda invoke for {name} returned status {status}")
        metadata = response.get("ResponseMetadata") or {}
        request_id = str(metadata.get("RequestId") or "").strip()
        return request_id

    async def invoke_event(self, function_name: str, payload: dict[str, Any]) -> str:
        """Start the function. Returns the service request id (may be empty)."""

        return await asyncio.to_thread(self._invoke_event, function_name, payload)


__all__ = ["LambdaInvokeError", "LambdaInvoker"]
