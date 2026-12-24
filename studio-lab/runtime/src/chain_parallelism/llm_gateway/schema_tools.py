"""Adapt generic JSON schemas to model-provider dialects; retain full host validation."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast

REF_KEY = "$ref"
DEFS_KEY = "$defs"
CONDITIONAL_KEYS = frozenset({"if", "then", "else"})
#: DigitalOcean maps json_schema onto ``tools.0.custom.input_schema`` and
#: rejects these combinators on the *root* object. Nested unions used to stay;
#: ``tool_object`` flattens them so ``data``/``issues`` cannot be emitted as strings.
COMBINATOR_KEYS = frozenset({"allOf", "oneOf", "anyOf"})
ROOT_COMBINATORS = COMBINATOR_KEYS

DOCUMENT_KEYS = frozenset({"$schema", "$comment", "$id"})
DESCRIPTION_KEYS = frozenset({"description"})
UNSUPPORTED_APPLICATORS = frozenset({"contains", "not", "unevaluatedProperties"})

VALIDATION_KEYWORDS = frozenset(
    {
        "pattern",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
    }
)


@dataclass(frozen=True)
class SchemaDialect:
    """Which JSON Schema features the upstream provider is known to accept."""

    name: str
    inline_refs: bool = True
    strip_titles: bool = True
    keep_validation_keywords: bool = True
    strip_conditionals: bool = True
    flatten_combinators: bool = False
    strip_descriptions: bool = False
    strip_document_keys: bool = False


PERMISSIVE_DIALECT = SchemaDialect(name="permissive")
STRICT_SUBSET_DIALECT = SchemaDialect(name="strict_subset", keep_validation_keywords=False)
TOOL_OBJECT_DIALECT = SchemaDialect(
    name="tool_object",
    flatten_combinators=True,
    strip_descriptions=True,
    strip_document_keys=True,
)

DIALECTS: Mapping[str, SchemaDialect] = {
    PERMISSIVE_DIALECT.name: PERMISSIVE_DIALECT,
    STRICT_SUBSET_DIALECT.name: STRICT_SUBSET_DIALECT,
    TOOL_OBJECT_DIALECT.name: TOOL_OBJECT_DIALECT,
}


def resolve_dialect(name: str) -> SchemaDialect:
    """按名称返回已登记的模型 schema 方言；未知名称立即报错。"""
    try:
        return DIALECTS[name]
    except KeyError:
        raise ValueError(
            f"unknown schema dialect {name!r}; expected one of {sorted(DIALECTS)}"
        ) from None


def inline_refs(schema: Mapping[str, Any]) -> dict[str, Any]:
    """展开根 $defs 中的引用并移除定义区，返回新结构；拒绝循环或缺失引用。"""

    defs = schema.get(DEFS_KEY) or {}

    def resolve(node: Any, seen: frozenset[str]) -> Any:
        """递归展开对象与数组中的引用，并用当前引用链检测循环。"""
        if isinstance(node, dict):
            ref = node.get(REF_KEY)
            if isinstance(ref, str):
                name = ref.rsplit("/", 1)[-1]
                if name in seen:
                    raise ValueError(f"recursive $ref is not supported: {ref}")
                target = defs.get(name)
                if target is None:
                    raise ValueError(f"unknown $ref target: {ref}")
                resolved = resolve(target, seen | {name})
                siblings = {
                    key: resolve(value, seen) for key, value in node.items() if key != REF_KEY
                }
                return {**resolved, **siblings}
            return {key: resolve(value, seen) for key, value in node.items() if key != DEFS_KEY}
        if isinstance(node, list):
            return [resolve(item, seen) for item in node]
        return node

    return cast("dict[str, Any]", resolve(schema, frozenset()))


def _prune(node: Any, *, drop_keys: frozenset[str]) -> Any:
    """递归复制结构并移除指定关键字，保留其他值。"""
    if isinstance(node, dict):
        return {
            key: _prune(value, drop_keys=drop_keys)
            for key, value in node.items()
            if key not in drop_keys
        }
    if isinstance(node, list):
        return [_prune(item, drop_keys=drop_keys) for item in node]
    return node


def forbid_extra_properties(node: Any) -> None:
    """原地补齐对象类型和缺省的 additionalProperties=false，已有显式设置保持不变。"""

    if isinstance(node, dict):
        if (node.get("type") == "object" or "properties" in node) and "additionalProperties" not in node:
            node["additionalProperties"] = False
        if "properties" in node and "type" not in node:
            node["type"] = "object"
        for value in node.values():
            forbid_extra_properties(value)
    elif isinstance(node, list):
        for item in node:
            forbid_extra_properties(item)


def _is_null_schema(node: Mapping[str, Any]) -> bool:
    """判断 schema 是否明确声明 null 类型。"""
    return node.get("type") == "null"


def _meaningful_schema(node: Mapping[str, Any]) -> bool:
    """判断 schema 是否含标题、说明和注释之外的约束。"""
    return any(key not in {"title", "description", "$comment"} for key in node)


def split_null_union(schema: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    """拆分可识别的单一类型与 null 联合，返回核心 schema 和是否可空的标记。

    无法唯一拆分时返回浅拷贝和 False，不猜测真实联合类型的分支。
    """

    node = dict(schema)
    for comb in ("anyOf", "oneOf"):
        options = node.get(comb)
        if not isinstance(options, list) or not options:
            continue
        if not all(isinstance(item, dict) for item in options):
            continue
        nulls = [item for item in options if _is_null_schema(item)]
        rest = [item for item in options if not _is_null_schema(item)]
        if not nulls:
            continue
        siblings = {key: value for key, value in node.items() if key != comb}
        if len(rest) == 1:
            return {**rest[0], **siblings}, True
        if not rest:
            return {**siblings, "type": "null"}, True
    return node, False


def merge_schemas(left: Mapping[str, Any], right: Mapping[str, Any]) -> dict[str, Any]:
    """合并 schema 的属性和必填项，返回新字典；普通关键字由右侧覆盖。"""

    if not left:
        return dict(right)
    if not right:
        return dict(left)
    merged = dict(left)
    for key, value in right.items():
        if key == "properties" and isinstance(value, dict):
            properties = dict(merged.get("properties") or {})
            properties.update(value)
            merged["properties"] = properties
        elif key == "required" and isinstance(value, list):
            merged["required"] = list(
                dict.fromkeys([*(merged.get("required") or []), *value])
            )
        elif key in COMBINATOR_KEYS:
            continue
        else:
            merged[key] = value
    return merged


def flatten_combinators(node: Any) -> Any:
    """递归展开组合约束，返回适合工具输入的对象或数组提示结构。

    可空字段从必填项移除；这里只简化模型侧提示，完整约束仍由宿主 schema 校验。
    """

    if isinstance(node, list):
        return [flatten_combinators(item) for item in node]
    if not isinstance(node, dict):
        return node

    schema = dict(node)
    for key in UNSUPPORTED_APPLICATORS:
        schema.pop(key, None)

    allof = schema.pop("allOf", None)
    remainder = {key: value for key, value in schema.items() if key not in COMBINATOR_KEYS}
    flattened = {
        key: flatten_combinators(value) if key not in {"properties", "required"} else value
        for key, value in remainder.items()
    }

    if isinstance(allof, list):
        acc: dict[str, Any] = {}
        for part in allof:
            if isinstance(part, dict) and _meaningful_schema(part):
                acc = merge_schemas(acc, flatten_combinators(part))
        flattened = merge_schemas(acc, flattened)

    for comb in ("anyOf", "oneOf"):
        options = schema.get(comb)
        if not isinstance(options, list):
            continue
        dict_opts = [flatten_combinators(item) for item in options if isinstance(item, dict)]
        non_null = [item for item in dict_opts if not _is_null_schema(item)]
        if len(non_null) == 1:
            flattened = merge_schemas(flatten_combinators(non_null[0]), flattened)
        elif len(non_null) > 1:
            objects = [
                item
                for item in non_null
                if item.get("type") == "object" or "properties" in item
            ]
            chosen = objects or non_null
            acc = {}
            for item in chosen:
                acc = merge_schemas(acc, item)
            flattened = merge_schemas(acc, flattened)
        elif dict_opts:
            flattened["type"] = "null"

    properties = flattened.get("properties")
    if isinstance(properties, dict):
        required = [item for item in flattened.get("required") or [] if isinstance(item, str)]
        drop_required: set[str] = set()
        next_properties: dict[str, Any] = {}
        for key, spec in properties.items():
            if not isinstance(spec, dict):
                next_properties[key] = flatten_combinators(spec)
                continue
            core, nullable = split_null_union(spec)
            next_properties[key] = flatten_combinators(core)
            if nullable:
                drop_required.add(key)
        flattened["properties"] = next_properties
        if "required" in flattened:
            flattened["required"] = [item for item in required if item not in drop_required]

    for child_key in ("items", "additionalProperties", "propertyNames"):
        child = flattened.get(child_key)
        if isinstance(child, dict):
            flattened[child_key] = flatten_combinators(child)

    # DigitalOcean rejects enum together with a nullable type array (HTTP 400),
    # despite accepting type arrays themselves. Keep nullability/required fields
    # in the model-facing hint; the unchanged host schema still enforces enum.
    if isinstance(flattened.get("type"), list) and "null" in flattened["type"]:
        flattened.pop("enum", None)

    if "properties" in flattened and "type" not in flattened:
        flattened["type"] = "object"
    return flattened


def prepare_model_schema(
    schema: Mapping[str, Any],
    *,
    dialect: SchemaDialect = TOOL_OBJECT_DIALECT,
) -> dict[str, Any]:
    """按供应商方言生成模型侧 schema 副本，保留原始宿主 schema 不变。

    依次展开引用、移除不支持的关键字、处理组合约束并补齐对象属性规则；
    返回值用于请求提示，不能替代宿主的完整输出校验。
    """

    prepared: dict[str, Any] = (
        inline_refs(schema) if dialect.inline_refs else copy.deepcopy(dict(schema))
    )
    drop_keys: set[str] = set()
    if dialect.strip_titles:
        drop_keys.add("title")
    if dialect.strip_conditionals:
        drop_keys |= CONDITIONAL_KEYS
    if not dialect.keep_validation_keywords:
        drop_keys |= VALIDATION_KEYWORDS
    if dialect.strip_descriptions:
        drop_keys |= DESCRIPTION_KEYS
    if dialect.strip_document_keys:
        drop_keys |= DOCUMENT_KEYS
    if drop_keys:
        prepared = cast("dict[str, Any]", _prune(prepared, drop_keys=frozenset(drop_keys)))
    if dialect.flatten_combinators:
        prepared = flatten_combinators(prepared)
    else:
        for key in ROOT_COMBINATORS:
            prepared.pop(key, None)
    forbid_extra_properties(prepared)
    return prepared


__all__ = [
    "COMBINATOR_KEYS",
    "CONDITIONAL_KEYS",
    "DIALECTS",
    "PERMISSIVE_DIALECT",
    "ROOT_COMBINATORS",
    "STRICT_SUBSET_DIALECT",
    "TOOL_OBJECT_DIALECT",
    "SchemaDialect",
    "VALIDATION_KEYWORDS",
    "flatten_combinators",
    "forbid_extra_properties",
    "inline_refs",
    "merge_schemas",
    "prepare_model_schema",
    "resolve_dialect",
    "split_null_union",
]
