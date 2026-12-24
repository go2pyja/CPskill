"""按需读取章节产物；只做内存投影，不调用模型、存储或媒体服务。"""

from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from chain_parallelism.creative.artifact_views import artifact_views
from chain_parallelism.creative.episode_contracts import VideoGroup

MAX_READ_CHARS = 24_000
MANAGER_READ_CHARS = 48_000
ArtifactName = Literal[
    "", "story_spec", "story_emotion_curve", "asset_specs", "shot_plan", "storyboard_seal",
    "images", "videos", "subtitles", "delivery",
    "director_storyboard", "director_shots", "video_groups", "image_seal", "image_bindings", "video_plan", "video_seal",
    "director_estimate", "layout_specs", "layout_images", "director_draft", "asset_variants",
    "variant_images", "prompt_pairs", "first_frames", "portrait_evidence",
]


class ArtifactReadError(ValueError):
    """可由模型调整对象、字段、版本或分页参数后重新读取的错误。"""


class ReadArtifact(BaseModel):
    """一个读取工具覆盖目录、对象与局部内容；不接受任意状态路径。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    result_limit: ClassVar[int] = MAX_READ_CHARS

    view: Literal["catalog", "content"] = "content"
    name: ArtifactName = ""
    item_id: str = Field(default="", max_length=128)
    fields: list[str] = Field(default_factory=list, max_length=16)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)
    revision: str = ""
    text_offset: int = Field(default=0, ge=0)
    text_length: int | None = Field(default=None, ge=1, le=MAX_READ_CHARS)
    text_path: list[str | int] = Field(default_factory=list, max_length=8)

    @field_validator("text_path")
    @classmethod
    def safe_text_path(cls, value: list[str | int]) -> list[str | int]:
        """路径只有普通业务键和非负数组下标，不解释表达式或读取 Python 属性。"""
        for part in value:
            if type(part) is int and part >= 0:
                continue
            if isinstance(part, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,127}", part):
                continue
            raise ValueError("text_path requires nonnegative indices or plain business field names")
        return value


class ManagerReadArtifact(ReadArtifact):
    """制作 Manager 采用更大的结果窗口；对话图继续使用 ReadArtifact。"""

    result_limit: ClassVar[int] = MANAGER_READ_CHARS
    text_length: int | None = Field(default=None, ge=1, le=MANAGER_READ_CHARS)


def _json(value: Any, *, canonical: bool = False) -> str:
    """大小按完整工具 JSON 计算；摘要使用与字典插入顺序无关的表示。"""
    try:
        options = {"sort_keys": True, "separators": (",", ":")} if canonical else {}
        return json.dumps(value, ensure_ascii=False, allow_nan=False, **options)
    except (TypeError, ValueError) as exc:
        raise ArtifactReadError("artifact_invalid: The artifact is not valid JSON data.") from exc


def _revision(value: Any) -> str:
    """对完整规范化对象取摘要，不能仅用 schema_version 或返回字段判断版本。"""
    return hashlib.sha256(_json(value, canonical=True).encode("utf-8")).hexdigest()


def _check_revision(query: ReadArtifact, value: Any) -> str:
    revision = _revision(value)
    if (query.offset > 0 or query.text_offset > 0) and not query.revision:
        raise ArtifactReadError(
            "revision_required: Supply the previous page's revision before reading another page."
        )
    if query.revision and query.revision != revision:
        raise ArtifactReadError(
            "revision_conflict: The artifact changed; read again from offset 0 without revision."
        )
    return revision


def _business_version(name: str, value: Any) -> int | None:
    # 字幕 version、封版 schema_version 是格式版本，不能充当用户可修改的业务版本。
    version = value.get("version") if isinstance(value, dict) else None
    writable = {"story_spec", "asset_specs", "shot_plan", "director_storyboard", "video_groups", "video_plan",
                "director_estimate", "layout_specs", "director_draft", "prompt_pairs"}
    return version if name in writable and type(version) is int else None


def _envelope(query: ReadArtifact, revision: str, fields: list[str], data: Any) -> dict:
    return {
        "status": "ok", "name": query.name, "item_id": query.item_id,
        "revision": revision, "fields": fields, "data": deepcopy(data), "complete": True,
    }


def _bounded(result: dict, limit: int) -> dict:
    if len(_json(result)) > limit:
        raise ArtifactReadError(
            f"result_too_large: The complete JSON exceeds {limit} characters. "
            "Select fewer fields, page one array with offset/limit, or read one string "
            "with text_offset/text_length (use text_path for a nested string); "
            "text_length must leave room for the JSON envelope."
        )
    return result


def _counts(views: dict) -> dict:
    """目录只由当前值计算，不保留另一份索引或逐对象名字列表。"""
    return {
        name: {
            "count": len(value) if collection and value is not None else int(value is not None),
            "available": value is not None and (not collection or len(value) > 0),
            "collection": collection,
        }
        for name, (value, _fields, collection) in views.items()
    }


def catalog_for_context(state: dict, *, extra_views=None) -> dict:
    """给 Manager 的固定类目入口；不复制正文，也不枚举所有资产名字。"""
    return _counts({**artifact_views(state), **(extra_views or {})})


def _directory_item(name: str, item_id: str, value: Any) -> dict:
    """目录元数据有固定长度；完整名称和正文仍可通过对象读取获得。"""
    item = {"item_id": item_id, "revision": _revision(value)}
    if isinstance(value, dict):
        for field in ("name", "title", "kind", "status"):
            text = value.get(field)
            if isinstance(text, str) and text:
                item[field] = text if len(text) <= 100 else text[:99] + "…"
        version = _business_version(name, value)
        if version is not None:
            item["version"] = version
    return item


def _directory_order(entry: tuple[str, Any]) -> tuple:
    """分镜优先按业务 index，其余稳定 ID 按数字后缀排序，避免 10 排在 2 前。"""
    item_id, value = entry
    index = value.get("index") if isinstance(value, dict) else None
    if type(index) is int:
        return (0, index, "", 0, item_id)
    prefix, separator, suffix = item_id.rpartition("_")
    if separator and suffix.isascii() and suffix.isdigit():
        return (1, 0, prefix, int(suffix), item_id)
    return (1, 0, item_id, 0, item_id)


def _directory(query: ReadArtifact, value: Any, allowed: tuple[str, ...], collection: bool) -> dict:
    if query.item_id:
        raise ArtifactReadError("catalog_item_id: Read an item with view='content', not 'catalog'.")
    if query.fields:
        raise ArtifactReadError(
            "catalog_fields: A directory returns metadata only; read an object with view='content' "
            "and, for a collection, supply item_id before selecting fields."
        )
    if query.text_length is not None or query.text_offset or query.text_path:
        raise ArtifactReadError("catalog_text_window: Text windows require a single string field.")
    revision = _check_revision(query, value)
    if collection:
        if value is not None and not isinstance(value, dict):
            raise ArtifactReadError("artifact_invalid: A collection must be keyed by stable item IDs.")
        entries = sorted((value or {}).items(), key=_directory_order)
    else:
        entries = [("", value)] if value is not None else []
    total = len(entries)
    if query.offset > total:
        raise ArtifactReadError("offset_out_of_range: The directory offset exceeds its total.")
    limit = query.limit
    while True:
        chosen = entries[query.offset:query.offset + limit]
        rows = [_directory_item(query.name, item_id, item) for item_id, item in chosen]
        result = _envelope(query, revision, list(allowed), rows)
        next_offset = query.offset + len(rows) if query.offset + len(rows) < total else None
        result["page"] = {
            "offset": query.offset, "limit": limit, "total": total, "next_offset": next_offset,
        }
        result["complete"] = next_offset is None
        if len(_json(result)) <= query.result_limit:
            return result
        # 目录可以缩小本页，但必须给出真实下一页位置，不能漏掉被缩减的条目。
        if len(rows) <= 1:
            return _bounded(result, query.result_limit)
        limit = max(1, len(rows) // 2)


def _text_leaf(value: Any, path: list[str | int]) -> str:
    """仅在已白名单投影的一个字段内逐级索引，定位可以无损分窗的字符串。"""
    for part in path:
        if type(part) is int and isinstance(value, list) and 0 <= part < len(value):
            value = value[part]
        elif isinstance(part, str) and isinstance(value, dict) and part in value:
            value = value[part]
        else:
            raise ArtifactReadError(
                "text_path_not_found: Use existing object keys and in-range array indices "
                "inside the selected field."
            )
    if not isinstance(value, str):
        raise ArtifactReadError("text_field_required: text_path must end at a string value.")
    return value


def read_artifact(state: dict, query: ReadArtifact, *, extra_views=None) -> dict:
    """读取调用时的工作状态，返回独立 JSON 数据，调用方不可借返回值修改 state。

    读取不到的对象明确报错；集合未指定 item_id 时只返回目录。正文和数组的
    后续分页绑定完整对象摘要；模型可以在下一轮依据读到的业务 version 保存修改。
    """
    if not isinstance(query, ReadArtifact):
        raise TypeError("query must be a validated ReadArtifact")
    views = {**artifact_views(state), **(extra_views or {})}
    if len(set(query.fields)) != len(query.fields):
        raise ArtifactReadError("duplicate_fields: Select each field only once.")
    if not query.name:
        if query.view != "catalog":
            raise ArtifactReadError("artifact_name_required: Read view='catalog' to find a name first.")
        if (query.item_id or query.fields or query.offset or query.text_offset
                or query.text_length is not None or query.text_path):
            raise ArtifactReadError("catalog_parameters: The category catalog has no field or page selectors.")
        data = _counts(views)
        return _bounded(_envelope(query, _check_revision(query, data), [], data), query.result_limit)
    if query.name not in views:
        raise ArtifactReadError("artifact_not_found: This collection is not part of the current workflow.")
    value, allowed, collection = views[query.name]
    if query.name == "video_groups" and query.item_id and query.view == "content":
        # 一组分段共享一个乐观锁；模型仍可按段号只读自己要改的那一组。
        catalog = value or {}
        value = {row["segment_id"]: {**row, "version": catalog["version"]}
                 for row in catalog.get("groups", []) if "segment_id" in row and "version" in catalog}
        allowed, collection = (*VideoGroup.model_fields, "version"), True
    if query.view == "catalog" or (collection and not query.item_id):
        return _directory(query, value, allowed, collection)
    if collection:
        value = value.get(query.item_id) if isinstance(value, dict) else None
    elif query.item_id:
        raise ArtifactReadError("unexpected_item_id: This artifact is a single object; omit item_id.")
    if value is None:
        raise ArtifactReadError("artifact_not_found: Read the catalog and use an existing name and item_id.")
    if not isinstance(value, dict):
        raise ArtifactReadError("artifact_invalid: A readable artifact must be an object.")
    revision = _check_revision(query, value)
    selected = query.fields or [field for field in allowed if field in value]
    unknown = [field for field in selected if field not in allowed]
    if unknown:
        raise ArtifactReadError(
            "unknown_field: Use only the top-level fields listed by this artifact's catalog."
        )
    if any(field not in value for field in selected):
        raise ArtifactReadError("field_not_available: The selected field is not present in this artifact.")
    data = {field: deepcopy(value[field]) for field in selected}
    result = _envelope(query, revision, list(selected), data)
    version = _business_version(query.name, value)
    if version is not None:
        result["version"] = version

    if query.text_length is not None:
        if len(selected) != 1 or query.offset:
            raise ArtifactReadError(
                "text_field_required: Select exactly one field, optionally locate a string "
                "with text_path, and omit offset."
            )
        field = selected[0]
        text = _text_leaf(data[field], query.text_path)
        if query.text_offset > len(text):
            raise ArtifactReadError("offset_out_of_range: text_offset exceeds total_chars.")
        window = text[query.text_offset:query.text_offset + query.text_length]
        result["data"][field] = window
        next_offset = query.text_offset + len(window) if query.text_offset + len(window) < len(text) else None
        result["text_page"] = {
            "field": field, "path": [field, *query.text_path],
            "offset": query.text_offset, "length": len(window),
            "total_chars": len(text), "next_offset": next_offset,
        }
        result["complete"] = next_offset is None
    else:
        if query.text_offset or query.text_path:
            raise ArtifactReadError("text_length_required: text_offset/text_path require text_length.")
        arrays = [field for field in selected if isinstance(data[field], list)]
        # 默认整对象读取不暗中分页；显式选择一个数组后才按条目分页。
        if query.fields and len(arrays) == 1:
            field = arrays[0]
            items = data[field]
            if query.offset > len(items):
                raise ArtifactReadError("offset_out_of_range: The array offset exceeds its total.")
            window = items[query.offset:query.offset + query.limit]
            result["data"][field] = window
            next_offset = query.offset + len(window) if query.offset + len(window) < len(items) else None
            result["page"] = {
                "field": field, "offset": query.offset, "limit": query.limit,
                "total": len(items), "next_offset": next_offset,
            }
            result["complete"] = next_offset is None
        elif query.offset:
            raise ArtifactReadError("array_field_required: Select one array field before paging with offset.")
    return _bounded(result, query.result_limit)
