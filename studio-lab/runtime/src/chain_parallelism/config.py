"""Typed settings loaded once from the environment.

Application modules must not call ``os.getenv`` themselves. Override values in
tests by constructing ``Settings`` directly and passing them into factories.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from chain_parallelism.llm_gateway.client import (
    DEFAULT_CHAT_COMPLETIONS_PATH,
    DEFAULT_MAX_RETRIES,
    DEFAULT_TIMEOUT_SECONDS,
)
from chain_parallelism.llm_gateway.schemas import ReasoningEffort
from chain_parallelism.ownership import LoginTenantId

MAX_CONCAT_CLIPS = 60

_RUNTIME_ARN = re.compile(
    r"arn:(?:aws|aws-cn|aws-us-gov):bedrock-agentcore:"
    r"(?P<region>[a-z]{2}(?:-[a-z]+)+-\d+):\d{12}:runtime/[A-Za-z0-9_-]+"
)


class RuntimeTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    label: str = Field(min_length=1, max_length=120)
    arn: str
    region: str
    qualifier: str = Field(default="DEFAULT", pattern=r"^[A-Za-z0-9_-]{1,100}$")

    @model_validator(mode="after")
    def valid_target(self) -> RuntimeTarget:
        """拒绝非 Runtime ARN、空展示名和与 ARN 不一致的区域。"""
        match = _RUNTIME_ARN.fullmatch(self.arn)
        if match is None:
            raise ValueError("Runtime arn 必须是有效的 AgentCore Runtime ARN")
        if match["region"] != self.region:
            raise ValueError("Runtime region 必须与 ARN 中的区域一致")
        if not self.label.strip():
            raise ValueError("Runtime label 不能为空")
        return self

    def destination(self) -> dict[str, str]:
        """返回可持久化的调用目标；不携带凭证或显示配置。"""
        return self.model_dump(include={"arn", "region", "qualifier"})


class Settings(BaseSettings):
    """Runtime configuration for the LangGraph pipeline."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        populate_by_name=True,
    )

    app_env: str = "development"
    aws_region: str = "us-east-1"
    # 可选数据库能力；开关开启后由 TaskService 持有连接池，HTTP 路由不直接访问。
    database_url: SecretStr = SecretStr("")
    database_auth_mode: Literal["password", "aws_iam"] = "password"
    database_aws_profile: str = ""
    database_aws_region: str = ""
    database_pool_mode: Literal["queue", "null"] = "queue"
    database_pool_size: int = Field(default=2, ge=1)
    database_max_overflow: int = Field(default=3, ge=0)
    database_pool_timeout: float = Field(default=30.0, gt=0)
    database_connect_timeout: int = Field(default=60, ge=1)
    database_pool_recycle: int = Field(default=3600, ge=-1)
    database_echo: bool = False
    database_llm_calls_enabled: bool = False
    database_tasks_enabled: bool = False
    database_ssl_ca_file: str = ""
    # Compatibility-only secret: redact older Runtime errors; never used for model inference.
    model_api_key: str = Field(
        default="",
        validation_alias=AliasChoices("MODEL_API_KEY", "MOONSHOT_API_KEY", "OPENAI_API_KEY"),
    )
    memory_id: str = ""
    # Optional AgentCore Summary resource for main-dialog content, owned by the console.
    content_memory_id: str = ""
    content_memory_scope: str = ""
    agent_name: str = Field(default="chain-parallelism", alias="AGENT_NAME")

    # Integrated LLM gateway for Manager/text-test inference. The credential is the
    # ready-to-use Basic token; a raw ``user:password`` pair is accepted too.
    llm_gateway_base_url: str = ""
    llm_gateway_path: str = DEFAULT_CHAT_COMPLETIONS_PATH
    llm_gateway_protocol: Literal["chat_completions", "responses"] = "responses"
    llm_gateway_responses_path: str = "/ai/llm/official-grok/responses"
    llm_gateway_responses_stream: bool = True
    llm_gateway_credential: SecretStr = SecretStr("")
    newapi_base_url: str = ""
    newapi_api_key: SecretStr = SecretStr("")
    # Verified production LLMs. The upstream catalog also contains media and embedding models.
    newapi_models: tuple[str, ...] = (
        "openai-gpt-6-1-sol", "deepseek-v4.1-flash-1017", "anthropic-claude-5.5-haiku",
        "openai-gpt-6.3-astra", "deepseek-v4.1-flash-1214",
    )

    llm_gateway_timeout: float = DEFAULT_TIMEOUT_SECONDS
    llm_gateway_max_retries: int = DEFAULT_MAX_RETRIES
    # 字节 ASR 由统一后端转发，地址和 Basic 凭据完全共用 LLM_GATEWAY_*。
    # 客户端等待略长于平台的 120 秒；不能借此延长平台自身的处理期限。
    asr_api_timeout: float = Field(default=180.0, gt=120, le=600)

    # 联网搜索是独立 MCP 服务；是否使用由每次请求的 production.enable_web_search 决定。
    web_search_gateway_url: str = ""
    web_search_iam_auth: bool = False
    web_search_tool_name: str = "web-search-tool___WebSearch"
    web_search_mcp_protocol_version: Literal["2025-03-26", "2025-06-18", "2025-11-25"] = "2025-03-26"
    web_search_timeout: float = Field(default=30.0, gt=0, le=120)

    # Media APIs (Grok stills, Wan async video). Same platform host as the LLM
    # gateway in current deploys, but a separate credential so the two can split.
    # Paths are not configured here — callers pick a catalog key.
    media_api_base_url: str = ""
    media_api_credential: SecretStr = SecretStr("")
    media_api_image_timeout: float = 180.0
    media_api_video_timeout: float = 30.0
    media_api_max_retries: int = DEFAULT_MAX_RETRIES
    # Video transport can be configured independently of images and the LLM.
    # Blank values preserve the same-platform media gateway fallback.
    video_api_base_url: str = ""
    video_api_credential: SecretStr = SecretStr("")
    video_direct_create_path: str = "/client-api/ai/action/dag"
    video_direct_api_value: str = "pro_ref_special"
    # Returned filePath -> CDN URL (not the inbound callback host).
    video_host: str = ""
    # Public receiver base; the tool appends a per-job capability path.
    video_callback_base_url: str = ""

    # IFC Manager defaults. Keep established environment variable names.
    producer_model: str = "grok-4.6"
    producer_top_p: float | None = None
    producer_max_tokens: int = 36_000
    producer_reasoning_effort: ReasoningEffort = "medium"
    # Local CLI / web console. Runtime uses MEMORY_ID or an in-process saver.
    producer_checkpoint_path: str = Field(default=".chain_parallelism/checkpoints.sqlite", min_length=1)
    console_data_path: str = Field(default=".chain_parallelism/console", min_length=1)
    console_translation_gateway_base_url: str = ""
    console_translation_gateway_credential: SecretStr = SecretStr("")
    # Local console -> AgentCore, using the server's AWS credential chain.
    agent_runtime_arn: str = ""
    agent_runtime_qualifier: str = "DEFAULT"
    # JSON 白名单只包含目标标识；所有目标共用服务端 AWS 凭证链。
    console_runtime_targets: list[RuntimeTarget] = Field(default_factory=list)
    console_default_runtime_id: str = ""
    console_remote_timeout: float = Field(default=20.0, ge=1, le=60)
    console_remote_poll_interval: float = Field(default=2.0, ge=0.1, le=60)
    # Remote web hosting still binds to loopback behind an authenticated TLS proxy.
    console_cloud_only: bool = False
    # The two Web consoles are test clients. Runtime accepts other production tenants independently.
    console_login_tenants: list[LoginTenantId] = Field(default_factory=lambda: [10086], min_length=1)
    # Production tenants have an external identity allocator. Only explicitly reserved
    # internal-test tenants may allocate new IDs through public console registration.
    console_registration_tenants: list[LoginTenantId] = Field(default_factory=list)
    console_studio_enabled: bool = False
    console_allowed_hosts: list[str] = Field(
        default_factory=lambda: ["127.0.0.1", "localhost", "[::1]"], min_length=1,
    )

    # Observability.
    log_report_profile: str = "standard"
    s3_bucket: str = "studio-lab-disabled.invalid"
    s3_region: str = "us-east-1"
    reference_image_allowed_hosts: str = "cdn.aiveyra.com"
    #: Only for S3-compatible endpoints (MinIO, LocalStack). Blank uses AWS.
    s3_endpoint_url: str = ""
    #: Optional prefix in front of every key, e.g. "staging".
    s3_prefix: str = ""
    #: JSON keyed by model id: {"anthropic-claude-opus-4.6": {"input": 15, "output": 75}}
    #: in USD per million tokens. Blank means costs are omitted from reports.
    model_price_table: dict[str, dict[str, float]] = Field(default_factory=dict)

    # Video concat Lambda (async Event invoke; the graph node polls S3).
    concat_lambda_arn: str = ""
    concat_poll_interval: float = 2.0
    concat_poll_timeout: float = 720.0
    concat_max_clips: int = MAX_CONCAT_CLIPS

    # LangSmith. The SDK reads these from the process environment itself; the
    # typed copies here drive metadata enrichment and the trace URL.
    langsmith_tracing: bool = False
    langsmith_api_key: SecretStr = SecretStr("")
    langsmith_project: str = "chain-parallelism"
    langsmith_endpoint: str = "https://api.smith.langchain.com"

    @field_validator("console_allowed_hosts")
    @classmethod
    def explicit_console_hosts(cls, values: list[str]) -> list[str]:
        hosts = [value.strip().lower() for value in values]
        if any(not host or any(c.isspace() for c in host)
               or any(c in host for c in ("*", "/", "?", "#", "@", chr(92))) for host in hosts):
            raise ValueError("CONSOLE_ALLOWED_HOSTS must contain explicit hostnames/IPs, not wildcards or URLs")
        return list(dict.fromkeys(hosts))

    @model_validator(mode="after")
    def cloud_console_requires_runtime(self) -> Settings:
        if self.console_cloud_only and not (self.agent_runtime_arn.strip() or self.console_runtime_targets):
            raise ValueError("CONSOLE_CLOUD_ONLY requires AGENT_RUNTIME_ARN or CONSOLE_RUNTIME_TARGETS")
        ids = [target.id for target in self.console_runtime_targets]
        if len(ids) != len(set(ids)):
            raise ValueError("CONSOLE_RUNTIME_TARGETS id 必须唯一")
        if self.console_default_runtime_id and self.console_default_runtime_id not in ids:
            raise ValueError("CONSOLE_DEFAULT_RUNTIME_ID 必须是 CONSOLE_RUNTIME_TARGETS 中的 ID")
        for target in self.console_runtime_targets:
            if target.id == "default" and self.agent_runtime_arn.strip() and target.destination() != {
                "arn": self.agent_runtime_arn.strip(), "region": self.aws_region,
                "qualifier": self.agent_runtime_qualifier.strip() or "DEFAULT",
            }:
                raise ValueError("Runtime id default 已保留给 AGENT_RUNTIME_ARN 默认目标")
        return self

    @property
    def has_default_runtime(self) -> bool:
        return bool(self.console_default_runtime_id or self.agent_runtime_arn.strip())

    @field_validator(
        "model_price_table",
        mode="before",
    )
    @classmethod
    def empty_json_is_empty_mapping(cls, value: Any) -> Any:
        # pydantic-settings JSON-decodes complex fields, which fails on "".
        if isinstance(value, str) and not value.strip():
            return {}
        return value



    @property
    def newapi_ready(self) -> bool:
        return bool(self.newapi_base_url and self.newapi_api_key.get_secret_value().strip())

    @field_validator("aws_region", "agent_name")
    @classmethod
    def not_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must not be blank")
        return stripped

    @field_validator("model_api_key", "memory_id", "content_memory_id", "content_memory_scope")
    @classmethod
    def strip_optional(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def separate_content_memory(self) -> Settings:
        if self.content_memory_id:
            if not self.content_memory_scope:
                raise ValueError("CONTENT_MEMORY_SCOPE must identify this console when CONTENT_MEMORY_ID is set")
            if self.content_memory_id.rsplit("/", 1)[-1] == self.memory_id.rsplit("/", 1)[-1]:
                raise ValueError("CONTENT_MEMORY_ID must use a separate resource from checkpoint MEMORY_ID")
        return self


    @field_validator("llm_gateway_base_url", "newapi_base_url", "media_api_base_url", "video_api_base_url",
                     "console_translation_gateway_base_url")
    @classmethod
    def strip_base_url(cls, value: str) -> str:
        return value.strip().rstrip("/")

    @field_validator("video_api_base_url", "console_translation_gateway_base_url", "newapi_base_url")
    @classmethod
    def gateway_base_is_origin(cls, value: str, info: ValidationInfo) -> str:
        if not value:
            return value
        parts = urlsplit(value)
        decoded = unquote(value)
        if (
            parts.scheme not in {"http", "https"} or not parts.hostname
            or parts.username or parts.password or parts.query or parts.fragment
            or any(c.isspace() or ord(c) < 32 for c in decoded)
            or "\\" in decoded
            or any(part in {".", ".."} for part in unquote(parts.path).split("/"))
        ):
            raise ValueError(f"{info.field_name.upper()} must be an HTTP(S) origin with an optional prefix")
        # Accessing port also rejects malformed or out-of-range ports.
        _ = parts.port
        return value

    @field_validator("web_search_gateway_url")
    @classmethod
    def web_search_endpoint_is_explicit(cls, value: str) -> str:
        """校验服务端配置的 MCP 地址，禁止在 URL 中夹带凭据或查询参数。"""
        value = value.strip().rstrip("/")
        if not value:
            return value
        parts = urlsplit(value)
        if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
                or parts.query or parts.fragment or parts.path != "/mcp"
                or any(c.isspace() or ord(c) < 32 for c in value) or "\\" in value):
            raise ValueError("WEB_SEARCH_GATEWAY_URL 必须是以 /mcp 结尾且不含凭据的 HTTPS 地址")
        _ = parts.port
        return value

    @field_validator("web_search_tool_name")
    @classmethod
    def web_search_name_is_explicit(cls, value: str) -> str:
        """只接受具体工具名；留空时由客户端发现唯一的 WebSearch 工具。"""
        value = value.strip()
        if value and not re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", value):
            raise ValueError("WEB_SEARCH_TOOL_NAME 必须是具体的 MCP 工具名称")
        return value

    @field_validator("video_direct_create_path")
    @classmethod
    def video_direct_path_is_relative(cls, value: str) -> str:
        value = value.strip()
        parts, decoded = urlsplit(value), unquote(value)
        if (
            not value.startswith("/") or decoded.startswith("//")
            or parts.scheme or parts.netloc or parts.query or parts.fragment
            or "\\" in decoded or "?" in decoded or "#" in decoded
            or any(c.isspace() or ord(c) < 32 for c in decoded)
            or any(part in {".", ".."} for part in decoded.split("/"))
            or not parts.path.strip("/")
        ):
            raise ValueError("VIDEO_DIRECT_CREATE_PATH must be a same-origin absolute path")
        return value

    @field_validator("video_direct_api_value")
    @classmethod
    def video_direct_api_value_is_token(cls, value: str) -> str:
        value = value.strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value):
            raise ValueError("VIDEO_DIRECT_API_VALUE must be a non-empty workflow identifier")
        return value

    @model_validator(mode="after")
    def gateway_base_excludes_path(self) -> Settings:
        # BASE_URL + PATH are concatenated. A full endpoint in BASE_URL would
        # produce ``.../chat/completions/ai/llm/.../chat/completions``.
        path = self.llm_gateway_path.rstrip("/")
        if path and self.llm_gateway_base_url.endswith(path):
            raise ValueError(
                "LLM_GATEWAY_BASE_URL is the host (plus an optional prefix such as "
                "/external-api), not the full chat/completions URL; put the rest in "
                "LLM_GATEWAY_PATH"
            )
        if self.llm_gateway_base_url.endswith(self.llm_gateway_responses_path.rstrip("/")):
            raise ValueError("LLM_GATEWAY_BASE_URL must not include the Responses endpoint path")
        media = self.media_api_base_url
        if "/ai/images" in media or "/ai/videos" in media:
            raise ValueError(
                "MEDIA_API_BASE_URL is the host (plus /external-api), not a "
                "generation path; grok/wan routes live in api_services catalogs"
            )
        return self

    @field_validator("llm_gateway_path", "llm_gateway_responses_path")
    @classmethod
    def path_is_absolute(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped.startswith("/"):
            raise ValueError("LLM_GATEWAY_PATH must start with '/'")
        return stripped

    @field_validator("llm_gateway_timeout", "media_api_image_timeout", "media_api_video_timeout")
    @classmethod
    def timeout_positive(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("timeout must be > 0")
        return value

    @field_validator("concat_poll_interval")
    @classmethod
    def concat_interval_positive(cls, value: float) -> float:
        if not 0.2 <= value <= 30:
            raise ValueError("CONCAT_POLL_INTERVAL must be between 0.2 and 30 seconds")
        return value

    @field_validator("concat_poll_timeout")
    @classmethod
    def concat_timeout_in_range(cls, value: float) -> float:
        if not 1 <= value <= 900:
            raise ValueError("CONCAT_POLL_TIMEOUT must be between 1 and 900 seconds")
        return value

    @field_validator("concat_max_clips")
    @classmethod
    def concat_max_clips_in_range(cls, value: int) -> int:
        if not 2 <= value <= MAX_CONCAT_CLIPS:
            raise ValueError(f"CONCAT_MAX_CLIPS must be between 2 and {MAX_CONCAT_CLIPS}")
        return value

    @field_validator("concat_lambda_arn")
    @classmethod
    def strip_concat_arn(cls, value: str) -> str:
        return value.strip()

    @field_validator("llm_gateway_max_retries", "media_api_max_retries")
    @classmethod
    def retries_not_negative(cls, value: int) -> int:
        if value < 0:
            raise ValueError("max retries must be >= 0")
        return value

    @field_validator("producer_top_p")
    @classmethod
    def producer_top_p_in_range(cls, value: float | None) -> float | None:
        if value is not None and not 0 <= value <= 1:
            raise ValueError("producer top_p must be between 0 and 1")
        return value

    @field_validator("producer_max_tokens")
    @classmethod
    def producer_max_tokens_in_range(cls, value: int) -> int:
        if not 1 <= value <= 200_000:
            raise ValueError("producer max tokens must be between 1 and 200000")
        return value

    @field_validator("producer_model", "s3_bucket", "s3_region", "producer_checkpoint_path")
    @classmethod
    def producer_not_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must not be blank")
        return stripped

    @field_validator("producer_reasoning_effort")
    @classmethod
    def producer_reasoning_effort_is_known(cls, value: str) -> str:
        name = value.strip()
        allowed = {"none", "low", "medium", "high", "max"}
        if name not in allowed:
            raise ValueError(f"PRODUCER_REASONING_EFFORT must be one of {sorted(allowed)}")
        return name

    @field_validator("s3_endpoint_url", "s3_prefix", "langsmith_endpoint", "langsmith_project")
    @classmethod
    def strip_observability_strings(cls, value: str) -> str:
        return value.strip().strip("/")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings singleton."""

    return Settings()


def reset_settings() -> None:
    """Drop the cached settings object. Intended for tests."""

    get_settings.cache_clear()
