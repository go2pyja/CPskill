"""Checkpointed state shared by IFC and media execution."""

from __future__ import annotations

from typing import Annotated, Any, TypedDict


def merge_artifacts(
    left: dict[str, dict[str, Any]] | None,
    right: dict[str, dict[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    """合并产物或阶段记录索引的状态增量；同名项由右侧替换，不修改传入字典。"""

    merged = dict(left or {})
    merged.update(right or {})
    return merged


class TaskState(TypedDict, total=False):
    # JSON data survives interrupts; live clients/reporters stay in TaskContext.
    request: dict[str, Any]
    records: dict[str, dict[str, Any]]
    observations: list[dict[str, Any]]
    clarification_round: int
    portrait_intake_questions: dict[str, dict[str, str]]
    story_delegated: bool
    creative_messages: list[Any]
    creative_role: str
    creative_role_contexts: dict[str, dict]
    creative_known_record_ids: list[str]
    creative_seen_layouts: dict[str, str]
    creative_photography_candidates: dict[str, Any]
    creative_references: dict[str, dict]
    creative_loaded: list[str]
    creative_retrieval_calls: int
    creative_retrieved_chars: int
    creative_turns: int
    creative_answer_round: int
    creative_question: bool
    # 一个章节的一份审阅状态整体替换，避免旧确认/基线与新轮次合并。
    dialog: dict[str, Any]
    creative_dialog_turn: int
    artifacts: Annotated[dict[str, Any], merge_artifacts]
    stage_record_refs: Annotated[dict[str, str], merge_artifacts]
    last_status: str
    last_task: str
    last_issues: list[dict[str, Any]]


__all__ = ["TaskState", "merge_artifacts"]
