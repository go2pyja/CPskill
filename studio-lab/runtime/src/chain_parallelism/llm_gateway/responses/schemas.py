"""Responses request contracts for Grok, DigitalOcean and native NewAPI."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from chain_parallelism.llm_gateway.schemas import JsonSchemaSpec

from .schema_normalization import strict_response_schema

DEFAULT_RESPONSES_PATH = "/ai/llm/official-grok/responses"
DO_RESPONSES_PATH = "/ai/llm/digitalocean/responses"
DO_SOL_MODEL = "openai-gpt-6-1-sol"
GROK_MODELS = ("grok-4.5", "grok-4.6", "grok-4.7")
ResponsesProvider = Literal["grok", "digitalocean", "newapi"]
ResponsesModel = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


def responses_provider(path: str) -> ResponsesProvider:
    return "digitalocean" if path.rstrip("/").endswith(DO_RESPONSES_PATH) else "grok"


def validate_model(provider: ResponsesProvider, model: str | None) -> None:
    if provider == "grok" and model is not None and model not in GROK_MODELS:
        raise ValueError("Grok Responses requires a Grok model; select the DO Responses path for DO models")
    if provider in {"digitalocean", "newapi"} and not model:
        raise ValueError(f"{provider} Responses requires a nonempty model ID")


class ResponsesFormat(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    type: Literal["text", "json_object", "json_schema"]
    json_schema: JsonSchemaSpec | None = Field(default=None, alias="jsonSchema")

    @model_validator(mode="after")
    def schema_matches_type(self):
        if (self.type == "json_schema") != (self.json_schema is not None):
            raise ValueError("jsonSchema is required only for type=json_schema")
        return self


class ResponsesRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    # Local routing metadata, never sent to the platform.
    provider: ResponsesProvider = Field(default="grok", exclude=True)
    model: ResponsesModel | None = None
    user_input: str | None = Field(default=None, alias="userInput", min_length=1)
    input: str | list[dict[str, Any]] | None = None
    system_prompt: str | None = Field(default=None, alias="systemPrompt")
    image_urls: list[str] | None = Field(default=None, alias="imageUrls", max_length=20)
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, alias="topP", ge=0, le=1)
    max_completion_tokens: int | None = Field(
        default=None, alias="maxCompletionTokens", ge=1, le=100_000
    )
    reasoning_effort: Literal["low", "medium", "high"] | None = Field(
        default="low", alias="reasoningEffort"
    )
    stream: bool = Field(default=False, strict=True)
    previous_response_id: str | None = Field(default=None, alias="previousResponseId", min_length=1)
    tools: list[dict[str, Any]] | None = Field(default=None, max_length=350)
    tool_choice: Literal["auto", "required", "none"] | dict[str, Any] | None = Field(
        default=None, alias="toolChoice"
    )
    response_format: ResponsesFormat | None = Field(default=None, alias="responseFormat")

    @field_validator("input")
    @classmethod
    def native_input(cls, value):
        if value is not None and (
            not value
            or isinstance(value, str)
            and not value.strip()
            or isinstance(value, list)
            and any(not item for item in value)
        ):
            raise ValueError("input must be nonempty text or nonempty native objects")
        return value

    @model_validator(mode="after")
    def check_combinations(self):
        validate_model(self.provider, self.model)
        if self.provider == "digitalocean":
            if self.previous_response_id is not None:
                raise ValueError("DO ZDR requires full input history; previousResponseId is forbidden")
            if self.image_urls:
                raise ValueError("DO Responses requires native input_image blocks, not imageUrls")
            if self.response_format and self.response_format.type != "json_schema":
                raise ValueError("DO Responses supports only json_schema responseFormat")
        if self.user_input is None and self.input is None:
            raise ValueError("userInput or input is required")
        if self.previous_response_id is not None and (
            self.input is not None or self.system_prompt is not None
        ):
            raise ValueError("previousResponseId cannot be combined with input or systemPrompt")
        if self.image_urls:
            if self.user_input is None:
                raise ValueError("imageUrls requires userInput")
            if any(
                not url.startswith(("https://", "http://", "data:image/"))
                for url in self.image_urls
            ):
                raise ValueError("imageUrls accepts only HTTP(S) or data:image URLs")
        typed = [*(self.tools or [])]
        if isinstance(self.tool_choice, dict):
            typed.append(self.tool_choice)
        if any(not isinstance(item.get("type"), str) or not item["type"].strip() for item in typed):
            raise ValueError("each tool and toolChoice object requires a nonempty type")
        return self

    def to_payload(self) -> dict[str, Any]:
        if self.provider == "newapi":
            return self.native_payload()
        payload = self.model_dump(by_alias=True, exclude_none=True)
        output_schema = (payload.get("responseFormat") or {}).get("jsonSchema")
        if output_schema and output_schema.get("strict") is True:
            # 只适配严格的最终输出；不改变宿主 schema、普通工具调用或非严格请求。
            output_schema["schema"] = strict_response_schema(output_schema["schema"])
        if self.provider == "digitalocean":
            # The platform does not expose reasoning/store/include. ZDR is enforced
            # upstream; the caller sends the complete native history on every turn.
            payload.pop("reasoningEffort", None)
            if self.model == DO_SOL_MODEL:
                payload.pop("temperature", None)
                payload.pop("topP", None)
            for tool in payload.get("tools", []):
                if tool.get("type") == "function":
                    # Preserve optional/default arguments in our existing tools.
                    # Explicit strict schemas supplied by callers stay strict.
                    tool.setdefault("strict", False)
            return payload
        # 显式 null 表示不向上游传递推理配置；字段缺省时网关默认使用 low。
        if self.reasoning_effort is None:
            payload["reasoningEffort"] = None
        return payload

    def native_payload(self) -> dict[str, Any]:
        payload = {"model": self.model, "stream": self.stream, "store": False,
                   "input": self.input if self.input is not None else self.user_input}
        if self.image_urls:
            blocks = [{"type": "input_text", "text": self.user_input}]
            blocks.extend({"type": "input_image", "image_url": url} for url in self.image_urls)
            payload["input"] = [{"role": "user", "content": blocks}]
        for name, value in (("instructions", self.system_prompt), ("max_output_tokens", self.max_completion_tokens),
                            ("tool_choice", self.tool_choice),
                            ("previous_response_id", self.previous_response_id)):
            if value is not None:
                payload[name] = value
        if self.tools is not None:
            payload["tools"] = [({"strict": False, **tool} if tool["type"] == "function" else tool)
                                for tool in self.tools]
        # This NewAPI route accepts low/high but rejects CP's default medium.
        # For medium let the upstream choose its own default.
        if self.reasoning_effort and not (self.model == "deepseek-v4.1-flash-1017" and self.reasoning_effort == "medium"):
            payload["reasoning"] = {"effort": self.reasoning_effort}
        if self.model != DO_SOL_MODEL:
            if self.temperature is not None:
                payload["temperature"] = self.temperature
            if self.top_p is not None:
                payload["top_p"] = self.top_p
        if self.response_format:
            fmt = {"type": self.response_format.type}
            if spec := self.response_format.json_schema:
                fmt.update(spec.model_dump(by_alias=True, exclude_none=True))
                if spec.strict:
                    fmt["schema"] = strict_response_schema(fmt["schema"])
            payload["text"] = {"format": fmt}
        return payload


class ResponsesResult(BaseModel):
    """原样保留原生输出项，包括不透明推理数据和扩展字段。"""

    model_config = ConfigDict(extra="allow")

    id: str = Field(min_length=1)
    status: str
    output: list[dict[str, Any]]
    model: str | None = None
    usage: dict[str, Any] | None = None
    error: Any = None
    incomplete_details: Any = None

    @property
    def text(self) -> str:
        return "".join(
            block["text"]
            for item in self.output
            if item.get("type") == "message"
            for block in item.get("content", [])
            if block.get("type") == "output_text" and isinstance(block.get("text"), str)
        )

    @property
    def function_calls(self) -> list[dict[str, Any]]:
        return [item for item in self.output if item.get("type") == "function_call"]
