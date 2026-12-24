"""Generate RDS IAM credentials off the event loop, once per physical connect."""

from __future__ import annotations

import asyncio
import threading
from typing import Any, Protocol

import boto3


class TokenProvider(Protocol):
    async def token(self, *, host: str, port: int, user: str, region: str) -> str: ...


class RdsIamTokenProvider:
    """Lazy AWS default credential chain, including refreshable runtime roles.

    Client creation and signing may refresh credentials over the network. Both
    happen in a worker thread. The token is never persisted in an engine URL.
    """

    def __init__(self, *, profile_name: str | None = None) -> None:
        """延迟创建 RDS 客户端，可为数据库单独指定本地 AWS profile。

        :param profile_name: 共享 AWS 配置中的名称；None 沿用默认凭据链。
        """
        self._client: Any = None
        self._lock = threading.Lock()
        self._profile_name = profile_name
        self._closed = False

    def _sign(self, host: str, port: int, user: str, region: str) -> str:
        with self._lock:
            if self._closed:
                raise RuntimeError("IAM 令牌提供器已关闭")
            if self._client is None:
                # 独立 Session 避免更改 S3 等客户端的全局默认身份。
                session = boto3.Session(profile_name=self._profile_name)
                self._client = session.client("rds", region_name=region)
            return self._client.generate_db_auth_token(
                DBHostname=host, Port=port, DBUsername=user, Region=region,
            )

    async def token(self, *, host: str, port: int, user: str, region: str) -> str:
        return await asyncio.to_thread(self._sign, host, port, user, region)

    async def aclose(self) -> None:
        def close() -> None:
            with self._lock:
                # 被取消的 to_thread 签名可能仍在排队；关闭后禁止重新创建客户端。
                self._closed = True
                if self._client is not None:
                    self._client.close()
                    self._client = None

        await asyncio.to_thread(close)
