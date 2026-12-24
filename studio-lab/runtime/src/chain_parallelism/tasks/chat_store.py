"""只追加会话消息，事务与连接生命周期由调用方管理。"""

from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from chain_parallelism.ownership import validate_owner
from chain_parallelism.tasks.errors import SessionConflict
from chain_parallelism.tasks.schema import chat_messages, chat_sessions, users


async def append_message(
    conn: AsyncConnection, *, user_id: str, session_id: str, message_id: str, role: str,
    kind: str, content: str, task_id: str | None = None, attachments: list[dict] | None = None,
    created_at: datetime | None = None, stage: str | None = None,
) -> bool:
    """保存首个版本并返回是否新增。任务可能尚未创建，归属只认会话的受信用户。"""
    validate_owner(user_id)
    for key, value, limit in (("session_id", session_id, 200), ("message_id", message_id, 384)):
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise ValueError(f"无效的 {key}")
    if role not in ("user", "assistant") or not isinstance(kind, str) or not kind.strip():
        raise ValueError("无效的消息角色或类型")
    if not isinstance(content, str):
        raise ValueError("消息正文必须是文本")
    if attachments is None:
        attachments = []
    if not isinstance(attachments, list) or not all(isinstance(item, dict) for item in attachments):
        raise ValueError("附件必须为对象列表")
    at = created_at or datetime.now(UTC)
    at = at.astimezone(UTC) if at.tzinfo else at.replace(tzinfo=UTC)
    title = " ".join(content.split())[:64] if role == "user" and user_id not in content else ""

    insert = pg_insert if conn.dialect.name == "postgresql" else sqlite_insert
    await conn.execute(insert(users).values(user_id=user_id).on_conflict_do_nothing())
    created = await conn.scalar(insert(chat_sessions).values(
        session_id=session_id, user_id=user_id, title=title or "新对话", created_at=at, updated_at=at,
    ).on_conflict_do_nothing(index_elements=["session_id"]).returning(chat_sessions.c.session_id))
    if created is None:
        # 冲突时等待首个写入者提交，再按归属锁定会话，避免并发消息交错分配序号。
        owned = await conn.scalar(select(chat_sessions.c.session_id).where(
            chat_sessions.c.session_id == session_id, chat_sessions.c.user_id == user_id,
        ).with_for_update())
        if owned is None:
            raise SessionConflict("会话归属冲突")

    inserted = await conn.scalar(insert(chat_messages).values(
        session_id=session_id, message_id=message_id, task_id=task_id, role=role, kind=kind,
        content=content, attachments=attachments, created_at=at, stage=stage,
    ).on_conflict_do_nothing(index_elements=["session_id", "message_id"]).returning(chat_messages.c.id))
    if inserted is None:
        # 用户改写问题须另用新键。助手重试可能重新生成，始终保留首次回复与附件。
        replay = select(chat_messages.c.id).where(
            chat_messages.c.session_id == session_id, chat_messages.c.message_id == message_id,
            chat_messages.c.role == role,
        )
        if role == "user":
            replay = replay.where(chat_messages.c.content == content)
        if await conn.scalar(replay) is None:
            raise SessionConflict("消息标识已被其他消息使用")
        return False
    if created is None:
        await conn.execute(update(chat_sessions).where(
            chat_sessions.c.session_id == session_id, chat_sessions.c.user_id == user_id,
            chat_sessions.c.updated_at < at,
        ).values(updated_at=at))
    return True
