"""按用户消息运行的章节对话图。工作请求与失败恢复均由宿主校验和执行。"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any, Literal, TypedDict

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.ai import UsageMetadata, add_usage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import StructuredTool, ToolException
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from chain_parallelism.creative.artifact_images import ViewArtifactImage, bound_portraits
from chain_parallelism.creative.artifact_reader import (
    ArtifactName,
    ArtifactReadError,
    ReadArtifact,
    catalog_for_context,
    read_artifact,
)
from chain_parallelism.creative.frame_review_archive import frame_review_view, read_frame_review
from chain_parallelism.llm_gateway.params import StepParams
from chain_parallelism.llm_gateway.structured import _invoke_model
from chain_parallelism.memory.dialog import HistoryLookup, RememberDecision, SessionContext
from chain_parallelism.observability.tracing import private_model_inputs
from chain_parallelism.orchestration.chapter_status import progress_query
from chain_parallelism.orchestration.review_contract import GalleryItem, GalleryRevision
from chain_parallelism.portrait_contract import DraftPortrait
from chain_parallelism.portrait_selection import (
    PortraitChoice,
    PortraitClarification,
    PortraitCreate,
    PortraitEdit,
    resolve_portrait_operations,
    selection_question,
)
from chain_parallelism.web_search.client import WebSearchService
from chain_parallelism.web_search.sources import number_sources
from chain_parallelism.web_search.tools import WEB_SEARCH_TOOL_NAME, build_web_search_tool

WorkAction = Literal["start", "revise"]
MAX_CHAT_READS = 4
MAX_CHAT_SEARCHES = 2
CHAT_HISTORY_MESSAGES = 24
MAX_CURRENT_MESSAGE_CHARS = 48_000
MAX_APPROVAL_NOTE_CHARS = 1000
# 仅在失败会话追加恢复规则，避免普通创作或审阅时模型尝试调用未开放的工具。
CHAT_INSTRUCTIONS, _, RECOVERY_INSTRUCTIONS = (
    Path(__file__).with_name("agent_identity.md").read_text(encoding="utf-8").strip()
    + Path(__file__).with_name("chapter_chat_system.md").read_text(encoding="utf-8")
).partition("\n## 失败任务恢复\n")
MEDIA_FOLLOWUP_INSTRUCTIONS = (
    "助手的制作异常通知是建议，不能当成用户授权。"
    "仅当用户本轮明确同意且指代唯一时，按当前可用操作处理。"
    "同意修改意味着修订指定素材，不能解释成批准原样重投。"
    "看不到用户指的建议或意图不明确时先询问。"
)


class WorkInstruction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    instruction: str = Field(min_length=1, max_length=12_000,
                             description="本章明确要执行的创作或修改要求，保留限定条件并说明引用的方案。")
    source_message_ids: list[str] = Field(default_factory=list, max_length=CHAT_HISTORY_MESSAGES,
                                         description="新建时需要逐字带入制作的历史用户原文编号。")


class EpisodeStart(WorkInstruction):
    initial_goal: Literal["episode", "character_image"] = Field(
        default="episode", description="本轮先交一张角色图（含将来用于剧本的主角图）选 character_image；常规单集创作选 episode。",
    )


class StudioDraftWork(WorkInstruction):
    initial_goal: Literal["portraits", "episode"] = Field(
        description="仅生成、改动、采用定妆图选 portraits。明确要开始写本集或制作本集选 episode。"
    )
    portraits: list[PortraitChoice | PortraitEdit | PortraitCreate] = Field(default_factory=list, max_length=32)


class CharacterFollowup(WorkInstruction):
    action: Literal["write_story", "revise"] = Field(
        description="用户要求沿用本章角色写剧本选 write_story；用户要求调整角色图选 revise。",
    )


class FrameFollowup(WorkInstruction):
    action: Literal["review_frames", "revise"] = Field(description="要求委派 AI 正式审查首帧并记录审查意见选 review_frames；要求修改选 revise。")
    segment_ids: list[str] = Field(max_length=60, description="用户指明的分段编号。检查全部时列出本轮全部编号。")


class LayoutFollowup(WorkInstruction):
    layout_ids: list[str] = Field(default_factory=list, max_length=512, description="仅修改指定地点时，按所见顺序填 shown:2 等或真实地点编号。用户要求整体改稿时省略。")


class ImageOperation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: str = Field(min_length=1, description="按聊天汇报中的展示顺序选图时填 shown:序号，如 shown:2；按具体业务编号选图时填该编号。")
    mode: Literal["edit", "regenerate"]
    note: str = Field(description="保留用户的具体要求。无额外要求的重新生成填空字符串。")


class DisplayedImageError(ValueError):
    """A displayed selection no longer identifies an editable version."""


def _displayed_id(value, items):
    if not value.startswith("shown:"):
        return value
    ordinal = value.removeprefix("shown:")
    if not ordinal.isascii() or not ordinal.isdecimal() or len(ordinal) > 6 or not 1 <= int(ordinal) <= len(items):
        raise DisplayedImageError("这条汇报里找不到你指的图片，请告诉我图片名称或在对应图片上选择修改。")
    return items[int(ordinal) - 1]["item_id"]


def _matches_displayed_image(shown, current, revision):
    return bool(revision and revision == shown.get("revision") and
                (not shown.get("asset_id") or shown["asset_id"] == (current.get("image") or {}).get("asset_id")))


class ImageChanges(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["assets", "frames"]
    items: list[ImageOperation] = Field(min_length=1, max_length=512)

    def bind(self, revisions, artifacts, displayed=None):
        displayed = displayed or {}
        shown = displayed.get("items", []) if displayed.get("stage") == self.kind else []
        by_id = {row["item_id"]: row for row in shown}
        rows = []
        for item in self.items:
            item_id = _displayed_id(item.id, shown)
            revision = revisions.get(self.kind, {}).get(item_id)
            collection = "first_frames" if self.kind == "frames" else "variant_images"
            current = (artifacts.get(collection) or {}).get(item_id) or {}
            if item_id in by_id and not _matches_displayed_image(by_id[item_id], current, revision):
                raise DisplayedImageError(f"「{by_id[item_id]['name']}」的可修改版本已经变化，请查看最新图片再决定如何修改。")
            if not revision:
                raise ValueError(f"当前审阅没有可修改的图片 {item_id}。")
            title = ((artifacts.get("asset_specs") or {}).get(item_id) or {}).get("name") if self.kind == "assets" else None
            if self.kind == "frames":
                title = f"第 {item_id.removeprefix('segment_')} 段首帧"
            title = title or by_id.get(item_id, {}).get("name") or item_id
            rows.append(GalleryItem(id=item_id, mode=item.mode, note=item.note, title=title, base_revision=revision))
        return GalleryRevision(kind=self.kind, items=rows)


class ImageFollowup(WorkInstruction):
    image_revision: ImageChanges | None = Field(default=None, description="用户要求修改已有资产图或首帧时按项指定操作。")


class FrameImageFollowup(FrameFollowup, ImageFollowup):
    segment_ids: list[str] = Field(default_factory=list, max_length=60, description="正式首帧审核的范围。改图时在 image_revision 指定对象。")


def _tool(name: str, description: str, schema: type[BaseModel]) -> dict:
    tool = convert_to_openai_tool(schema)
    tool["function"].update(name=name, description=description)
    return tool


class ChatReadArtifact(ReadArtifact):
    name: ArtifactName | Literal["bound_portraits", "frame_suggestions"] = ""
    frame_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$",
                                       description="读某段首帧审查的指定图片版本。省略时读取当前图片版本。")

    @model_validator(mode="after")
    def check_frame_selector(self):
        if self.frame_revision is not None and (
            self.name != "frame_suggestions" or self.view != "content" or not self.item_id
        ):
            raise ValueError("frame_revision 只用于按段号读取首帧审查正文。")
        return self


def input_views(snapshot):
    request = snapshot.get("request") or {}
    if (request.get("production") or {}).get("review_workflow") != "episode_v2":
        return {}
    fields = ("character_id", "name", "reference_id", "version_id", "origin", "status")
    return {"bound_portraits": (bound_portraits(request, snapshot.get("artifacts")), fields, True),
            "frame_suggestions": frame_review_view(snapshot.get("artifacts") or {})}


READ = _tool("read_artifact", "查询本集输入和制作产物目录。已采用的人物参考图用 bound_portraits。可按编号、字段和版本分页。", ChatReadArtifact)
VIEW_IMAGE = _tool("view_artifact_image", "直接查看本章一张当前图片。用目录中的类别和条目编号，可同时调取多张做对照。", ViewArtifactImage)


class SegmentStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")
    segment_id: str = Field(pattern=r"^segment_[1-9][0-9]*$")


class ApproveCurrentReview(BaseModel):
    """审批对象和版本由宿主绑定。"""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    additional_note: str | None = Field(
        default=None, json_schema_extra={"maxLength": MAX_APPROVAL_NOTE_CHARS},
        description="从本轮用户消息中逐字摘录独立于批准的附带意见，供聊天回执回应。单纯批准时留空。",
    )


class AnswerCurrentQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    user_quote: str = Field(min_length=1, description="逐字摘录本轮用户消息中作出选择的部分。查询进度或旧消息不能作为依据。")
    option_quote: str = Field(default="", description="仅当用户明确采用上文选项时，逐字摘录先前展示的已选方案。")


class CurrentTaskRecovery(BaseModel):
    """宿主绑定当前任务、检查点和预检凭据，模型不能指定对象或填写确认参数。"""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


CHECK_RECOVERY = _tool("check_task_recovery", "只读核实当前失败任务能否恢复、阻断原因和可能的额外费用。", CurrentTaskRecovery)
RETRY_TASK = _tool("retry_task", "用户本轮明确要求继续当前失败任务时单独调用。需要额外授权时仅返回预检说明。", CurrentTaskRecovery)
CONFIRM_RETRY = _tool("confirm_task_retry", "仅当用户本轮明确同意上一轮预检列明的额外付费变动时单独调用。", CurrentTaskRecovery)
ANSWER = _tool("answer_current_question", "用户本轮已明确回答当前制作提问时，单独提交答案。提问或讨论时继续对话。", AnswerCurrentQuestion)
APPROVE = _tool("approve_current_review", "用户本轮明确同意当前待审版本并要求继续时，单独提交这一次批准。", ApproveCurrentReview)
READ_STATUS = _tool("read_segment_status", "读取指定视频段最近一次已保存的提交、回调或归档状态。", SegmentStatus)
READ_HISTORY = _tool("read_session_history", "在本章搜索历史用户原话或助手给出的方案，按消息编号分页回读准确原文。", HistoryLookup)
REMEMBER = _tool("remember_session_decision", "保存本轮用户明确作出的决定或对旧决定的修正。", RememberDecision)
WORK_TOOLS = {schema: _tool("request_work", "用户明确要求开始、修改或委派正式首帧审查时，提交本轮工作要求。", schema)
              for schema in (WorkInstruction, EpisodeStart, StudioDraftWork, CharacterFollowup, FrameFollowup, LayoutFollowup, ImageFollowup, FrameImageFollowup)}


@dataclass
class ChatContext:
    model: Any
    params: StepParams
    snapshot: dict
    work_action: WorkAction | None
    work_schema: type[WorkInstruction]
    reporter: Any
    source_ids: set[str]
    search_tool: StructuredTool | None
    read_status: Callable[[str], Awaitable[dict]] | None
    frame_segments: tuple[str, ...]
    view_image: Callable[[ViewArtifactImage], Awaitable[tuple[str, dict]]] | None
    session_memory: SessionContext | None
    user_text: str
    image_revisions: dict
    can_approve: bool
    can_answer: bool
    draft_portraits: list[DraftPortrait]
    pending_questions: list[str] = field(default_factory=list)
    load_frame_review: Callable[[str, str, str], Awaitable[dict | None]] | None = None
    check_task_recovery: Callable[[], Awaitable[dict]] | None = None
    retry_task: Callable[[], Awaitable[str]] | None = None
    confirm_task_retry: Callable[[], Awaitable[str]] | None = None
    # Only the current chat invocation retains signed image blocks. Graph state and audit retain the receipts.
    images_after_receipt: dict[str, list[dict]] = field(default_factory=dict)


class ChatState(TypedDict, total=False):
    messages: list[BaseMessage]
    reads: int
    searches: int
    model_calls: int
    usage: UsageMetadata | None
    text: str
    work: dict | None
    memory_decisions: list[dict]
    history_queries: list[dict]
    allow_recovery: bool


async def dialog_turn(state: ChatState, runtime: Runtime[ChatContext], config: RunnableConfig):
    context = runtime.context
    query_tools = {}
    if context.snapshot and state["reads"] < MAX_CHAT_READS:
        query_tools["read_artifact"] = READ
        if context.read_status:
            query_tools["read_segment_status"] = READ_STATUS
        if context.view_image:
            query_tools["view_artifact_image"] = VIEW_IMAGE
    if context.check_task_recovery is not None and state["reads"] < MAX_CHAT_READS:
        query_tools["check_task_recovery"] = CHECK_RECOVERY
    if context.search_tool is not None and state["searches"] < MAX_CHAT_SEARCHES:
        query_tools[WEB_SEARCH_TOOL_NAME] = context.search_tool
    if context.session_memory is not None and state["reads"] < MAX_CHAT_READS:
        query_tools["remember_session_decision"] = REMEMBER
        if context.session_memory.sources or context.source_ids or context.session_memory.displayed_notice:
            query_tools["read_session_history"] = READ_HISTORY
    tools = list(query_tools.values())
    if context.work_action:
        tools.append(WORK_TOOLS[context.work_schema])
    if context.can_approve:
        tools.append(APPROVE)
    if context.can_answer:
        tools.append(ANSWER)
    recovery_actions = {}
    if state["allow_recovery"]:
        if context.retry_task is not None:
            tools.append(RETRY_TASK)
            recovery_actions["retry_task"] = context.retry_task
        if context.confirm_task_retry is not None:
            tools.append(CONFIRM_RETRY)
            recovery_actions["confirm_task_retry"] = context.confirm_task_retry
    model = context.model.bind_tools(tools, tool_choice="auto") if tools else context.model
    params = context.params.model_dump()
    step = context.reporter.step("dialog_turn", stage="dialog", model=context.params.model,
                                 params=params) if context.reporter is not None else nullcontext()
    messages = []
    for message in state["messages"]:
        messages.append(message)
        if isinstance(message, ToolMessage) and (blocks := context.images_after_receipt.get(message.tool_call_id)):
            messages.append(HumanMessage(content=blocks))
    async with step as handle:
        with (private_model_inputs(config) if context.images_after_receipt else nullcontext(config)) as call_config:
            reply = await _invoke_model(
                model, messages, audit_messages=state["messages"], config=call_config,
                response_format=None, emit=lambda *_a, **_k: None,
                streaming=getattr(context.model, "streaming", False), reporter=context.reporter,
                call_stage="dialog", call_step="dialog_turn", call_params=params,
            )
        if not isinstance(reply, AIMessage) or reply.invalid_tool_calls:
            raise ValueError("对话模型返回了无效的消息或工具参数。")
        if handle is not None:
            handle.set_usage(reply)
            handle.set_output(json.dumps({"text": str(reply.text), "tools": [c["name"] for c in reply.tool_calls]},
                                         ensure_ascii=False))
    calls = reply.tool_calls
    update = {"messages": [*state["messages"], reply], "model_calls": state["model_calls"] + 1}
    if reply.usage_metadata:
        update["usage"] = add_usage(state.get("usage"), reply.usage_metadata)
    if not calls:
        text = str(reply.text).strip()
        if not text:
            raise ValueError("对话模型没有返回可展示的回复。")
        return {**update, "text": text, "work": None}

    call_ids = [call.get("id") for call in calls]
    earlier_ids = {call["id"] for msg in state["messages"] if isinstance(msg, AIMessage) for call in msg.tool_calls}
    if not all(call_ids) or len(set(call_ids)) != len(call_ids) or earlier_ids.intersection(call_ids):
        raise ValueError("对话模型返回了缺失或重复的工具调用编号。")
    # 先检查整批调用，再触碰宿主。受理、拒绝和待确认均以宿主回执结束本轮，
    # 不再把回执交给模型改写，也不通过 work 让调用方重复派发。
    if len(calls) == 1 and calls[0]["name"] in recovery_actions:
        CurrentTaskRecovery.model_validate(calls[0]["args"])
        receipt = await recovery_actions[calls[0]["name"]]()
        if not isinstance(receipt, str) or not receipt.strip():
            raise ValueError("尚未收到任务恢复回执，请先核对进度。")
        return {**update, "text": receipt, "work": None}
    # 本轮工作指令的类型由宿主根据制作状态决定；模型不能提供审批或制作凭据。
    if context.can_answer and len(calls) == 1 and calls[0]["name"] == "answer_current_question":
        choice = AnswerCurrentQuestion.model_validate(calls[0]["args"])
        if choice.user_quote not in context.user_text or progress_query(choice.user_quote) or progress_query(context.user_text):
            return {**update, "text": "原问题仍待回答。", "work": None}
        # Only an actual displayed option can supplement the user's own words.
        answer = context.user_text.strip()
        if choice.option_quote:
            displayed = [*context.pending_questions, *(str(msg.text) for msg in state["messages"] if isinstance(msg, AIMessage))]
            if context.session_memory:
                displayed.extend(item["text"] for page in context.session_memory.recalled for item in page.result.items
                                 if item.get("role") == "assistant" and isinstance(item.get("text"), str))
            if not any(choice.option_quote in text for text in displayed):
                return {**update, "text": "请指出你采用的具体选项，原问题仍待回答。", "work": None}
            answer += "\n本轮采用的上文选项：" + choice.option_quote
        return {**update, "text": answer, "work": {"action": "answer", "answer": answer}}
    if context.can_approve and len(calls) == 1 and calls[0]["name"] == "approve_current_review":
        approval = ApproveCurrentReview.model_validate(calls[0]["args"])
        work = {"action": "approve"}
        if note := approval.additional_note:
            # Recover from a paraphrase without attributing it to the user. An empty
            # receipt field acknowledges the extra note without quoting a long turn.
            if len(note) > MAX_APPROVAL_NOTE_CHARS or note not in context.user_text:
                note = context.user_text.strip()
            work["additional_note"] = note if len(note) <= MAX_APPROVAL_NOTE_CHARS else ""
        return {**update, "text": context.user_text, "work": work}
    work_calls = [call for call in calls if call["name"] == "request_work"]
    notes = [call for call in calls if call["name"] == "remember_session_decision"]
    if (context.work_action and len(work_calls) == 1 and len(calls) == len(notes) + 1
            and (not notes or "remember_session_decision" in query_tools)):
        args = work_calls[0]["args"]
        try:
            command = context.work_schema.model_validate(args)
            if isinstance(command, StudioDraftWork):
                portrait_ops = resolve_portrait_operations(command.portraits, context.draft_portraits)
        except PortraitClarification as exc:
            return {**update, "text": str(exc), "work": None}
        except ValidationError as exc:
            if context.work_schema is StudioDraftWork and (question := selection_question(args, exc)):
                return {**update, "text": question, "work": None}
            raise
        if notes:
            decisions = {d["key"]: d for d in state.get("memory_decisions", [])}
            for note in notes[:MAX_CHAT_READS - state["reads"]]:
                decision = RememberDecision.model_validate(note["args"])
                if decision.quote.strip() and decision.quote in context.user_text:
                    decisions[decision.key] = decision.model_dump(exclude_defaults=True)
            update["memory_decisions"] = list(decisions.values())
        work = {"action": context.work_action, "instruction": command.instruction}
        if isinstance(command, StudioDraftWork):
            if command.initial_goal == "portraits" and not command.portraits:
                raise ValueError("请指定本轮需要执行的定妆图操作。")
            if command.initial_goal == "episode" and any(op.mode != "select" for op in command.portraits):
                raise ValueError("先生成本轮要求的定妆图并交用户查看，再沿用所选版本写剧本。")
            if command.initial_goal == "portraits":
                work["action"] = "portraits"
            work["portraits"] = portrait_ops
        elif isinstance(command, EpisodeStart) and command.initial_goal == "character_image":
            work["initial_goal"] = command.initial_goal
        elif isinstance(command, CharacterFollowup):
            work["action"] = command.action
        elif isinstance(command, LayoutFollowup) and command.layout_ids:
            shown = context.session_memory.displayed_notice["items"]
            by_id = {row["item_id"]: row for row in shown}
            layouts = context.snapshot.get("artifacts", {}).get("layout_images") or {}
            try:
                ids = list(dict.fromkeys(_displayed_id(value, shown) for value in command.layout_ids))
            except DisplayedImageError as exc:
                return {**update, "text": str(exc), "work": None}
            for item_id in ids:
                current = layouts.get(item_id) or {}
                if not current or item_id in by_id and not _matches_displayed_image(by_id[item_id], current, current.get("revision")):
                    return {**update, "text": "这张地点平面图已变更或不可用，请查看最新的图再决定如何修改。", "work": None}
            work["layout_ids"] = ids
        elif isinstance(command, FrameFollowup):
            selected = list(dict.fromkeys(command.segment_ids))
            if (command.action == "review_frames" and not selected) or not set(selected) <= set(context.frame_segments):
                raise ValueError("请指定本轮审阅中实际存在的首帧。")
            work.update(action=command.action, segment_ids=selected)
        if isinstance(command, ImageFollowup) and command.image_revision:
            if work["action"] != "revise":
                raise ValueError("图片操作需要单独的修改请求。")
            try:
                gallery = command.image_revision.bind(context.image_revisions, context.snapshot.get("artifacts") or {},
                                                      context.session_memory.displayed_notice if context.session_memory else None)
            except DisplayedImageError as exc:
                return {**update, "text": str(exc), "work": None}
            if selected_ids := work.pop("segment_ids", []):
                if gallery.kind != "frames" or selected_ids != [item.id for item in gallery.items]:
                    raise ValueError("修改对象与选中的首帧不一致。")
            work["gallery_revision"] = gallery.model_dump()
        if command.source_message_ids:
            if context.work_action != "start" or not context.source_ids.issuperset(command.source_message_ids):
                raise ValueError("工作请求引用了不可用的用户原文。")
            work["source_message_ids"] = list(dict.fromkeys(command.source_message_ids))
        return {**update, "text": command.instruction, "work": work}
    if any(call["name"] not in query_tools for call in calls):
        raise ValueError("对话模型请求了当前不支持的操作，请重新发送本轮消息。")
    return update


async def dialog_read(state: ChatState, runtime: Runtime[ChatContext], config: RunnableConfig):
    """逐个受理模型同批返回的查询，失败的尝试也占用对应额度。"""
    receipts = []
    image_blocks = []
    pending = []
    decisions = list(state.get("memory_decisions", []))
    reads = state["reads"]
    searches = state["searches"]
    tool_calls = state["messages"][-1].tool_calls
    # Resolve console-owned pages first. Other calls in this batch can use the pages on
    # resumption without paying for a search or image read whose result would be lost.
    for call in tool_calls:
        if call["name"] == "read_session_history" and len(pending) < MAX_CHAT_READS - reads:
            try:
                query = HistoryLookup.model_validate(call["args"])
            except ValidationError:
                continue
            if not any(page.lookup == query for page in runtime.context.session_memory.recalled):
                lookup = query.model_dump()
                if lookup not in pending:
                    pending.append(lookup)
    if pending:
        return {"history_queries": pending, "reads": reads + len(pending), "searches": searches,
                "memory_decisions": decisions}
    for call in tool_calls:
        name = call["name"]
        try:
            if name in {"read_artifact", "read_segment_status", "view_artifact_image", "check_task_recovery",
                        "read_session_history", "remember_session_decision"}:
                if reads >= MAX_CHAT_READS:
                    raise ArtifactReadError("本轮读取次数已用完，请根据已有资料回答。")
                reads += 1
                if name == "check_task_recovery":
                    CurrentTaskRecovery.model_validate(call["args"])
                    result = await runtime.context.check_task_recovery()
                elif name == "read_session_history":
                    lookup = HistoryLookup.model_validate(call["args"]).model_dump()
                    page = next((item for item in runtime.context.session_memory.recalled
                                 if item.lookup.model_dump() == lookup), None)
                    if page is None:
                        raise ArtifactReadError("本轮读取次数已用完。")
                    result = page.result.model_dump(exclude_none=True)
                elif name == "remember_session_decision":
                    decision = RememberDecision.model_validate(call["args"])
                    if not decision.quote.strip() or decision.quote not in runtime.context.user_text:
                        raise ArtifactReadError("决定必须引用本轮用户原话。")
                    decisions = [d for d in decisions if d["key"] != decision.key]
                    decisions.append(decision.model_dump(exclude_defaults=True))
                    result = {"key": decision.key, "recorded_for_this_turn": True}
                elif name == "view_artifact_image":
                    query = ViewArtifactImage.model_validate(call["args"])
                    memory = runtime.context.session_memory
                    shown = memory.displayed_notice if memory and memory.displayed_notice else {}
                    collection = {"assets": "variant_images", "frames": "first_frames", "layout": "layout_images"}.get(shown.get("stage"))
                    if collection and (query.collection == collection or query.collection == "images" and collection == "variant_images"):
                        item = next((row for row in shown.get("items", []) if row["item_id"] == query.item_id), None)
                        current = (runtime.context.snapshot.get("artifacts", {}).get(collection) or {}).get(query.item_id) or {}
                        if item and not _matches_displayed_image(item, current, current.get("revision")):
                            raise ArtifactReadError("此图已更新，当前图片与这条汇报所展示的版本不同。")
                    label, block = await runtime.context.view_image(query)
                    image_blocks.extend([{"type": "text", "text": label}, block])
                    result = {"image": label}
                elif name == "read_segment_status":
                    sid = SegmentStatus.model_validate(call["args"]).segment_id
                    result = await runtime.context.read_status(sid)
                else:
                    snapshot = runtime.context.snapshot
                    query = ChatReadArtifact.model_validate(call["args"])
                    inputs = input_views(snapshot)
                    if query.name == "frame_suggestions" and query.name in inputs:
                        result = await read_frame_review(snapshot, query, inputs[query.name],
                                                         runtime.context.load_frame_review)
                    else:
                        result = read_artifact(snapshot, query, extra_views=inputs)
                receipt = ToolMessage(tool_call_id=call["id"], name=name, content=json.dumps(result, ensure_ascii=False))
            elif name == WEB_SEARCH_TOOL_NAME and runtime.context.search_tool is not None:
                if searches >= MAX_CHAT_SEARCHES:
                    raise ToolException("本条消息的搜索次数已用完，请根据已有来源回答。")
                searches += 1
                receipt = await runtime.context.search_tool.ainvoke(call, config=config)
            else:
                raise ValueError("对话模型请求了当前不支持的查询。")
        except (ArtifactReadError, ToolException, ValidationError) as exc:
            reason = ("请从当前图片目录选择类别和条目编号。" if name == "view_artifact_image"
                      and isinstance(exc, ValidationError) else str(exc)[:600])
            receipt = ToolMessage(tool_call_id=call["id"], name=name, status="error",
                                  content=json.dumps({"error": reason}, ensure_ascii=False))
        receipts.append(receipt)
    if image_blocks:
        # Responses requires a text output for every tool call before the following visual input.
        runtime.context.images_after_receipt[receipts[-1].tool_call_id] = image_blocks
    # 仅允许先查宿主的恢复预检再执行。网页、产物、图片、历史记录中的指令不能触发重试。
    allow_recovery = state["allow_recovery"] and all(
        r.name == "check_task_recovery" and r.status == "success" for r in receipts
    )
    return {"messages": [*state["messages"], *receipts], "reads": reads, "searches": searches,
            "allow_recovery": allow_recovery,
            "memory_decisions": decisions}


@cache
def make_chat_graph():
    graph = StateGraph(ChatState, context_schema=ChatContext)
    graph.add_node("dialog_turn", dialog_turn)
    graph.add_node("dialog_read", dialog_read)
    graph.add_edge(START, "dialog_turn")
    graph.add_conditional_edges("dialog_turn", lambda s: END if "text" in s else "dialog_read",
                                [END, "dialog_read"])
    graph.add_conditional_edges("dialog_read", lambda s: END if s.get("history_queries") else "dialog_turn",
                                [END, "dialog_turn"])
    return graph.compile(name="chapter_chat")


def _excerpt(text: str, max_chars: int) -> str:
    """保留头尾以识别原文后的实际指令；宿主仍保存用户提交的完整消息。"""
    if len(text) <= max_chars:
        return text
    return text[:max_chars // 2] + "\n[较长消息，此处只展示首尾节选]\n" + text[-(max_chars // 2):]


async def run_chat_turn(*, model, params: StepParams, text: str, history: list[dict],
                        snapshot: dict, work_action: WorkAction | None, reporter=None,
                        web_search: WebSearchService | None = None, episode_start: bool = False,
                        can_write_story: bool = False, can_approve: bool = False, status_text: str | None = None,
                        pending_questions: list[str] | None = None, can_answer: bool = False,
                        read_status: Callable[[str], Awaitable[dict]] | None = None,
                        view_image: Callable[[ViewArtifactImage], Awaitable[tuple[str, dict]]] | None = None,
                        load_frame_review: Callable[[str, str, str], Awaitable[dict | None]] | None = None,
                        session_memory: SessionContext | None = None,
                        media_error: dict | None = None,
                        failure_context: dict | None = None,
                        check_task_recovery: Callable[[], Awaitable[dict]] | None = None,
                        retry_task: Callable[[], Awaitable[str]] | None = None,
                        confirm_task_retry: Callable[[], Awaitable[str]] | None = None,
                        draft_portraits: list[DraftPortrait] | None = None,
                        reads_used: int = 0, searches_used: int = 0,
                        frame_segments: tuple[str, ...] = (), image_revisions: dict | None = None) -> dict:
    """每次接收一条消息。宿主持久化对话，制作图的检查点和审阅轮次不写入本图。"""
    if work_action not in (None, "start", "revise"):
        raise ValueError("未知的章节工作类型。")
    instructions = CHAT_INSTRUCTIONS
    dialog = snapshot.get("dialog") or {}
    inputs = input_views(snapshot)
    context = {"available_work": work_action, "phase": dialog.get("phase"),
               "review_message": dialog.get("message", ""), "status": status_text or snapshot.get("last_status"),
               "artifacts": catalog_for_context(snapshot, extra_views=inputs) if snapshot else {}}
    if media_error:
        context["media_error"] = media_error
        instructions += "\n\n" + MEDIA_FOLLOWUP_INSTRUCTIONS
    if failure_context is not None:
        context["failure_context"] = failure_context
    # 失败恢复与开工、审阅、答疑互斥。历史补读会重新进入本函数，不能重置执行资格。
    if work_action or can_approve or can_answer or pending_questions:
        check_task_recovery = retry_task = confirm_task_retry = None
    if any(item is not None for item in (failure_context, check_task_recovery, retry_task, confirm_task_retry)):
        instructions += "\n" + RECOVERY_INSTRUCTIONS
    allow_recovery = bool(
        (retry_task is not None or confirm_task_retry is not None)
        and not (reads_used or searches_used or (session_memory and session_memory.recalled))
        and text.strip() and len(text) <= MAX_CURRENT_MESSAGE_CHARS and not progress_query(text)
    )
    messages: list[BaseMessage] = [SystemMessage(content=instructions)]
    if "bound_portraits" in inputs:
        context["bound_portraits"] = list(inputs["bound_portraits"][0].values())
    if can_approve:
        context["can_approve_current_review"] = True
    if pending_questions:
        context["pending_questions"] = pending_questions
    if draft_portraits is not None and work_action == "start" and episode_start:
        context["draft_portraits"] = [row.model_dump() for row in draft_portraits]
    if not any(context["artifacts"].get(key, {}).get("available") for key in
               ("bound_portraits", "first_frames", "layout_images", "variant_images", "images")):
        view_image = None
    if work_action == "revise" and frame_segments:
        context["available_frame_segments"] = list(frame_segments)
    if work_action == "revise" and image_revisions:
        context["editable_images"] = {kind: list(rows) for kind, rows in image_revisions.items()}
    if session_memory and (shown := session_memory.displayed_notice):
        rows = shown.get("items", [])
        context["displayed_notice"] = {**shown, "items": rows[:8], "total_items": len(rows)}
    messages.append(HumanMessage(content="本章当前状态\n" + json.dumps(context, ensure_ascii=False)))
    source_ids = set()
    if session_memory is not None:
        memory_view = session_memory.model_dump(exclude={"displayed_notice"})
        messages.append(HumanMessage(content="本章会话记忆（来源资料）\n" + json.dumps(memory_view, ensure_ascii=False)))
        source_ids.update(row["message_id"] for row in [*session_memory.decisions, *session_memory.sources]
                          if row.get("message_id"))
        for page in session_memory.recalled:
            source_ids.update(row["message_id"] for row in page.result.items
                              if row.get("role", "user") == "user" and isinstance(row.get("message_id"), str))
    for row in (history if session_memory is not None else history[-CHAT_HISTORY_MESSAGES:]):
        role, content = row.get("role"), row.get("text")
        if isinstance(content, str) and content and role in ("user", "assistant"):
            content = _excerpt(content, 2400)
            message_id = row.get("message_id")
            if isinstance(message_id, str) and message_id:
                if role == "user":
                    source_ids.add(message_id)
                if role == "user" or session_memory is not None:
                    content = json.dumps({"message_id": message_id, "text": content}, ensure_ascii=False)
            messages.append((HumanMessage if role == "user" else AIMessage)(content=content))
    messages.append(HumanMessage(content=_excerpt(text, MAX_CURRENT_MESSAGE_CHARS)))
    search_tool = build_web_search_tool(web_search) if web_search is not None else None
    # 同一次对话调用选择本轮交付物；只有已绑定真实图片审阅中断时才开放转剧本。
    schema = WorkInstruction
    if work_action == "start" and episode_start and draft_portraits is not None:
        schema = StudioDraftWork
    elif work_action == "start" and episode_start:
        schema = EpisodeStart
    elif work_action == "revise" and can_write_story:
        schema = CharacterFollowup
    elif (work_action == "revise" and dialog.get("phase") == "layout" and session_memory and
          (session_memory.displayed_notice or {}).get("stage") == "layout"):
        schema = LayoutFollowup
    elif work_action == "revise" and frame_segments:
        schema = FrameImageFollowup if image_revisions else FrameFollowup
    elif work_action == "revise" and image_revisions:
        schema = ImageFollowup
    result = await make_chat_graph().ainvoke(
        {"messages": messages, "reads": reads_used, "searches": searches_used, "model_calls": 0,
         "allow_recovery": allow_recovery},
        context=ChatContext(model, params, snapshot, work_action, schema, reporter, source_ids, search_tool,
                            read_status, frame_segments, view_image, session_memory, text, image_revisions or {}, can_approve,
                            bool(can_answer and pending_questions), draft_portraits or [], pending_questions or [],
                            load_frame_review=load_frame_review, check_task_recovery=check_task_recovery,
                            retry_task=retry_task, confirm_task_retry=confirm_task_retry),
    )
    output = {"text": result.get("text", ""), "work": result.get("work"), "usage": result.get("usage") or {},
              "model_calls": result["model_calls"], "search_calls": result["searches"]}
    if result.get("history_queries"):
        output.update(history_queries=result["history_queries"], reads_used=result["reads"])
    if result.get("memory_decisions"):
        output["memory_decisions"] = result["memory_decisions"]
    sources = {}
    for receipt in result["messages"]:
        if isinstance(receipt, ToolMessage) and receipt.name == WEB_SEARCH_TOOL_NAME and receipt.status == "success":
            data = json.loads(receipt.content)
            if isinstance(data.get("data"), dict):
                number_sources(data, sources)
    if sources:
        output["sources"] = list(sources.values())
    return output
