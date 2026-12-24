"""把受信的任务失败记录和重试预检转换为主 Agent 能使用的有限信息。"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from time import monotonic

from chain_parallelism.orchestration.notification_contract import contains_private_data
from chain_parallelism.tasks.errors import SessionConflict

logger = logging.getLogger(__name__)
FAILED_STATES = frozenset({"error", "failed", "interrupted"})
_OFFER_TTL_SECONDS = 600


def task_failure_context(row: dict, phase: str | None) -> dict:
    """只映射可核实的错误分类。原始异常可能包含 SQL、签名链接或供应商请求。"""
    result = row.get("result") or {}
    error_type = result.get("error_type")
    context = {"stage": phase or row.get("current_stage"), "kind": "unknown"}
    if isinstance(error_type, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,39}", error_type):
        context["error_type"] = error_type
    if result.get("failure_kind") == "storage" or error_type == "StorageError":
        backend = result.get("storage_backend")
        operation = result.get("storage_operation")
        if backend not in ("postgres", "s3", "legacy"):
            backend = "storage"
        if not isinstance(operation, str) or not re.fullmatch(r"[a-z_]{1,48}", operation):
            operation = "unknown"
        detail = "保存阶段汇总结果" if operation == "finish_stage" else "读写任务数据"
        reason = "超时" if result.get("storage_reason") == "timeout" else "失败"
        return {**context, "kind": "storage", "backend": backend, "operation": operation,
                "message": f"{detail}{reason}（{backend} / {operation}）。已完成的分段以各自的回执为准。"}
    if result.get("resolved_video_failure"):
        return {**context, "kind": "late_receipt",
                "message": "任务停止时未完成的分段已收到成功回执，整章尚未恢复。"}
    if result.get("media_error"):
        return {**context, "kind": "media", "message": "媒体制作未全部完成，请核对本批次回执。"}
    error = str(result.get("error", "")).casefold()
    if "max_output_tokens" in error or "finish_reason=length" in error:
        return {**context, "kind": "output_limit", "message": "模型输出达到上限，当前步骤未完成。"}
    if error_type == "RateLimitError" or "rate limit" in error or "http 429" in error:
        return {**context, "kind": "rate_limit", "message": "服务触发限流，当前步骤未完成。"}
    if error_type in ("TimeoutError", "ReadTimeout", "ConnectTimeout", "APITimeoutError"):
        return {**context, "kind": "timeout", "message": "调用超时，远端是否完成需以回执为准。"}
    if row["status"] == "interrupted":
        return {**context, "kind": "interrupted", "message": "任务执行中断。"}
    return {**context, "message": "任务执行失败，暂无可核实的具体原因。"}


def _reason(value) -> str:
    text = " ".join(str(value).split())
    if not text or contains_private_data(text):
        return "无法安全展示原因，请核对最新任务记录。"
    return text[:240]


def video_retry_block(plan: dict) -> str | None:
    """非视频步骤没有分段清单。视频步骤缺失清单时，不能把空列表当作全部已完成。"""
    videos = plan.get("videos")
    if videos is None:
        return None
    if not any(videos.values()):
        return "暂时找不到当前版本的分段清单，无法确认重试范围。"
    if videos.get("unknown"):
        return "有分段的提交结果或版本尚未核实，不能自动重投。"
    return None


def _summary(plan: dict) -> dict:
    """仅给模型展示费用和阻断信息，重试令牌始终留在 Python 宿主。"""
    blocked = [_reason(item["reason"]) for item in plan.get("blocked", [])]
    videos = plan.get("videos") or {}
    if reason := video_retry_block(plan):
        blocked.append(reason)
    charges = []
    if segments := videos.get("resubmit"):
        numbers = "、".join(s.removeprefix("segment_") for s in segments)
        charges.append(f"重新生成第 {numbers} 段视频")
    if images := plan.get("images"):
        charges.append(f"额外提交 {len(images)} 张图片")
    model = plan.get("model") or {}
    if model.get("kind") in ("increase_output", "retry_model"):
        charges.append(_reason(model["reason"]).rstrip("。"))
    return {"can_retry": not blocked, "blocked": blocked[:8], "videos": videos,
            "reused_images": plan.get("reused_images", 0), "additional_requests": charges,
            "requires_confirmation": bool(charges)}


@dataclass(frozen=True)
class RetryOffer:
    """一份预览只供同一集的下一轮明确确认。进程切换或过期时重新展示。"""

    token: str
    turn_id: str | None
    expires_at: float
    description: str


class ChatRecovery:
    """每轮对话独立持有一次预检。提交时仍由原重试入口在锁内重新预检。"""

    def __init__(self, *, preview: Callable[[], Awaitable[dict]], submit: Callable[[str], Awaitable[None]],
                 previous: RetryOffer | None, turn_id: str | None):
        self._preview = preview
        self._submit = submit
        self._turn_id = turn_id
        self.previous = previous if (previous and previous.expires_at > monotonic()
                                     and (not turn_id or previous.turn_id != turn_id)) else None
        self.offer: RetryOffer | None = None
        self._plan: dict | None = None

    async def check(self) -> dict:
        """只读查询失败时禁止执行；不拿用户转述的历史预览作为授权。"""
        try:
            if self._plan is None:
                self._plan = await self._preview()
            return _summary(self._plan)
        except SessionConflict as exc:
            return {"can_retry": False, "blocked": [_reason(exc)]}
        except Exception as exc:
            logger.warning("章节恢复预检失败：%s", type(exc).__name__)
            return {"can_retry": False, "blocked": ["暂时无法核实恢复条件，请稍后再试。"]}

    async def retry(self, *, confirm: bool = False) -> str:
        summary = await self.check()
        if not summary["can_retry"]:
            return "未启动重试。" + " ".join(summary["blocked"])
        token = self._plan["retry_token"]
        # 普通“继续”从不替代额外付费确认。即便用户确认，计划变化也要重新展示。
        if confirm and not (self.previous and self.previous.expires_at > monotonic()
                            and self.previous.token == token):
            return "上次预览已变化或失效，未启动重试。请重新查看恢复方案。"
        if summary["requires_confirmation"] and not confirm:
            description = "。".join(summary["additional_requests"])
            self.offer = RetryOffer(token, self._turn_id, monotonic() + _OFFER_TTL_SECONDS, description)
            return f"尚未重试。{description}。本次恢复可能产生额外费用，是否确认重试？"
        try:
            await self._submit(token)
        except SessionConflict as exc:
            return "未重复提交。" + _reason(exc)
        except Exception as exc:
            logger.warning("章节恢复受理结果无法确认：%s", type(exc).__name__)
            return "暂时无法确认是否已受理，请先查询任务进度，避免重复提交。"
        videos = summary["videos"]
        parts = ["已受理，正在从原任务恢复。"]
        if reused := videos.get("reusable"):
            parts.append(f"将复用已归档的 {len(reused)} 段视频。")
        if pending := videos.get("pending"):
            parts.append(f"将核对 {len(pending)} 段已有提交的结果。")
        return "".join(parts)
