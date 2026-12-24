"""Shared CLI/Runtime handling of checkpointed task requests and responses."""

from __future__ import annotations

from typing import Any

from langgraph.types import Command

from chain_parallelism.creative.episode_dialog import ARTIFACTS as EPISODE_ARTIFACTS
from chain_parallelism.creative.episode_v2_workflow import ARTIFACTS as EPISODE_V2_ARTIFACTS
from chain_parallelism.orchestration.clarification import ClarificationReply
from chain_parallelism.orchestration.review_contract import (
    ReviewReply,
    dialog_view,
    validate_resume_reply,
)
from chain_parallelism.request import ProducerRequest, ResumeRequest, restore_request
from chain_parallelism.workflow import WORKFLOW_VERSION


def pending_interrupts(snapshot: Any) -> list[Any]:
    """按节点任务顺序收集快照中的未完成中断，返回 LangGraph 中断对象列表。"""
    return [item for task in snapshot.tasks for item in task.interrupts]


async def resume_request_for_thread(
    graph: Any,
    thread_id: str,
    reply: ClarificationReply | ReviewReply,
) -> ResumeRequest:
    """读取指定线程唯一待回答的问题，并绑定原任务与中断编号生成恢复请求。

    不修改检查点；没有问题或同时存在多个问题时拒绝构造请求。
    """

    snapshot = await graph.aget_state({"configurable": {"thread_id": thread_id}})
    pending = pending_interrupts(snapshot)
    if len(pending) != 1:
        raise ValueError("thread has no single pending clarification to resume")
    return ResumeRequest(
        task_id=snapshot.values["request"]["task_id"],
        interrupt_id=pending[0].id,
        resume=reply,
    )


async def prepare_invocation(
    graph: Any,
    request: ProducerRequest | ResumeRequest,
    thread_id: str,
) -> tuple[ProducerRequest, dict[str, Any] | Command]:
    """校验新建或恢复请求，返回原任务请求及可直接传给图的输入。

    新建时要求线程为空，初始化原文、空产物、空观察和澄清计数。
    恢复时核对流程版本、任务归属、中断编号及允许的回答动作，
    返回只更新请求并投递回答的 Command，继续使用检查点中已有状态。
    """

    snapshot = await graph.aget_state({"configurable": {"thread_id": thread_id}})
    if isinstance(request, ProducerRequest):
        if snapshot.values:
            raise ValueError(
                "thread already exists; resume its pending question or use a new thread_id"
            )
        return request, {
            "request": request.model_dump(exclude={"records"}),
            "records": request.records,
            "artifacts": {},
            "observations": [],
            "clarification_round": 0,
            "story_delegated": False,
        }

    saved = snapshot.values.get("request") if snapshot.values else None
    if saved and saved.get("workflow_version") != WORKFLOW_VERSION:
        raise ValueError("旧流程检查点不能按新契约恢复，请新建任务；历史产物不受影响。")
    if not saved or saved.get("task_id") != request.task_id:
        raise ValueError("no matching producer task in this thread")
    # Removed nodes are absent from snapshot.tasks; the old join artifact still
    # identifies a checkpoint parked at ask_media without inspecting saver internals.
    if (
        snapshot.values.get("last_status") == "blocked"
        and snapshot.values.get("artifacts", {}).get("media_pending", {}).get("items")
    ):
        raise ValueError("素材与视频提示词追问已移除，请新建任务；旧任务产物仍可查看。")
    pending = {item.id: item.value for item in pending_interrupts(snapshot)}
    question = pending.get(request.interrupt_id)
    if question is None:
        raise ValueError("interrupt_id is stale or the task is no longer awaiting input")
    if question.get("kind") == "media_clarification":
        raise ValueError("素材与视频提示词追问已移除，请新建任务；旧任务产物仍可查看。")
    validate_resume_reply(question, request.resume)
    original = restore_request(saved, records=snapshot.values["records"])
    return original, Command(resume={request.interrupt_id: request.resume.model_dump()}, update={"request": original.model_dump(exclude={"records"})})


def task_output(result: dict[str, Any]) -> dict[str, Any]:
    """把图最终状态整理成宿主响应，保留产物索引、可展示产物和澄清信息。

    有中断时输出 awaiting_input；阻塞、取消或部分完成沿用对应状态。
    其余结果视为 completed，但没有任何产物时拒绝报告完成。
    """

    artifacts = result.get("artifacts") or {}
    pending = result.get("__interrupt__") or ()
    last_status = result.get("last_status")
    status = (
        "awaiting_input"
        if pending
        else (last_status if last_status in {"blocked", "cancelled", "partial"} else "completed")
    )
    if not artifacts and status == "completed":
        raise RuntimeError("producer graph returned no artifacts")
    question = pending[0].value if pending else {}
    media_error = question.get("media_error") if question.get("retry") else None
    return {
        "stage": "pipeline" if "bible" in artifacts or "story_spec" in artifacts else "producer",
        "status": status,
        "effective_stop_after": result.get("request", {}).get("production", {}).get("stop_after", "producer"),
        "effective_manager_max_turns": result.get("request", {}).get("production", {}).get("manager_max_turns"),
        "last_status": last_status,
        "last_task": result.get("last_task"),
        "last_issues": result.get("last_issues") or [],
        "clarification": {"interrupt_id": pending[0].id, **pending[0].value} if pending else None,
        **({"media_error": media_error} if media_error else {}),
        **({"dialog": dialog_view(result["dialog"])} if result.get("dialog") else {}),
        "artifacts": {
            name: item.get("artifact_id", name) if isinstance(item, dict) else name
            for name, item in artifacts.items()
            if name in EPISODE_ARTIFACTS or not name.startswith(("image_", "failure_", "video_shot_", "plot_chapter_"))
        },
        "intake": artifacts.get("intake"),
        "brief": artifacts.get("brief"),
        "direction": artifacts.get("direction"),
        "uploaded_references": result.get("request", {}).get("reference_images", []),
        **{
            name: artifacts[name]
            for name in (
                "story_spec", "asset_specs", "shot_plan", "storyboard_seal", "render_manifest", "subtitles",
                *EPISODE_ARTIFACTS, *EPISODE_V2_ARTIFACTS,
                "characters",
                "reference_analysis", "reference_bindings", "reference_resolutions",
                "locations",
                "props",
                "bible",
                "media_prompts",
                "appearances",
                "video_prompts",
                "media_decisions",
                "media_worker",
                "outline",
                "resource_registry",
                "script",
                "segment_plan",
                "continuity",
                "storyboard",
                "plot",
                "video_worker",
                "video_concat",
            )
            if name in artifacts
        },
        **{
            name: value
            for name, value in artifacts.items()
            if name.endswith(("_input", "_selection", "_audit"))
        },
    }
