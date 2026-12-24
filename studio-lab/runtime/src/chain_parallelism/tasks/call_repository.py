"""模型调用计量的 SQL 仓储，不依赖 Web 控制台或 LangSmith。"""

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from chain_parallelism.infrastructure.db import Database
from chain_parallelism.ownership import validate_owner
from chain_parallelism.tasks.repository import register_owner
from chain_parallelism.tasks.schema import llm_calls, tasks


class SqlCallRepository:
    """在调用前登记任务和调用行，使用调用 UUID 幂等更新用量。"""

    def __init__(self, database: Database, *, owns_database: bool = True, owner=None):
        """绑定数据库资源，支持借用服务统一管理的连接池。

        :param database: PostgreSQL 数据库；SQLite 仅用于离线契约测试。
        :param owns_database: 是否随仓储关闭连接池；借用服务资源时设为 False。
        """
        dialect = database.engine.dialect.name
        if dialect not in {"postgresql", "sqlite"}:
            raise ValueError("模型调用仓储目前仅支持 PostgreSQL")
        if owner is not None:
            validate_owner(**owner)
        self.owner = dict(owner) if owner is not None else None
        self.database = database
        self.owns_database = owns_database
        self._insert = pg_insert if dialect == "postgresql" else sqlite_insert

    async def start(self, record: dict, thread_id: str | None) -> None:
        """在一个事务中补建根任务并提交运行中的调用，防止无归属的用量记录。

        :param record: 新调用的字段，包含独立调用 UUID。
        :param thread_id: 流程线程标识，已有任务必须属于同一线程。
        """
        if self.owner is None:
            raise ValueError("Model-call accounting requires an authenticated user")
        async with self.database.engine.begin() as connection:
            root = select(tasks.c.thread_id, tasks.c.user_id).where(
                tasks.c.id == record["task_id"],
            ).with_for_update()
            existing = (await connection.execute(root)).one_or_none()
            if existing is None:
                # Meter-only work (including draft chat) has no production task yet.
                await register_owner(connection, **self.owner)
                await connection.execute(self._insert(tasks).values(
                    id=record["task_id"], thread_id=thread_id, status="running", **self.owner,
                ).on_conflict_do_nothing(index_elements=[tasks.c.id]))
                existing = (await connection.execute(root)).one()
            if (existing.user_id != self.owner["user_id"]
                    or (existing.thread_id is not None and thread_id is not None and existing.thread_id != thread_id)):
                raise ValueError("该 task_id 已关联其他归属或流程线程，未发起模型请求")
            if existing.thread_id is None and thread_id is not None:
                await connection.execute(update(tasks).where(
                    tasks.c.id == record["task_id"], tasks.c.thread_id.is_(None),
                ).values(thread_id=thread_id))
            await connection.execute(update(tasks).where(tasks.c.id == record["task_id"], tasks.c.storage_backend.is_(None)).values(
                status="running", current_stage=record["stage"], error_summary=None, updated_at=func.now(),
            ))
            await connection.execute(self._insert(llm_calls).values(**record).on_conflict_do_nothing(
                index_elements=[llm_calls.c.id],
            ))

    async def finish(self, record: dict) -> None:
        """幂等补全同一次调用的结果，不执行累计加法。

        :param record: 含调用 UUID 的完整结果，未知 token 为 None。
        """
        if self.owner is None:
            raise ValueError("Model-call accounting requires an authenticated user")
        owned_tasks = select(tasks.c.id).where(tasks.c.user_id == self.owner["user_id"])
        values = {key: value for key, value in record.items() if key not in {"id", "task_id"}}
        async with self.database.engine.begin() as connection:
            result = await connection.execute(update(llm_calls).where(
                llm_calls.c.id == record["id"], llm_calls.c.task_id == record["task_id"], llm_calls.c.task_id.in_(owned_tasks),
            ).values(**values))
            if result.rowcount != 1:
                raise ValueError("模型调用开始记录不存在，无法补写用量")

    async def close(self) -> None:
        """仅关闭自有连接池，借用的连接池由服务在停机时释放。"""
        if self.owns_database:
            await self.database.dispose()

    async def finish_task(self, task_id: str, status: str, error: str | None) -> None:
        """同步已登记任务的运行结果，不替代原有历史仓储。

        :param task_id: 已产生模型调用的根任务标识。
        :param status: 运行最终状态。
        :param error: 可选的错误摘要。
        """
        if self.owner is None:
            return
        async with self.database.engine.begin() as connection:
            await connection.execute(update(tasks).where(tasks.c.id == task_id, tasks.c.storage_backend.is_(None),
                tasks.c.user_id == self.owner["user_id"]).values(
                status=status, error_summary=error, updated_at=func.now(),
            ))
