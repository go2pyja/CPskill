"""由调用方管理生命周期的异步 SQLAlchemy 引擎、连接池和会话工厂。

导入前需安装 ``database`` 可选依赖。创建 Database 不会立即连接数据库、
迁移表或重试业务语句。同一进程和事件循环内可共享实例，但每个并发操作
应使用独立连接或会话；调用方须等待正在执行的操作结束后再释放连接池。
"""

from __future__ import annotations

import ssl
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import AsyncAdaptedQueuePool, NullPool, Pool, StaticPool

from chain_parallelism.config import Settings
from chain_parallelism.infrastructure.aws_auth import RdsIamTokenProvider, TokenProvider


class DatabaseConfigError(ValueError):
    """数据库配置无效，错误说明中不包含认证凭据。"""


class DatabaseConfig(BaseModel):
    """数据库连接、认证与连接池的不可变配置。"""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True, extra="forbid")

    url: SecretStr
    auth_mode: Literal["password", "aws_iam"] = "password"
    pool_mode: Literal["queue", "null"] = "queue"
    pool_size: int = Field(default=2, ge=1)
    max_overflow: int = Field(default=3, ge=0)
    pool_timeout: float = Field(default=30.0, gt=0)
    connect_timeout: int = Field(default=60, ge=1)
    pool_recycle: int = Field(default=3600, ge=-1)
    echo: bool = False
    ssl_ca_file: str = ""
    aws_region: str = "us-east-1"
    aws_profile: str = ""

    @classmethod
    def from_settings(cls, settings: Settings) -> DatabaseConfig:
        """从项目配置提取数据库连接及连接池参数。

        :param settings: 已加载环境变量及配置文件的项目配置对象。
        """
        raw_url = settings.database_url.get_secret_value().strip()
        production = settings.app_env.strip().casefold() == "production"
        if production and not raw_url.startswith("postgresql+psycopg://"):
            raise DatabaseConfigError("Production requires a PostgreSQL DATABASE_URL for cp_production")
        if raw_url.startswith("postgresql+psycopg://"):
            try:
                source = make_url(raw_url)
                _ = source.port
                if production and (not source.host or source.database not in {"cp_production", "postgres"}
                                   or set(source.query) & {"dbname", "database", "service", "host", "hostaddr", "port"}):
                    raise DatabaseConfigError("Production requires the cp_production database on the configured host")
                # Existing registry secrets point to the cluster's maintenance database.
                if source.database in {None, "", "postgres"}:
                    raw_url = source.set(database="cp_production").render_as_string(hide_password=False)
            except DatabaseConfigError:
                raise
            except (ArgumentError, ValueError):
                raise DatabaseConfigError("DATABASE_URL is invalid") from None
        return cls(
            url=raw_url, auth_mode=settings.database_auth_mode,
            pool_mode=settings.database_pool_mode, pool_size=settings.database_pool_size,
            max_overflow=settings.database_max_overflow,
            pool_timeout=settings.database_pool_timeout,
            connect_timeout=settings.database_connect_timeout,
            pool_recycle=settings.database_pool_recycle, echo=settings.database_echo,
            ssl_ca_file=settings.database_ssl_ca_file,
            aws_region=settings.database_aws_region or settings.aws_region,
            aws_profile=settings.database_aws_profile,
        )


class Database:
    """封装异步引擎、会话工厂及本实例持有的认证资源。"""

    def __init__(self, engine: AsyncEngine, *, owned_auth: RdsIamTokenProvider | None = None):
        """绑定异步引擎并创建会话工厂，不立即建立数据库连接。

        :param engine: 由本实例负责释放的 SQLAlchemy 异步引擎。
        :param owned_auth: 需随本实例关闭的 IAM 令牌提供器；为 None 时无需管理。
        """
        self.engine = engine
        self.session_factory = async_sessionmaker(
            engine, class_=AsyncSession, expire_on_commit=False,
        )
        self._owned_auth = owned_auth

    @property
    def pool(self) -> Pool:
        """返回底层连接池供诊断使用，异步取连接请使用 engine.connect/begin。"""
        return self.engine.pool

    async def ping(self) -> None:
        """获取连接并执行 SELECT 1，连接或查询失败时直接抛出异常。"""
        async with self.engine.connect() as connection:
            await connection.execute(text("SELECT 1"))

    async def dispose(self) -> None:
        """释放引擎连接池并关闭自有认证资源，调用前应等待业务操作结束。"""
        try:
            await self.engine.dispose()
        finally:
            if self._owned_auth is not None:
                await self._owned_auth.aclose()

    async def __aenter__(self) -> Database:
        """进入异步上下文并返回当前实例，不主动建立连接。"""
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        """退出异步上下文时释放资源，不吞掉业务异常。

        :param exc_type: 上下文内抛出的异常类型，正常退出时为 None。
        :param exc: 上下文内抛出的异常实例，正常退出时为 None。
        :param tb: 异常的回溯信息，正常退出时为 None。
        """
        await self.dispose()


def _url(config: DatabaseConfig) -> URL:
    """解析并校验数据库 URL，避免在配置错误中泄露连接凭据。

    :param config: 包含连接字符串、认证模式及连接池模式的数据库配置。
    """
    try:
        url = make_url(config.url.get_secret_value().strip())
        # 访问端口属性时一并校验 URL 中的端口格式。
        _ = url.port
    except (ArgumentError, ValueError, TypeError):
        # SQLAlchemy 的解析错误可能包含带密码的原始 URL，因此改用固定说明。
        raise DatabaseConfigError("DATABASE_URL is missing or invalid") from None
    if url.drivername not in {"postgresql+psycopg", "mysql+aiomysql", "sqlite+aiosqlite"}:
        raise DatabaseConfigError(
            "Supported URLs: postgresql+psycopg, mysql+aiomysql, sqlite+aiosqlite"
        )
    if config.auth_mode not in {"password", "aws_iam"}:
        raise DatabaseConfigError("DATABASE_AUTH_MODE must be password or aws_iam")
    if config.pool_mode not in {"queue", "null"}:
        raise DatabaseConfigError("DATABASE_POOL_MODE must be queue or null")
    return url


