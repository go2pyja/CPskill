"""同一章节的聊天使用独立的模型计量，只读取制作图的已保存状态。"""

from __future__ import annotations

import logging
from functools import partial
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from chain_parallelism.llm_gateway.factory import build_step_models
from chain_parallelism.memory.dialog import SessionContext
from chain_parallelism.observability.model_calls import recorder_from_settings
from chain_parallelism.observability.profiles import resolve_profile
from chain_parallelism.observability.records import PriceBook
from chain_parallelism.observability.reporter import RunReporter
from chain_parallelism.observability.sinks import CompositeSink, S3Sink, StdoutSink
from chain_parallelism.orchestration.chapter_status import (
    progress_query,
    progress_text,
    receipt_index,
    video_error_text,
    video_label,
)
from chain_parallelism.orchestration.clarification import question_issues
from chain_parallelism.orchestration.invocation import pending_interrupts
from chain_parallelism.orchestration.notification_contract import current_failure
from chain_parallelism.orchestration.review_contract import ReviewReply, validate_resume_reply
from chain_parallelism.portrait_contract import DraftPortrait
from chain_parallelism.production import production_params, validate_manager_model
from chain_parallelism.request import ProducerRequest, restore_request
from chain_parallelism.tasks.chat_recovery import FAILED_STATES, ChatRecovery, task_failure_context
from chain_parallelism.tasks.errors import SessionConflict, TaskNotFound
from chain_parallelism.web_search.context import web_search_context

logger = logging.getLogger(__name__)


class HistoryMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["user", "assistant"]
    text: str
    message_id: str | None = Field(default=None, min_length=1, max_length=200)


