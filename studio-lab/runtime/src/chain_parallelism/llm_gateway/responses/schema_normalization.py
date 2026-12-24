"""Responses 严格输出的传输层 schema 适配；不改写宿主数据契约。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any


def strict_response_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """要求模型显式返回全部属性，保留可空类型及业务约束。

    Pydantic 的默认字段在 JSON Schema 中通常不是必填，但 Responses 的
    strict 输出要求每个对象的全部属性都列入 required。默认值只用于宿主，
    不发送给模型；已有 anyOf/null、长度、范围等约束仍原样保留。
    """
    result = deepcopy(schema)

    def visit(node: Any) -> None:
        """仅遍历 schema 位置，避免把名为 default 的业务属性当成关键字删除。"""
        if not isinstance(node, dict):
            return
        node.pop("default", None)
        properties = node.get("properties")
        node_type = node.get("type")
        object_type = node_type == "object" or (
            isinstance(node_type, list) and "object" in node_type
        )
        if object_type or isinstance(properties, dict):
            # 自由键字典不能通过关掉 additionalProperties 假装兼容，否则会丢数据。
            if "additionalProperties" in node and node["additionalProperties"] is not False:
                raise ValueError(
                    "strict Responses schema cannot preserve free-form additionalProperties"
                )
            names = list(properties) if isinstance(properties, dict) else []
            if set(node.get("required", [])) - set(names):
                raise ValueError("strict Responses schema has required names outside properties")
            node["required"] = names
            node["additionalProperties"] = False

        # 映射的键是业务字段名或引用名，必须保留；递归只处理映射里的 schema。
        for keyword in ("properties", "$defs", "definitions", "patternProperties"):
            children = node.get(keyword)
            if isinstance(children, dict):
                for child in children.values():
                    visit(child)
        for keyword in (
            "items", "additionalItems", "contains", "propertyNames", "not", "if", "then", "else",
        ):
            child = node.get(keyword)
            if isinstance(child, list):
                for item in child:
                    visit(item)
            else:
                visit(child)
        for keyword in ("anyOf", "oneOf", "allOf", "prefixItems"):
            children = node.get(keyword)
            if isinstance(children, list):
                for child in children:
                    visit(child)

    visit(result)
    return result
