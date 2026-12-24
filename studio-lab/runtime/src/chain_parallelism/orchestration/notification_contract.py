"""主 Agent 可以看到的制作失败信息。只从已分类的摘要选取字段。"""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field

_PRIVATE = re.compile(
    r"(?i)://|www\.|bearer\b|authorization|(?:password|token|credential|api[_-]?key)\s*[:=]"
    r"|data:[^\s,]*;base64,|\bbasic\s+[A-Za-z0-9+/]{12,}|sk-[A-Za-z0-9_-]{8,}"
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}|[a-z0-9_-]{40,}"
)
_MAX_ITEMS = 12


def contains_private_data(text: str) -> bool:
    return _PRIVATE.search(text) is not None


def _excerpt(value, limit):
    if not isinstance(value, str) or contains_private_data(value):
        return None
    return " ".join(value.split())[:limit] or None


class FailureReason(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    code: str = Field(pattern=r"^[a-z_]{1,64}$")
    message: str = Field(min_length=1, max_length=600)
    retryable: bool
    requires_revision: bool


class FailedItem(FailureReason):
    id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,79}$")
    name: str | None = None


class MediaFailureSummary(FailureReason):
    stage: str
    total: int = Field(ge=1)
    succeeded: int = Field(ge=0)
    failed: int = Field(ge=1)
    failed_items: list[FailedItem] = Field(min_length=1)


def failure_context(failure: dict) -> dict:
    """复用通知和后续对话的只读投影。原始提示词、供应商回执及链接不进入上下文。"""
    summary = MediaFailureSummary.model_validate(failure)
    if (summary.succeeded + summary.failed != summary.total
            or len(summary.failed_items) != summary.failed):
        raise ValueError("inconsistent media counts")
    items = summary.failed_items[:_MAX_ITEMS]
    if contains_private_data(summary.message) or any(contains_private_data(item.message) for item in items):
        raise ValueError("unsafe media summary")
    result = summary.model_dump(exclude={"failed_items"})
    result["failed_items"] = [item.model_dump() | {"name": _excerpt(item.name, 80)} for item in items]
    if summary.failed > len(items):
        result["omitted_count"] = summary.failed - len(items)
    return result


def notification_context(result: dict, language: str) -> dict:
    review = (result.get("clarification") or {}) if result["status"] == "awaiting_input" else {}
    failure = failure_context(review.get("media_error") or result["media_error"])
    story = result.get("story_spec") or {}
    characters = {row["name"]: row.get("biography") for row in story.get("characters") or []
                  if isinstance(row, dict) and isinstance(row.get("name"), str)}
    for item in failure["failed_items"]:
        if item["id"].startswith("character_"):
            spec = (result.get("asset_specs") or {}).get(item["id"]) or {}
            item["name"] = item["name"] or _excerpt(spec.get("name"), 80)
            if description := _excerpt(characters.get(item["name"]), 160):
                item["description"] = description
    actions = [a for a in review.get("actions") or [] if a in {"revise", "cancel", "deliver_selected"}
               or (a == "approve" and failure["retryable"])]
    return {
        "stage": failure["stage"], "language": _excerpt(language, 40) or "zh-Hans",
        "project": {"title": _excerpt(story.get("title"), 100),
                    "visual_style": _excerpt(story.get("visual_style"), 160)},
        "media_error": failure, "allowed_actions": actions,
    }


def current_failure(row: dict, review: dict | None) -> dict | None:
    """后续对话只采用实际待办同版的通知。运行中不复用上次失败的建议。"""
    result = row.get("result") or {}
    notice = result.get("media_notice")
    failure = result.get("media_error")
    if not isinstance(notice, dict) or not isinstance(failure, dict):
        return None
    if not notice.get("message_id") or failure.get("stage") != notice.get("stage"):
        return None
    if row["status"] == "awaiting_input":
        if not review or any(not review.get(k) or review[k] != notice.get(k) for k in ("interrupt_id", "revision")):
            return None
    elif row["status"] not in {"error", "failed"} or notice.get("interrupt_id") or notice.get("revision"):
        return None
    try:
        return failure_context(failure)
    except ValueError:
        # 不完整的历史摘要不能使整轮对话失败。
        return None