class ChapterChatRequest(BaseModel):
    """云端只接收对话文本和历史。制作快照和审阅中断由服务端读取。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text: str = Field(min_length=1, max_length=1_000_000)
    message_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$")
    history: list[HistoryMessage] = Field(default_factory=list)
    request: ProducerRequest | None = None
    expected_revision: str | None = Field(default=None, min_length=1, max_length=200)
    expected_interrupt_id: str | None = Field(default=None, min_length=1, max_length=200)
    session_memory: SessionContext | None = None
    draft_portraits: list[DraftPortrait] | None = None
    reads_used: int = Field(default=0, ge=0, le=4)
    searches_used: int = Field(default=0, ge=0, le=2)


def can_approve_review(question: dict) -> bool:
    """Whether chat can submit the same approval as the current review button."""
    if question.get("kind") != "chapter_review" or question.get("retry_needs_revision"):
        return False
    try:
        validate_resume_reply(question, ReviewReply(action="approve", revision=question.get("revision")))
    except ValueError:
        return False
    return True


def main_agent_model(service, request: ProducerRequest, *, settings=None, token_limit=None):
    """对话与通知共用本集冻结的模型及供应商，单次通知可独立降低调用预算。"""
    settings = settings or service.settings
    params = production_params(request.production, settings)["manager"]
    key = "manager"
    if request.dialog_manager is not None:
        params = request.dialog_manager.applied_to(params)
        key = "dialog_manager"
    if token_limit is not None:
        params = params.model_copy(update={"max_completion_tokens": min(token_limit, params.max_completion_tokens)})
    models = service.models if service.models is not None else build_step_models({key: params}, settings=settings)
    return models[key], params


async def current_videos(history, session_id, artifacts, since, target):
    """按需倒序查找最近回执。指定单段时，找到它或最新清单即可停止。"""
    events, before = [], None
    while since:
        page = await history.events(session_id, limit=64, before=before, reverse=True)
        for event in page:
            kind, key = event.get("type"), event.get("step")
            if event.get("time", "") < since or kind in {"started", "retry_requested", "continue_requested"}:
                break
            if kind == "artifact" and key in {"render_manifest", "video_worker"}:
                events.append(event)
                break
            if kind == "video_update":
                sid = event["video"]["segment_id"]
            elif kind == "artifact" and (key or "").startswith("video_segment_") and event.get("artifact") is None:
                sid = key.removeprefix("video_")
            else:
                continue
            if target in {"all", sid}:
                events.append(event)
                if target == sid:
                    break
        else:
            if len(page) == 64:
                before = page[-1]["id"]
                continue
        break
    return receipt_index(artifacts, reversed(events))


async def _chapter_progress(service, session_id, row, since, snapshot, query, questions, evidence):
    """让快捷进度、模型目录和单段工具使用同一轮证据，不能只更新展示给模型的一行摘要。"""
    artifacts = snapshot.get("artifacts") or {}
    running = row["status"] == "running"
    failure = None
    if evidence is not None:
        videos = evidence.videos
        failure = task_failure_context(row, (snapshot.get("dialog") or {}).get("phase"))
        if summary := evidence.retry_summary():
            failure["videos"] = summary
    elif running and query:
        videos = await current_videos(service.history, session_id, artifacts, since, query)
    else:
        videos = receipt_index(artifacts, [])

    status = progress_text(row, snapshot.get("dialog") or {}, videos, query or "all",
                           artifacts.get("video_groups"), questions=questions if query else [])
    if failure and failure["kind"] != "media":
        status += "\n" + failure["message"]
    if not (running or failure) or query:
        return status, None, failure

    async def read_status(sid):
        # 运行中可能有新事件；已停止的任务用本轮已校验版本的回执，不重扫整章。
        records = (await current_videos(service.history, session_id, artifacts, since, sid)
                   if running else videos)
        video = records.get(sid)
        if not video:
            return {"segment_id": sid, "status": "尚无可核实的视频回执" if failure else "尚无视频回执"}
        return {"segment_id": sid, "status": video_label(video, snapshot["request"].get("production") or {}),
                "submission_attempt": video.get("submission_attempt"), "error": video_error_text(video)}

    if running:
        status = "检查点记录如下；单段最新回执可用 read_segment_status 核实。\n" + status
    return status, read_status, failure


async def run_chapter_chat(service, text, history, *, session_id=None, request=None, expected_revision=None,
                           expected_interrupt_id=None, session_memory=None, reads_used=0, searches_used=0,
                           draft_portraits=None, recovery: ChatRecovery | None = None):
    from chain_parallelism.creative.artifact_images import ViewArtifactImage, view_artifact_image
    from chain_parallelism.creative.chapter_chat import run_chat_turn
    from chain_parallelism.creative.frame_review_archive import load_review_archive
    from chain_parallelism.orchestration.review_contract import available_image_revisions

    review = None
    media_error = None
    notice_id = None
    clarification = None
    questions = []
    running = False
    status_text = None
    recovery_options = {}
    read_status = None
    view_image = None
    load_frame_review = None
    frame_segments = ()
    image_revisions = {}
    query = progress_query(text)
    can_write_story = False
    can_approve = False
    if session_id is None:
        if expected_interrupt_id is not None:
            raise SessionConflict("本集当前没有这条待答问题。")
        if request is None or expected_revision is not None:
            raise SessionConflict("新章节需要创建参数，不能指定审阅版本。")
        snapshot = {}
        action = "start"
        if query:
            return {"text": "本章尚未创建制作任务。", "work": None, "review": None, "usage": {}, "model_calls": 0}
    else:
        if request is not None:
            raise SessionConflict("已有章节使用原任务的模型和配置。")
        row = await service.history.get(session_id)
        if row is None:
            raise TaskNotFound("章节对应的制作任务不存在。")
        if notice := getattr(service, "failure_notices", {}).get(session_id):
            row = {**row, "status": notice["status"], "result": notice["result"]}
        running = row["status"] == "running"
        saved = await service.graph.aget_state({"configurable": {"thread_id": session_id}})
        snapshot = saved.values or {}
        request_data = snapshot.get("request") or row["request"]
        if request_data.get("kind") == "single_step" or request_data.get("task_id") != row["task_id"]:
            raise SessionConflict("当前会话不是可对话的章节任务。")
        request = restore_request(request_data, records=snapshot.get("records") or row["request"]["records"])
        if not snapshot.get("request"):
            snapshot = {**snapshot, "request": request_data}
        pending = pending_interrupts(saved)
        can_revise = False
        if row["status"] == "awaiting_input" and len(pending) == 1:
            item = pending[0]
            if item.value.get("kind") == "chapter_review" and item.value.get("revision"):
                actions = item.value.get("actions", [])
                review = {"task_id": request.task_id, "interrupt_id": item.id, "revision": item.value["revision"]}
                can_approve = bool(expected_revision) and can_approve_review(item.value)
                can_revise = "revise" in actions
                can_write_story = "write_story" in actions
                if item.value.get("stage") == "frames" and "review_frames" in actions:
                    frame_segments = tuple(item.value.get("frame_segments") or ())
                if item.value.get("workflow") == "episode_v2":
                    image_revisions = available_image_revisions(
                        snapshot.get("artifacts") or {}, item.value.get("revision_targets") or {},
                    )
            elif item.value.get("kind") == "intake_clarification" and "answer" in item.value.get("actions", []):
                questions = [issue["question"] for issue in question_issues(item.value.get("issues") or [])]
                if questions:
                    clarification = {"task_id": request.task_id, "interrupt_id": item.id}
        if expected_interrupt_id is not None and (
            not clarification or expected_interrupt_id != clarification["interrupt_id"]
        ):
            raise SessionConflict("这条待答问题已处理或发生变化，请查看本集最新消息。")
        if expected_revision is not None and (not review or expected_revision != review["revision"]):
            raise SessionConflict("审阅版本已变化，请刷新章节后重新发送。")
        action = "revise" if can_revise and expected_revision else None
        evidence = None
        if row["status"] in FAILED_STATES:
            from chain_parallelism.tasks.video_evidence import video_evidence

            evidence = await video_evidence(service, session_id, row, saved)
            snapshot = evidence.snapshot
            row = {**row, "result": evidence.current_result(row.get("result") or {})}
        status_text, read_status, failure = await _chapter_progress(
            service, session_id, row, getattr(saved, "created_at", None), snapshot, query, questions, evidence,
        )
        if query:
            return {"text": status_text, "work": None, "review": review, "usage": {}, "model_calls": 0}

        if failure:
            recovery_options["failure_context"] = failure
            if recovery and not pending:
                recovery_options.update(check_task_recovery=recovery.check, retry_task=recovery.retry)
                if recovery.previous:
                    failure["previous_offer"] = recovery.previous.description
                    recovery_options["confirm_task_retry"] = partial(recovery.retry, confirm=True)

        media_error = current_failure(row, review)
        if media_error:
            notice_id = row["result"]["media_notice"]["message_id"]

        async def view_image(query: ViewArtifactImage) -> tuple[str, dict]:
            return await view_artifact_image(service.store, request.task_id, snapshot, query)

        load_frame_review = partial(load_review_archive, service.store, request.task_id)

    # CP 读取历史后任务可能已经推进。旧建议不能继续解释新版本的简短确认。
    history = [msg for msg in history if not (msg.get("message_id") or "").startswith("notice:")
               or (msg.get("role") == "assistant" and msg["message_id"] == notice_id)]
    # 闲聊只需 Manager。生产配置可能还启用了 ASR 或视频，这里不构造这些客户端。
    model, params = main_agent_model(service, request)
    validate_manager_model(model)
    # finish() 会结算计量任务。单独的 ID 避免闲聊结束时修改制作任务的状态。
    meter_id = f"chapter-chat-{uuid4().hex}"
    reporter = RunReporter(
        task_id=meter_id, stage="chapter_chat", store=service.store,
        profile=resolve_profile(request.report_profile or service.settings.log_report_profile),
        sink=CompositeSink(StdoutSink(), S3Sink(service.store, service.store.log_key("chapter_chat", meter_id))),
        price_book=PriceBook(service.settings.model_price_table),
        call_recorder=recorder_from_settings(service.settings, database=service._call_database, owner=getattr(service, "owner", None)),
    )
    error = None
    try:
        # 草稿使用当前表单，已开工的章节使用上面恢复的制作配置。
        async with web_search_context(request.production.enable_web_search and not running, service.settings) as search:
            result = await run_chat_turn(model=model, params=params, text=text, history=history,
                                         **recovery_options,
                                         **({"media_error": media_error} if media_error else {}),
                                         snapshot=snapshot, work_action=action, reporter=reporter, web_search=search,
                                         episode_start=request.production.review_workflow in ("episode_v1", "episode_v2"),
                                         can_write_story=can_write_story, can_approve=can_approve, status_text=status_text,
                                         pending_questions=questions, can_answer=expected_interrupt_id is not None,
                                         read_status=read_status, frame_segments=frame_segments, view_image=view_image,
                                         image_revisions=image_revisions, load_frame_review=load_frame_review,
                                         draft_portraits=draft_portraits if action == "start" else None,
                                         session_memory=session_memory, reads_used=reads_used, searches_used=searches_used)
        return {**result, "review": review, "meter_id": meter_id, **({"clarification": clarification} if clarification else {})}
    except BaseException as exc:
        error = exc
        raise
    finally:
        try:
            await reporter.finish(error=error)
        except Exception:
            logger.exception("章节聊天结束记录未保存 chat_id=%s", meter_id)
