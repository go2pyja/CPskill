"""Deterministic JSON/Schema diagnostics shared by model adapters."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from jsonschema.exceptions import ValidationError as JsonSchemaError

_WEAK = frozenset({"anyOf", "oneOf", "allOf", "if", "then", "else"})
_MAX_DIAGNOSTICS = 8


def _json_pointer(parts: Iterable[Any]) -> str:
    """将字段路径转换为转义后的 JSON Pointer；根路径返回空字符串。"""
    tokens = [str(part).replace("~", "~0").replace("/", "~1") for part in parts]
    return "/" + "/".join(tokens) if tokens else ""


def json_type(value: Any) -> str:
    """返回 JSON 类型名称，避免在模型纠错信息中混用 Python 类型名。"""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    if isinstance(value, str):
        return "string"
    return "integer" if isinstance(value, int) else "number"


def json_parse_diagnostic(exc: json.JSONDecodeError, *, scope: str) -> dict[str, Any]:
    """记录解析器原始输入中的错误位置和附近片段，返回可序列化诊断。

    偏移按 Unicode 字符从零计数，行列从一计数；scope 标明整段响应或字段正文。
    """
    start = max(0, exc.pos - 36)
    return {
        "scope": scope,
        "message": exc.msg,
        "offset": exc.pos,
        "offset_base": 0,
        "offset_unit": "unicode_character",
        "line": exc.lineno,
        "column": exc.colno,
        "line_column_base": 1,
        "snippet_start_offset": start,
        "snippet": exc.doc[start : exc.pos + 36],
    }


def _diagnostic(error: JsonSchemaError) -> dict[str, Any]:
    """把一条 schema 校验错误转换为字段位置、实际类型及约束信息，保留分支错误。"""
    keyword = error.validator
    detail: dict[str, Any] = {
        "path": _json_pointer(error.absolute_path),
        "schema_path": _json_pointer(error.absolute_schema_path),
        "keyword": keyword,
        "actual_type": json_type(error.instance),
    }
    if keyword == "required" and isinstance(error.instance, dict):
        # validator_value lists ALL required fields, not just the missing ones.
        missing = [key for key in error.validator_value if key not in error.instance]
        detail.update(missing_properties=missing, message=f"Missing required properties: {missing}")
    elif keyword == "type":
        detail.update(
            expected=error.validator_value, message=f"Expected type {error.validator_value}"
        )
        expected = error.validator_value
        kinds = expected if isinstance(expected, list) else [expected]
        if (
            isinstance(error.instance, str)
            and "string" not in kinds
            and ("array" in kinds or "object" in kinds)
        ):
            text = error.instance
            if text.lstrip().startswith(("[", "{")):
                try:
                    parsed = json.loads(text)
                except json.JSONDecodeError as exc:
                    detail["embedded_json_error"] = json_parse_diagnostic(exc, scope="field_value")
                else:
                    detail["embedded_json_type"] = json_type(parsed)
    else:
        detail["message"] = error.message[:600]
        if len(error.message) > 600:
            detail["message_truncated"] = True
        if keyword not in _WEAK and keyword not in ("contains", "not"):
            detail["expected"] = error.validator_value
    if error.context:
        detail["branch_errors"] = [_diagnostic(child) for child in error.context[:_MAX_DIAGNOSTICS]]
        detail["omitted_branch_errors"] = max(0, len(error.context) - _MAX_DIAGNOSTICS)
        detail["branch_note"] = (
            "These are alternative schema branches, not simultaneous requirements."
        )
    return detail


def _relevant_errors(error: JsonSchemaError) -> Iterable[JsonSchemaError]:
    # Only discard a null alternative when the instance is non-null and there
    # is exactly ONE non-null branch. Never select a branch of a genuine union.
    """仅在可空联合存在唯一非空分支时展开相关错误，保留真实多分支联合。"""
    if error.validator in ("anyOf", "oneOf") and error.instance is not None:
        options = error.validator_value
        non_null = [i for i, item in enumerate(options) if item != {"type": "null"}]
        if len(non_null) == 1 and len(options) > 1:
            for child in error.context:
                if child.schema_path and child.schema_path[0] == non_null[0]:
                    yield from _relevant_errors(child)
            return
    yield error


def schema_diagnostics(errors: list[JsonSchemaError]) -> list[dict[str, Any]]:
    """从校验器错误生成确定性的去重诊断列表，最多返回八项及省略计数。

    缺失字段和错误位置均取自实际校验结果，不由模型或辅助规则猜测。
    """
    unique: dict[str, dict[str, Any]] = {}
    for error in errors:
        for relevant in _relevant_errors(error):
            detail = _diagnostic(relevant)
            # The same constraint may appear in both properties and allOf/then.
            # Keep its first exact schema location, but do not report it twice.
            signature = {key: value for key, value in detail.items() if key != "schema_path"}
            unique.setdefault(json.dumps(signature, sort_keys=True, ensure_ascii=False), detail)
    details = list(unique.values())
    if len(details) > _MAX_DIAGNOSTICS:
        return [*details[:_MAX_DIAGNOSTICS], {"omitted_errors": len(details) - _MAX_DIAGNOSTICS}]
    return details