def _iam_creator(
    url: URL, config: DatabaseConfig, provider: TokenProvider,
) -> Callable[[], Awaitable[Any]]:
    """校验 IAM 连接参数，构造每次新建物理连接时获取令牌的异步工厂。

    :param url: 已解析的 PostgreSQL 连接地址，不应包含密码或令牌。
    :param config: 包含 AWS 区域、连接超时和 TLS 证书配置的数据库配置。
    :param provider: 按目标主机、端口和用户生成 IAM 认证令牌的提供器。
    """
    import certifi
    import psycopg

    if url.drivername != "postgresql+psycopg":
        raise DatabaseConfigError("aws_iam currently requires postgresql+psycopg")
    if not url.host or not url.username or not url.database or not config.aws_region.strip():
        raise DatabaseConfigError("IAM requires a URL host, user, database and AWS_REGION")
    if url.password:
        raise DatabaseConfigError("Do not store a password or IAM token in an aws_iam URL")
    # 禁止查询参数覆盖主机或用户，避免实际连接目标与令牌签名目标不一致。
    allowed = {"sslmode", "sslrootcert", "connect_timeout", "application_name", "options"}
    if set(url.query) - allowed or any(not isinstance(v, str) for v in url.query.values()):
        raise DatabaseConfigError("Unsupported or repeated IAM URL query parameter")
    parameters: dict[str, Any] = dict(url.query)
    if parameters.get("sslmode", "verify-full") != "verify-full":
        raise DatabaseConfigError("IAM connections require sslmode=verify-full")
    parameters.update(url.translate_connect_args(username="user", database="dbname"))
    parameters.update(port=url.port or 5432, sslmode="verify-full")
    # Express 公网访问网关使用公共 ACM 根证书，普通 RDS 可显式指定 RDS CA 证书包。
    parameters["sslrootcert"] = config.ssl_ca_file or parameters.get("sslrootcert") or certifi.where()
    try:
        timeout = int(parameters.get("connect_timeout", config.connect_timeout))
        if timeout < 1:
            raise ValueError
    except (ValueError, TypeError):
        raise DatabaseConfigError("IAM connect_timeout must be a positive integer") from None
    parameters["connect_timeout"] = timeout

    async def connect():
        """获取新的 IAM 令牌，并建立启用完整 TLS 校验的物理连接。"""
        token = await provider.token(
            host=url.host, port=url.port or 5432, user=url.username, region=config.aws_region,
        )
        return await psycopg.AsyncConnection.connect(**{**parameters, "password": token})

    return connect


def create_database(
    config: DatabaseConfig, *, token_provider: TokenProvider | None = None,
) -> Database:
    """创建延迟连接的数据库资源，需在启动时验证连通性可显式调用 ping。

    队列连接池将每个实例的连接数限制为 pool_size + max_overflow。
    NullPool 在归还连接时立即关闭连接，不限制并发数。
    SQLite 内存数据库使用 StaticPool，避免取还连接时丢失数据。

    :param config: 数据库 URL、认证方式及连接池参数。
    :param token_provider: 可选的 IAM 令牌提供器，仅用于 aws_iam 模式；
        外部传入时由调用方管理生命周期，未传入时由本工具创建并负责关闭。
    """
    url = _url(config)
    memory = url.drivername == "sqlite+aiosqlite" and (
        url.database in {None, "", ":memory:"} or url.query.get("mode") == "memory"
    )
    if memory and config.pool_mode == "null":
        raise DatabaseConfigError("An in-memory SQLite database requires queue mode (StaticPool)")
    options: dict[str, Any] = {
        "echo": config.echo, "hide_parameters": True, "pool_pre_ping": True,
        "pool_recycle": config.pool_recycle,
    }
    if config.pool_mode == "null":
        options["poolclass"] = NullPool
    elif memory:
        options["poolclass"] = StaticPool
        # 回收唯一连接会丢失内存数据库内容，因此禁用定时回收。
        options["pool_recycle"] = -1
    else:
        options.update(
            poolclass=AsyncAdaptedQueuePool, pool_size=config.pool_size,
            max_overflow=config.max_overflow, pool_timeout=config.pool_timeout,
        )
    owned_auth = None
    if config.auth_mode == "aws_iam":
        provider = token_provider
        if provider is None:
            owned_auth = provider = RdsIamTokenProvider(profile_name=config.aws_profile or None)
        options["async_creator"] = _iam_creator(url, config, provider)
    else:
        if token_provider is not None:
            raise DatabaseConfigError("A token provider requires aws_iam authentication")
        args: dict[str, Any] = {}
        if url.drivername == "postgresql+psycopg":
            args["connect_timeout"] = url.query.get("connect_timeout", config.connect_timeout)
            if config.ssl_ca_file:
                args.update(sslrootcert=config.ssl_ca_file, sslmode="verify-full")
        elif url.drivername == "mysql+aiomysql":
            args["connect_timeout"] = float(url.query.get("connect_timeout", config.connect_timeout))
            if config.ssl_ca_file:
                args["ssl"] = ssl.create_default_context(cafile=config.ssl_ca_file)
        options["connect_args"] = args
    return Database(create_async_engine(url, **options), owned_auth=owned_auth)
