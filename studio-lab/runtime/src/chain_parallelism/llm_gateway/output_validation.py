"""面向轻量 Pydantic 输出的本地 JSON 规范化与校验。

复用网关解码器和公共诊断构建器；本地校验始终使用完整
schema，而不是发给网关的简化 schema。这里不调用 LLM 或存储，
也不会改写事件历史中保存的模型原始文本。
"""

from __future__ import annotations

import json
from typing import Any, TypeVar

from jsonschema import Draft202012Validator, FormatChecker
from pydantic import BaseModel, ValidationError

from chain_parallelism.llm_gateway.json_decode import loads_json, normalize_containers
from chain_parallelism.llm_gateway.schema_diagnostics import (
    json_parse_diagnostic,
    schema_diagnostics,
)
from chain_parallelism.llm_gateway.schema_tools import inline_refs

T = TypeVar("T", bound=BaseModel)


class StructuredOutputValidationError(ValueError):
    """只有响应校验失败才允许触发一轮 LLM 纠错。"""

    def __init__(self, diagnostics: list[dict[str, Any]]):
        self.diagnostics = diagnostics
        first = diagnostics[0]
        if "path" in first:
            location = first["path"] or "<root>"
        else:
            location = "pydantic validation" if "pydantic_location" in first else "host rule"
        message = first.get("message", "structured output validation failed")
        if "actual_type" in first:
            message += f"; actual type {first['actual_type']}"
        parse = first.get("parse_error") or first.get("embedded_json_error")
        if parse:
            message += (
                f"; {parse['scope']} JSON error at char {parse['offset']}: {parse['message']}"
            )
        super().__init__(f"{location}: {message}")

    def errors(self) -> list[dict[str, Any]]:
        """保留 error_fields 属性，以兼容现有报告器的鸭子类型接口。"""
        return [
            {
                "loc": tuple(
                    part.replace("~1", "/").replace("~0", "~")
                    for part in item["path"].split("/")[1:]
                ),
                "type": item.get("keyword"),
                "msg": item.get("message", ""),
            }
            for item in self.diagnostics
            if "path" in item
        ]


def _pydantic_diagnostics(error: ValidationError, instance: Any) -> list[dict[str, Any]]:
    """对于 JSON Schema 无法表达的约束，采用 Pydantic 自身报告的错误位置。"""
    details = error.errors(include_url=False, include_input=False)
    result = []
    for item in details[:8]:
        tokens = [str(part).replace("~", "~0").replace("/", "~1") for part in item["loc"]]
        detail = {"keyword": item["type"], "message": item["msg"], "source": "pydantic"}
        # 联合类型的错误位置可能包含分支／模型名称，不一定是真实 JSON 键。
        # 仅当整条路径都能定位时，才提供 JSON Pointer。
        value = instance
        for part in item["loc"]:
            if isinstance(value, dict) and part in value:
                value = value[part]
            elif isinstance(value, list) and isinstance(part, int) and 0 <= part < len(value):
                value = value[part]
            else:
                detail["pydantic_location"] = list(item["loc"])
                break
        else:
            detail["path"] = "/" + "/".join(tokens) if tokens else ""
        result.append(detail)
    if len(details) > 8:
        result.append({"omitted_errors": len(details) - 8})
    return result


def parse_structured_output(
    text: str,
    schema: type[T],
    *,
    host_schema: dict[str, Any] | None = None,
    repairs: list[dict[str, Any]] | None = None,
) -> tuple[T, int]:
    """解码容器、执行完整校验，返回（类型化结果，解包数量）。

    先检查 JSON 类型，再执行 Pydantic 的附加校验（如拒绝仅含空白的名称）。
    有歧义的错误字符串保持不变，错误位置指向原始响应或字段值。
    """
    contract = host_schema if host_schema is not None else inline_refs(schema.model_json_schema())
    accepted_repairs: list[dict[str, Any]] = []
    try:
        raw = loads_json(text, repairs=accepted_repairs)
    except json.JSONDecodeError as exc:
        raise StructuredOutputValidationError(
            [
                {
                    "path": "",
                    "keyword": "json_syntax",
                    "expected": contract.get("type", "object"),
                    "message": "Response is not valid JSON",
                    "parse_error": json_parse_diagnostic(exc, scope="response_text"),
                }
            ]
        ) from exc
    normalized, count = normalize_containers(raw, contract, repairs=accepted_repairs)
    errors = list(
        Draft202012Validator(contract, format_checker=FormatChecker()).iter_errors(normalized)
    )
    if errors:
        raise StructuredOutputValidationError(schema_diagnostics(errors))
    try:
        result = schema.model_validate(normalized)
    except ValidationError as exc:
        raise StructuredOutputValidationError(_pydantic_diagnostics(exc, normalized)) from exc
    if repairs is not None:
        repairs.extend(accepted_repairs)
    return result, count
