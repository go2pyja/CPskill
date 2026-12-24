"""各结构化 LLM 阶段共用、依据 schema 处理的 JSON 解码器。

结构化输出接口有时会将 issues 等数组字段返回为 JSON 字符串，而非原生数组。
契约仍要求原生数组或对象；``normalize_containers`` 只解开本地完整 schema
明确要求为容器的字段，不处理普通文本或无类型约束的自由字段。

``json.loads`` 失败时，一种已知问题是中日韩文本字符串中的成对 ASCII 对话引号
未转义。这里只修复这一限定情况，不做通用 JSON 修复。

本地校验不能依赖这类补救。工具 schema 已要求原生对象和数组，
这里仅作为模型仍返回字符串容器时的最后一道解包措施。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import Any

from chain_parallelism.llm_gateway.schema_tools import merge_schemas, split_null_union

logger = logging.getLogger(__name__)

_MAX_DEPTH = 12
_CJK_RANGES = (
    (0x3000, 0x303F),
    (0x3040, 0x30FF),
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xF900, 0xFAFF),
    (0xFF00, 0xFFEF),
    (0x20000, 0x2CEAF),
)


def _is_cjk(char: str) -> bool:
    code = ord(char)
    return any(start <= code <= end for start, end in _CJK_RANGES)


def _quote_is_escaped(text: str, index: int) -> bool:
    slashes = 0
    cursor = index - 1
    while cursor >= 0 and text[cursor] == "\\":
        slashes += 1
        cursor -= 1
    return slashes % 2 == 1


def _quote_repair(text: str) -> tuple[str, list[int]]:
    """为值字符串中边界明确、成对出现的中日韩文本对话引号补充反斜杠。

    跟踪容器上下文：数组元素属于值，而对象中逗号后的键不是值。
    仅接受能够完整解析的修复结果；存在其他语法错误时，保留原始响应和诊断偏移。
    """
    try:
        json.loads(text)
        return text, []
    except json.JSONDecodeError:
        pass
    pieces: list[str] = []
    offsets: list[int] = []
    containers: list[str] = []
    in_string = False
    value_string = False
    string_start = -1
    previous = ""
    index = 0
    while index < len(text):
        char = text[index]
        if char == '"' and not _quote_is_escaped(text, index):
            if not in_string:
                in_string = True
                string_start = index
                value_string = previous == ":" or (
                    bool(containers) and containers[-1] == "[" and previous in ("[", ",")
                )
            elif (
                value_string
                and 0 < index < len(text) - 1
                and (index == string_start + 1 or _is_cjk(text[index - 1]))
                and _is_cjk(text[index + 1])
            ):
                end = index + 1
                while end < len(text) and text[end] != '"':
                    # 出现 JSON 结构用 ASCII 字符或转义时，候选引号配对存在歧义。
                    if text[end] in "{}[],:\\\r\n" or end - index > 512:
                        break
                    end += 1
                if end < len(text) - 1 and text[end] == '"' and _is_cjk(text[end - 1]):
                    following = text[end + 1]
                    closing_token = ",}" if containers and containers[-1] == "{" else ",]"
                    tail = end + 2
                    while tail < len(text) and text[tail].isspace():
                        tail += 1
                    closes_value = following == '"' and (
                        tail == len(text) or text[tail] in closing_token
                    )
                    if _is_cjk(following) or closes_value:
                        pieces.extend(('\\"', text[index + 1 : end], '\\"'))
                        offsets.extend((index, end))
                        index = end + 1
                        continue
                in_string = False
            else:
                in_string = False
        elif not in_string:
            if char in "{[":
                containers.append(char)
            elif char in "}]":
                if not containers or containers.pop() != {"}": "{", "]": "["}[char]:
                    return text, []
        pieces.append(char)
        if not char.isspace():
            previous = char
        index += 1
    if not offsets:
        return text, []
    candidate = "".join(pieces)
    try:
        json.loads(candidate)
    except json.JSONDecodeError:
        return text, []
    return candidate, offsets


def repair_cjk_adjacent_quotes(text: str) -> str:
    """修复对象值及数组字符串元素中成对出现的中日韩文本对话引号。

    覆盖位于值开头或结尾的对话引号。不改动合法 JSON、键、纯 ASCII 引文、
    逗号、括号或正文内容。若修复后仍无法完整解析，返回原文而非部分修复的草稿。
    调用方仍须执行完整 schema 与业务校验。
    """
    return _quote_repair(text)[0]


def loads_json(
    text: str,
    *,
    repairs: list[dict[str, Any]] | None = None,
    path: str = "",
    scope: str = "response_text",
) -> Any:
    """解析 JSON，并尝试范围受限的引号修复；可选记录原文位置审计信息。"""

    try:
        return json.loads(text)
    except json.JSONDecodeError as original:
        repaired, offsets = _quote_repair(text)
        if repaired == text:
            raise
        try:
            parsed = json.loads(repaired)
        except json.JSONDecodeError:
            # 错误反馈必须定位原文，而不是失败的修复稿。
            raise original from None
        if repairs is not None:
            repairs.append(
                {
                    "kind": "escape_cjk_quotes",
                    "path": path,
                    "scope": scope,
                    "offsets": offsets,
                    "offset_base": 0,
                    "offset_unit": "unicode_character",
                }
            )
        logger.warning("escaped %s quotation marks in JSON value strings", len(offsets))
        return parsed


def _walk_schema(schema: Mapping[str, Any]) -> dict[str, Any]:
    node, _nullable = split_null_union(schema)
    # 不猜测真正联合类型的分支，尤其是 string | object。
    if "anyOf" in node or "oneOf" in node:
        return {}
    for part in node.pop("allOf", []):
        if isinstance(part, dict):
            node = merge_schemas(_walk_schema(part), node)
    return node


def normalize_containers(
    value: Any,
    schema: Mapping[str, Any],
    *,
    depth: int = 0,
    repairs: list[dict[str, Any]] | None = None,
    path: str = "",
) -> tuple[Any, int]:
    """仅解码已展开引用的本地 schema 明确要求为容器的字段。

    自由字段（``{}``）和明确声明的字符串不会被当作 JSON 解释。
    存在歧义的联合类型交由校验器和模型纠错处理。返回副本及容器转换数量。
    """
    if depth > _MAX_DEPTH:
        return value, 0
    node = _walk_schema(schema)
    kind = node.get("type")
    if isinstance(kind, list):
        kinds = [item for item in kind if item != "null"]
        kind = kinds[0] if len(kinds) == 1 else None
    count = 0
    if isinstance(value, str) and kind in ("array", "object"):
        local_repairs: list[dict[str, Any]] = []
        try:
            parsed = loads_json(value, repairs=local_repairs, path=path, scope="field_value")
        except json.JSONDecodeError:
            return value, 0
        if not isinstance(parsed, list if kind == "array" else dict):
            return value, 0
        if repairs is not None:
            repairs.extend(local_repairs)
        value, count = parsed, 1
    if isinstance(value, dict):
        properties = node.get("properties", {})
        additional = node.get("additionalProperties", {})
        result = {}
        for key, item in value.items():
            spec = properties.get(key, additional)
            result[key], converted = normalize_containers(
                item,
                spec if isinstance(spec, dict) else {},
                depth=depth + 1,
                repairs=repairs,
                path=path + "/" + str(key).replace("~", "~0").replace("/", "~1"),
            )
            count += converted
        return result, count
    if isinstance(value, list):
        spec = node.get("items", {})
        result_list = []
        for index, item in enumerate(value):
            decoded, converted = normalize_containers(
                item,
                spec if isinstance(spec, dict) else {},
                depth=depth + 1,
                repairs=repairs,
                path=f"{path}/{index}",
            )
            result_list.append(decoded)
            count += converted
        return result_list, count
    return value, count


def unwrap_embedded_json(value: Any, *, depth: int = 0) -> tuple[Any, int]:
    """解析 JSON 对象／数组字符串，返回 ``(decoded, unwrap_count)``。"""

    if depth > _MAX_DEPTH:
        return value, 0
    if isinstance(value, dict):
        total = 0
        decoded: dict[str, Any] = {}
        for key, item in value.items():
            inner, count = unwrap_embedded_json(item, depth=depth + 1)
            decoded[key] = inner
            total += count
        return decoded, total
    if isinstance(value, list):
        total = 0
        decoded_list: list[Any] = []
        for item in value:
            inner, count = unwrap_embedded_json(item, depth=depth + 1)
            decoded_list.append(inner)
            total += count
        return decoded_list, total
    if not isinstance(value, str):
        return value, 0
    text = value.strip()
    if len(text) < 2 or text[0] not in "{[":
        return value, 0
    try:
        parsed = loads_json(text)
    except json.JSONDecodeError:
        return value, 0
    if isinstance(parsed, (dict, list)):
        inner, count = unwrap_embedded_json(parsed, depth=depth + 1)
        return inner, count + 1
    return value, 0


def decode_embedded_json(value: Any, *, depth: int = 0) -> Any:
    """原地解析 JSON 对象／数组字符串并返回 ``value``。"""

    decoded, _count = unwrap_embedded_json(value, depth=depth)
    return decoded


__all__ = [
    "decode_embedded_json",
    "loads_json",
    "normalize_containers",
    "repair_cjk_adjacent_quotes",
    "unwrap_embedded_json",
]
