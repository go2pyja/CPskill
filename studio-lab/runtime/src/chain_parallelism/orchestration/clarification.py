"""询问用户节点"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from langchain_core.runnables import RunnableConfig, RunnableLambda
from langgraph.runtime import Runtime
from langgraph.types import interrupt
from pydantic import BaseModel, ConfigDict, Field, model_validator

from chain_parallelism.orchestration.context import TaskContext
from chain_parallelism.orchestration.state import TaskState
from chain_parallelism.serialization import canonical_json, sha256_text

MAX_QUESTIONS = 2
DELEGATION_TEXT = "请由 AI 设计缺失的人物、动机和故事主线，保留我已经明确的要求；这只授权文字创作。"


class ClarificationDecision(BaseModel):
    """A production decision about one subject. The host owns routing and persistence."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question_status: Literal["needs_user", "resolved"]
    unresolved_issue: str = Field(max_length=2000, description="The remaining choice, or empty when resolved.")
    question: str = Field(max_length=2000, description="A complete question to the user, or empty when resolved.")
    decision: str = Field(max_length=2400, description="What is already settled. Empty if no choice was needed.")
    evidence_quote: str = Field(max_length=2400, description="Verbatim user words supporting the decision.")

    @model_validator(mode="after")
    def check_state(self):
        if self.question_status == "resolved":
            if self.question or self.unresolved_issue:
                raise ValueError("resolved requires an empty question and unresolved_issue; put the choice in decision")
        elif not self.unresolved_issue or not self.question or not (
            any(c in self.question for c in "?？") or self.question.endswith(("。", "."))
        ):
            raise ValueError("needs_user requires the remaining issue and a complete question or request for a choice")
        return self


def pending_issue(kind, question, **fields):
    """Project an outstanding decision or a group of outstanding items into one interrupt."""
    return {**fields, "kind": kind, "question_status": "needs_user", "question": question}


class ClarificationReply(BaseModel):
    """Host/UI reply, never added to the model's producer contract."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["answer", "delegate", "cancel"] = "answer"
    text: str = ""

    @model_validator(mode="before")
    @classmethod
    def accept_plain_answer(cls, value: Any) -> Any:
        """将纯文本回答转为 answer 动作字典；已结构化的输入原样交给后续校验。"""
        return {"action": "answer", "text": value} if isinstance(value, str) else value

    @model_validator(mode="after")
    def require_answer(self) -> ClarificationReply:
        """校验回答与动作匹配；普通回答不能为空，委托或取消不能夹带回答文本。"""
        if self.action == "answer" and not self.text.strip():
            raise ValueError("answer must not be blank")
        if self.action != "answer" and self.text:
            raise ValueError("text is only valid for action=answer")
        return self


def question_issues(issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """筛选可由用户回答的阻塞项，优先保留矛盾和歧义，最多返回两个问题。"""

    questions = [
        issue
        for issue in issues
        if issue.get("kind") in {"ambiguity", "contradiction", "missing_context"}
        and issue.get("question_status", "needs_user") == "needs_user"
        and isinstance(issue.get("question"), str)
        and issue["question"].strip()
    ]
    # Never hide a real contradiction behind two delegatable creative gaps.
    return sorted(questions, key=lambda issue: issue["kind"] == "missing_context")[:MAX_QUESTIONS]


def clarification_observation(
    *,
    round_number: int,
    issues: list[dict[str, Any]],
    reply: ClarificationReply,
    record_id: str,
    recorded_at: str,
    requires_resolution: bool = False,
) -> dict[str, Any]:
    """将本轮问题、原样回答及记录编号绑定为可追溯的观察记录，并计算内容摘要。"""

    payload = canonical_json(
        {
            "round": round_number,
            "issues": issues,
            "reply": reply.model_dump(),
            "answer_record_id": record_id,
            **({} if requires_resolution else {"resolution": {
                "question_status": "resolved", "decision_record_id": record_id}}),
        }
    )
    return {
        "id": f"obs_clarification_{round_number}",
        "source_kind": "user_decision",
        "source_system": "producer.ask_user",
        "recorded_at": recorded_at,
        "subject_refs": [],
        "evidence_locator": f"record:{record_id}",
        "content_sha256": sha256_text(payload),
        "payload_json": payload,
    }


def ask_user_node(
    state: TaskState,
    runtime: Runtime[TaskContext],
    config: RunnableConfig,
) -> dict[str, Any]:
    # Explicit config propagation also supports the project's Python 3.10 async
    # runner, whose tasks do not inherit contextvars like Python 3.11+ tasks do.
    """把当前状态与运行配置传入澄清节点，返回恢复后的状态增量。

    首次运行会在 interrupt 处暂停；收到回答后由 LangGraph 重放本节点，
    配置继续向内部 Runnable 传播，保持追踪与回调上下文。
    """
    return RunnableLambda(
        lambda value: _ask_user(value, runtime), name="user_clarification"
    ).invoke(
        state,
        config=config,
    )


def _ask_user(state: TaskState, runtime: Runtime[TaskContext]) -> dict[str, Any]:
    """发起用户中断，并在恢复后把回答写成新的原文记录和观察记录。

    中断前不调用模型或写入状态，重放时只重新构造同一轮问题。
    取消返回 cancelled；回答或允许的创作委托增加澄清轮数，清空阻塞项，
    返回 answered 状态，供 Manager 准备节点将补充信息加入原会话。
    """

    issues = question_issues(state.get("last_issues") or [])
    if not issues or len(issues) > MAX_QUESTIONS:
        raise ValueError("ask_user requires one or two user-resolvable issues")
    round_number = state.get("clarification_round", 0) + 1
    can_delegate = all(issue.get("kind") == "missing_context" for issue in issues)
    actions = ["answer", "delegate", "cancel"] if can_delegate else ["answer", "cancel"]
    raw_reply = interrupt(
        {
            "kind": "intake_clarification",
            "task_id": runtime.context.task_id,
            "round": round_number,
            "issues": issues,
            "actions": actions,
            "delegate_label": "由 AI 设计缺失剧情，保留已有要求" if can_delegate else None,
            "guidance": "请补充关键剧情，也可以选择由 AI 设计或结束。"
            if can_delegate
            else "请澄清冲突或歧义，也可以结束本次任务。",
        }
    )
    reply = ClarificationReply.model_validate(raw_reply)
    if reply.action not in actions:
        raise ValueError("this clarification cannot be delegated; answer the conflict explicitly")
    if reply.action == "cancel":
        return {"last_status": "cancelled", "last_issues": []}

    records = dict(state.get("records") or {})
    record_id = f"rec_clarification_{round_number}"
    while record_id in records:
        record_id += "_answer"
    recorded_at = datetime.now(UTC).isoformat()
    records[record_id] = {
        "raw_text": DELEGATION_TEXT
        if reply.action == "delegate"
        else "\n".join(
            ["本次澄清的问题：", *[issue["question"] for issue in issues], "用户补充：", reply.text]
        ),
        "received_at": recorded_at,
        "content_role": "task_instruction",
        "attachment_refs": [],
        "supersedes_refs": [],
    }
    observation = clarification_observation(
        round_number=round_number,
        issues=issues,
        reply=reply,
        record_id=record_id,
        recorded_at=recorded_at,
        requires_resolution=bool(state.get("portrait_intake_questions")),
    )
    return {
        "records": records,
        "observations": [*(state.get("observations") or []), observation],
        "clarification_round": round_number,
        "story_delegated": state.get("story_delegated", False) or reply.action == "delegate",
        "last_status": "answered",
        "last_issues": [],
    }
