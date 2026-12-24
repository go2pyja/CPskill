"""把已受理的制作动作和正式消息写入会话。这里不依赖 SSE、模型日志或记忆摘要。"""

from contextlib import contextmanager
from contextvars import ContextVar

from chain_parallelism.infrastructure.storage import postgres_read, storage_write
from chain_parallelism.media_worker.identity import digest
from chain_parallelism.orchestration.records import source_brief
from chain_parallelism.tasks.errors import SessionConflict

# 一个外部会话可包含多个内部 episode-exec 线程。后台 asyncio 任务继承提交时的上下文。
_external_session = ContextVar[str | None]("external_chat_session", default=None)
console_turn_id = ContextVar[str | None]("console_turn_id", default=None)


@contextmanager
def console_turn(message_id):
    """控制台负责这一轮的原文和用户最终看到的回执。"""
    token = console_turn_id.set(message_id)
    try:
        yield
    finally:
        console_turn_id.reset(token)


@contextmanager
def runtime_session(session_id):
    token = _external_session.set(session_id)
    try:
        yield
    finally:
        _external_session.reset(token)


def public_session(thread_id):
    return _external_session.get() or thread_id


async def verify_console_turn(database, user_id, session_id, message_id):
    """只核验已由控制台登记的用户消息归属，不允许靠可伪造的标志跳过记录。"""
    from sqlalchemy import select

    from chain_parallelism.tasks.schema import chat_messages as messages
    from chain_parallelism.tasks.schema import chat_sessions as sessions

    async def check():
        async with database.engine.connect() as conn:
            return await conn.scalar(select(messages.c.id).join(sessions).where(
                sessions.c.user_id == user_id, sessions.c.session_id == session_id,
                messages.c.message_id == f"turn:{message_id}:user", messages.c.role == "user",
            ))

    if not await postgres_read(check, name="verify_chat_receipt"):
        raise SessionConflict("当前会话未登记这条控制台消息。")


async def persist_messages(database, *, user_id, session_id, task_id, messages):
    """独立的聊天写入只重试 SQL，不重试模型、图片或视频。"""
    from chain_parallelism.tasks.chat_store import append_message

    if not messages:
        return

    async def save():
        async with database.engine.begin() as conn:
            for item in messages:
                await append_message(conn, user_id=user_id, session_id=session_id, task_id=task_id, **item)

    await storage_write(save, backend="postgres", name="append_chat_messages")


def turn_message(turn_id, role, content, *, template=None):
    from chain_parallelism.tasks.chat_media import reference_attachments

    attachments = reference_attachments(
        [ref.model_dump() for ref in template.reference_images],
        [item.model_dump() for item in template.selected_portraits],
    ) if template else []
    return dict(message_id=f"chat:{turn_id}:{role}", role=role, kind="text", content=content,
                attachments=attachments)


def start_message(request):
    from chain_parallelism.tasks.chat_media import reference_attachments

    if console_turn_id.get() or request.get("kind") == "single_step" or not request.get("records"):
        return None
    return dict(message_id="start:" + digest(request["task_id"]), role="user", kind="text",
                content=source_brief(request),
                attachments=reference_attachments(request.get("reference_images", []),
                                                  request.get("selected_portraits", [])))


_LABELS = {
    "approve": "确认并继续", "delegate": "由导演决定", "cancel": "结束本次创作",
    "write_story": "开始编写剧本", "review_frames": "请 AI 查看实际首帧",
    "apply_suggestions": "采纳所选首帧建议并重画", "regenerate": "按当前方案重新生成所选素材",
    "deliver_edited": "按标记区间剪辑交付", "deliver_selected": "按原顺序交付所选成功片段",
    "revise": "修改当前版本",
}


def reply_message(reply, result=None):
    from chain_parallelism.tasks.chat_media import gallery_attachments

    if console_turn_id.get():
        return None
    data = reply.resume.model_dump()
    action = data["action"]
    text = data.get("text")
    if not text or not text.strip():
        text = _LABELS.get(action, action)
        targets = data.get("segment_ids") or data.get("target_ids")
        if targets:
            text += "（" + "、".join(targets) + "）"
    review = (result or {}).get("clarification") or {}
    return dict(message_id="reply:" + digest([reply.task_id, reply.interrupt_id]), role="user",
                kind="text" if action == "answer" else action, content=text, stage=review.get("stage"),
                attachments=gallery_attachments(data.get("gallery_revision"), result))


def retry_message(task_id, attempt):
    return dict(message_id="retry:" + digest([task_id, attempt]), role="user",
                kind="retry", content="重试本次制作")


def prepare_media_notice(task_id: str, result: dict, *, execution_id: str, text: str | None = None) -> dict | None:
    """单次制作停下后的助手消息。生成文案或降级文案共享同一幂等键。"""
    from chain_parallelism.tasks.chat_media import IMAGE_STAGES

    if not isinstance(result, dict) or result.get("kind") == "single_step" or not execution_id:
        return None
    status = result.get("status")
    review = {}
    if status == "awaiting_input":
        review = result.get("clarification") or {}
        if (not isinstance(review, dict) or review.get("kind") != "chapter_review" or review.get("retry") is not True
                or review.get("reply_only") or not review.get("stage")):
            return None
    elif status not in {"error", "failed"}:
        return None

    failure = review.get("media_error") or result.get("media_error")
    if not isinstance(failure, dict) or not isinstance(failure.get("failed_items"), list) or not failure["failed_items"]:
        return None
    stage = failure.get("stage")
    if not isinstance(stage, str) or (stage not in IMAGE_STAGES and stage != "videos"):
        return None
    if review and stage != review["stage"]:
        return None
    fallback = failure.get("message")
    if not isinstance(fallback, str) or not fallback.strip():
        return None
    # 仅使用已校验的通知回复或脱敏失败摘要，禁止复制底层 error 和供应商回执。
    content = text.strip() if isinstance(text, str) and text.strip() else fallback
    identity = ["media_failure", task_id, stage, execution_id, review.get("interrupt_id"), review.get("revision")]
    return dict(message_id="notice:" + digest(identity), role="assistant", kind="stage_notice",
                content=content, stage=stage, attachments=[])


def notice_message(task_id, status, result, production):
    """仅记录当前通知，不重新追加快照中的历史轮次。"""
    from chain_parallelism.tasks.chat_media import project_notice

    if not result or result.get("kind") == "single_step":
        return None
    # 恢复未启动的待办时会再次提交原结果。对应的助手消息已随原结算写入，
    # 不能再用普通阶段模板合成另一条消息。
    if status in {"awaiting_input", "error", "failed"} and result.get("media_notice"):
        return None
    notice = project_notice(status, result, production or {})
    if not notice:
        return None
    identity = [task_id, notice["stage"], notice.get("revision"), notice.get("basis"), notice.get("interrupt_id")]
    return dict(message_id="notice:" + digest(identity), role="assistant", kind=notice["kind"],
                content=notice["text"], stage=notice["stage"], attachments=notice.get("attachments", []))
