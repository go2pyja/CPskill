"""与模型供应商无关的调用参数；阶段默认值由各阶段自行定义。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from chain_parallelism.llm_gateway.responses.schemas import ResponsesProvider, validate_model
from chain_parallelism.llm_gateway.schemas import ReasoningEffort

GatewayProtocol = Literal["chat_completions", "responses"]


def _validate_protocol_limits(params):
    if params.responses_provider is not None:
        if params.protocol == "chat_completions":
            raise ValueError("指定模型通道需要 Responses 协议")
        if params.model is not None:
            validate_model(params.responses_provider, params.model)
    if params.protocol == "responses" or params.responses_provider is not None:
        if params.max_completion_tokens is not None and params.max_completion_tokens > 100_000:
            raise ValueError("Responses max_completion_tokens must be <= 100000")
        if params.reasoning_effort in {"none", "max"}:
            raise ValueError("Responses reasoning_effort must be low, medium or high")
    elif params.temperature is not None and params.temperature > 1:
        raise ValueError("temperature must be <= 1; explicitly select responses for higher values")
    return params


class StepParams(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    model: str = Field(min_length=1)
    temperature: float = Field(ge=0, le=2)
    top_p: float | None = Field(default=None, ge=0, le=1)
    max_completion_tokens: int = Field(ge=1, le=200_000)
    reasoning_effort: ReasoningEffort = "medium"
    protocol: GatewayProtocol | None = None
    responses_provider: ResponsesProvider | None = None

    @model_validator(mode="after")
    def protocol_limits(self):
        return _validate_protocol_limits(self)


class StepParamOverride(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str | None = Field(default=None, min_length=1)
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, ge=0, le=1)
    max_completion_tokens: int | None = Field(default=None, ge=1, le=200_000)
    reasoning_effort: ReasoningEffort | None = None
    protocol: GatewayProtocol | None = None
    responses_provider: ResponsesProvider | None = None

    @model_validator(mode="after")
    def protocol_limits(self):
        return _validate_protocol_limits(self)

    def applied_to(self, base: StepParams) -> StepParams:
        patch = self.model_dump(exclude_none=True)
        if self.responses_provider:
            patch.setdefault("protocol", "responses")
        return StepParams.model_validate({**base.model_dump(), **patch}) if patch else base
