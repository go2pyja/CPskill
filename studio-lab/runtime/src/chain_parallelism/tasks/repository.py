"""任务与阶段的 SQL 仓储；事务只覆盖数据库操作，不包裹外部模型请求。"""

from __future__ import annotations

from uuid import UUID, uuid4

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError

from chain_parallelism.infrastructure.db_timing import stage_transaction
from chain_parallelism.orchestration.review_contract import dialog_view
from chain_parallelism.ownership import validate_owner
from chain_parallelism.tasks.chat_store import append_message
from chain_parallelism.tasks.chat_writes import notice_message, public_session
from chain_parallelism.tasks.errors import DuplicateTask, SessionConflict, TaskNotFound
from chain_parallelism.tasks.schema import llm_calls, task_assets, tasks, users
from chain_parallelism.tasks.schema import task_stage_records as stages
from chain_parallelism.tasks.views import REQUEST_FIELDS, RESULT_FIELDS
from chain_parallelism.video_worker.submission_guard import video_recovery_active


def _can_replay(record) -> bool:
    """只有本次正在恢复的分段视频汇总需要重算，已成功的子节点仍直接回放。"""
    status = record["status"]
    if record["output_update"] is None or status in {"awaiting_input", "failed", "cancelled"}:
        return False
    # 父节点的部分结果可能已提交，但写入确认和失败标记都丢失了。
    # 回放该结果会再次展示旧审阅，跳过本轮刚确认的查询、归档或重提。
    if status == "partial" and record["stage"] == "creative.production" and video_recovery_active():
        dialog = (record["input_state"] or {}).get("dialog") or {}
        if dialog.get("phase") == "videos":
            return False
    return True


async def register_owner(conn, *, user_id: str):
    """Create the authenticated identity atomically with its first task."""
    validate_owner(user_id)
    insert = pg_insert if conn.dialect.name == "postgresql" else sqlite_insert
    await conn.execute(insert(users).values(user_id=user_id)
                       .on_conflict_do_nothing(index_elements=[users.c.user_id]))


class TaskRepository:
    """借用宿主的连接池；每次操作结束自动提交或回滚并归还连接。"""

    def __init__(self, database):
        """绑定共享数据库。

        :param database: 宿主负责关闭的数据库工具。
        """
        self.database = database

    async def get(self, session_id):
        """只读取明确标记为 PostgreSQL 的新任务。

        :param session_id: LangGraph 线程标识。
        """
        async with self.database.engine.connect() as conn:
            row = (await conn.execute(select(tasks).where(
                tasks.c.thread_id == session_id, tasks.c.storage_backend == "postgres",
            ))).mappings().first()
            return dict(row) if row else None

    async def create(self, session_id, request, mode, *, user_id: str):
        """在任何模型调用前登记根任务；禁止复用已有任务或线程。

        :param session_id: 唯一线程标识。
        :param request: 完整原始请求。
        :param mode: 执行位置 local 或 cloud。
        """
        try:
            async with self.database.engine.begin() as conn:
                await register_owner(conn, user_id=user_id)
                await conn.execute(tasks.insert().values(
                    id=request["task_id"], thread_id=session_id, request=request,
                    storage_backend="postgres", execution_mode=mode,
                    workflow_version=request.get("workflow_version"), status="pending",
                    user_id=user_id,
                ))
        except IntegrityError as exc:
            raise DuplicateTask("任务或线程已存在") from exc

    async def summary(self, session_id):
        """数据库投影摘要及产物名称；不取节点输入、完整结果或调用原文。"""
        columns = [c for c in tasks.c if c.name not in {"request", "result"}]
        columns += [tasks.c.request[key].label(f"request_{key}") for key in REQUEST_FIELDS]
        columns += [tasks.c.result[key].label(f"result_{key}") for key in RESULT_FIELDS]
        async with self.database.engine.connect() as conn:
            row = (await conn.execute(select(*columns).where(
                tasks.c.thread_id == session_id, tasks.c.storage_backend == "postgres",
            ))).mappings().first()
            if not row:
                return None
            result = dict(row)
            for source, keys in (("request", REQUEST_FIELDS), ("result", RESULT_FIELDS)):
                result[source] = {key: result.pop(f"{source}_{key}") for key in keys}
            if isinstance(result["result"].get("dialog"), dict):
                result["result"]["dialog"] = dialog_view(result["result"]["dialog"])
            # 只将 JSON 对象的键名送回应用。并行阶段尚未结算时也能发现已提交产物。
            if conn.dialect.name == "postgresql":
                keys_query = """
                    SELECT jsonb_object_keys(CASE WHEN jsonb_typeof(result)='object' THEN result ELSE '{}'::jsonb END)
                    FROM tasks WHERE id=:task_id
                    UNION SELECT jsonb_object_keys(output_update->'artifacts')
                    FROM task_stage_records WHERE task_id=:task_id
                    AND status NOT IN ('failed','cancelled','awaiting_input')
                    AND jsonb_typeof(output_update->'artifacts')='object'
                """
            else:
                keys_query = """
                    SELECT j.key FROM tasks t, json_each(t.result) j WHERE t.id=:task_id AND j.type!='null'
                    UNION SELECT j.key FROM task_stage_records s, json_each(s.output_update, '$.artifacts') j
                    WHERE s.task_id=:task_id AND s.status NOT IN ('failed','cancelled','awaiting_input')
                """
            result["artifact_keys"] = [key for key in (await conn.execute(
                text(keys_query), {"task_id": result["id"]},
            )).scalars() if key]
            counts = (await conn.execute(select(task_assets.c.kind, func.count(func.distinct(task_assets.c.resource_key))).where(
                task_assets.c.task_id == result["id"],
            ).group_by(task_assets.c.kind))).all()
            counts = dict(counts)
            result["media_counts"] = {"images": counts.get("image", 0), "videos": counts.get("video", 0)}
            return result

    async def request(self, session_id):
        """按需读取创建请求，避免与完整结果一同传输。"""
        async with self.database.engine.connect() as conn:
            return (await conn.execute(select(tasks.c.request).where(
                tasks.c.thread_id == session_id, tasks.c.storage_backend == "postgres",
            ))).scalar_one_or_none()

    async def result_field(self, session_id, key):
        """投影一个已落库的根结果字段，支持 Manager 产物和文本测试。"""
        async with self.database.engine.connect() as conn:
            return (await conn.execute(select(tasks.c.result[key]).where(
                tasks.c.thread_id == session_id, tasks.c.storage_backend == "postgres",
            ))).scalar_one_or_none()

    async def status(self, session_id):
        """事件轮询只读取根状态和版本，用于判断是否可以结束流。"""
        async with self.database.engine.connect() as conn:
            row = (await conn.execute(select(
                tasks.c.status, tasks.c.workflow_version, tasks.c.id.label("task_id"), tasks.c.user_id,
                tasks.c.request["kind"].label("kind"),
            ).where(tasks.c.thread_id == session_id, tasks.c.storage_backend == "postgres"))).mappings().first()
            return {**row, "request": {"kind": row["kind"]}} if row else None

    async def list(self, *, mode, running_only=False, exclude_text_tests=False, user_id=None):
        """返回指定执行位置的新任务摘要。

        :param mode: 宿主可管理的执行位置。
        :param running_only: 是否只返回运行中的任务。
        """
        columns = [c for c in tasks.c if c.name not in {"request", "result", "error_summary"}]
        query = select(*columns).where(tasks.c.storage_backend == "postgres", tasks.c.execution_mode == mode)
        if user_id is not None:
            query = query.where(tasks.c.user_id == validate_owner(user_id))
        if exclude_text_tests:
            query = query.where(
                (func.coalesce(tasks.c.request["kind"].as_string(), "") != "single_step")
                | (func.coalesce(tasks.c.request["step"].as_string(), "") != "debug.text")
            )
        if running_only:
            query = query.where(tasks.c.status == "running")
        else:
            query = query.limit(100)
        async with self.database.engine.connect() as conn:
            return [dict(r) for r in (await conn.execute(query.order_by(tasks.c.updated_at.desc()))).mappings()]

    async def settle(self, session_id, status, result, *, chat_message=None):
        """由任务服务更新根任务状态，模型调用不参与根状态竞争。

        :param session_id: 目标线程。
        :param status: 当前总体状态。
        :param result: 当前结果投影或 None。
        """
        async with self.database.engine.begin() as conn:
            statement = update(tasks).where(
                tasks.c.thread_id == session_id, tasks.c.storage_backend == "postgres",
            ).values(status=status, result=result, error_summary=(result or {}).get("error"), updated_at=func.now())
            media_failure = status in {"error", "failed"} and (result or {}).get("media_error")
            if not chat_message and not media_failure and status not in {"completed", "awaiting_input"}:
                await conn.execute(statement)
                return
            # 只用本次 UPDATE 的真实归属和配置；状态与可见消息一起提交或一起回滚。
            row = (await conn.execute(statement.returning(
                tasks.c.id, tasks.c.user_id, tasks.c.request["production"].label("production"),
            ))).mappings().one()
            message = chat_message or notice_message(row["id"], status, result, row["production"])
            if message:
                await append_message(conn, user_id=row["user_id"], session_id=public_session(session_id),
                                     task_id=row["id"], **message)

    async def begin_stage(self, record):
        """串行分配同一阶段的版本号，识别已提交输出的检查点回放。

        :param record: 含输入、执行键和阶段信息的开始记录。
        """
        async with stage_transaction(self.database.engine, record) as (conn, timing):
            timing.step("lock_task")
            await conn.execute(select(tasks.c.id).where(tasks.c.id == record["task_id"]).with_for_update())
            timing.step("lookup_stage")
            old = (await conn.execute(select(stages).where(
                stages.c.task_id == record["task_id"], stages.c.execution_key == record["execution_key"],
            ).order_by(stages.c.attempt.desc()))).mappings().first()
            if old and old["id"] == record.get("id") and old["status"] == "running":
                return dict(old), False  # 开始事务已提交但响应丢失，同一次存储重试。
            if old and _can_replay(old):
                timing.identify(old)
                timing.step("replay_stage")
                await conn.execute(update(stages).where(stages.c.id == old["id"]).values(
                    replay_count=stages.c.replay_count + 1,
                ))
                return dict(old), True
            if old and old["status"] == "running":
                raise SessionConflict("上次节点执行结果尚未确认；请先核对阶段记录，不会自动重复提交生成请求。")
            timing.step("next_attempt")
            attempt = (await conn.execute(select(func.max(stages.c.attempt)).where(
                stages.c.task_id == record["task_id"], stages.c.stage == record["stage"],
                stages.c.unit_key == record["unit_key"],
            ))).scalar_one() or 0
            record = {"id": uuid4(), **record, "attempt": attempt + 1}
            timing.identify(record)
            timing.step("insert_stage")
            await conn.execute(stages.insert().values(**record))
            namespace = (record.get("input_checkpoint") or {}).get("checkpoint_ns", "")
            phase = namespace.split(":", 1)[0] if namespace else record["stage"]
            timing.step("update_task")
            await conn.execute(update(tasks).where(tasks.c.id == record["task_id"]).values(
                current_stage=phase, updated_at=func.now(),
            ))
            return record, False

    async def finish_stage(self, record, assets=()):
        """在同一事务中保存节点输出及稳定媒体索引；重复写入不增加版本。

        :param record: 同一阶段 UUID 的完成字段。
        :param assets: 从本节点输出提取的媒体索引。
        """
        async with stage_transaction(self.database.engine, record) as (conn, timing):
            timing.step("lock_task")
            await conn.execute(select(tasks.c.id).where(tasks.c.id == record["task_id"]).with_for_update())
            timing.step("update_stage")
            # 输入快照、执行键和检查点由开始事务保存。收尾只写结果，避免再次传输整份 input_state。
            # 显式写入空值，确保失败兜底能清除上一次提交结果不明时可能已落库的输出。
            await conn.execute(update(stages).where(
                stages.c.id == record["id"], stages.c.task_id == record["task_id"],
            ).values(
                status=record["status"], output_update=record.get("output_update"),
                finished_at=record.get("finished_at"), duration_ms=record.get("duration_ms"),
                error_type=record.get("error_type"), error_message=record.get("error_message"),
            ))
            timing.step("index_assets")
            for asset in assets:
                existing = (await conn.execute(select(task_assets.c.id).where(
                    task_assets.c.stage_record_id == record["id"],
                    task_assets.c.kind == asset["kind"], task_assets.c.resource_key == asset["resource_key"],
                ))).first()
                if existing:
                    continue
                version = (await conn.execute(select(func.max(task_assets.c.version)).where(
                    task_assets.c.task_id == record["task_id"], task_assets.c.kind == asset["kind"],
                    task_assets.c.resource_key == asset["resource_key"],
                ))).scalar_one() or 0
                await conn.execute(task_assets.insert().values(
                    **asset, task_id=record["task_id"], stage_record_id=record["id"], version=version + 1,
                ))

    async def video_evidence_rows(self, task_id: str) -> list[dict]:
        """按段取最后一次执行，保留失败或未完成记录，避免旧的成功结果覆盖本轮状态。"""
        # 父节点写入失败时子节点可能已独立提交。只取视频子节点的输入与回执，
        # 不反序列化整章状态，也不在 SQL 层把不同制作版本的成功记录拼在一起。
        latest = select(
            stages.c.id,
            func.row_number().over(
                partition_by=stages.c.unit_key,
                order_by=(stages.c.started_at.desc(), stages.c.attempt.desc()),
            ).label("seq"),
        ).where(stages.c.task_id == task_id, stages.c.stage == "video_generation").subquery()
        query = select(
            stages.c.unit_key, stages.c.started_at, stages.c.status,
            stages.c.input_state["video_job"].label("job"),
            stages.c.output_update["artifacts"].label("artifacts"),
        ).join(latest, stages.c.id == latest.c.id).where(latest.c.seq == 1).order_by(stages.c.started_at)
        async with self.database.engine.connect() as conn:
            rows = (await conn.execute(query)).mappings().all()
        return [
            {
                "unit_key": r["unit_key"], "started_at": r["started_at"], "status": r["status"],
                "input_state": {"video_job": r["job"]},
                "output_update": {"artifacts": r["artifacts"] or {}},
            }
            for r in rows
        ]

    async def abandon_unfinished(self, task_id):
        """用户主动重试时结束未确认的旧尝试，允许失败节点建立新版本。

        :param task_id: 已由服务确认停止运行的任务；此方法不提供跨进程执行排他。
        """
        async with self.database.engine.begin() as conn:
            await conn.execute(update(stages).where(
                stages.c.task_id == task_id, stages.c.status == "running",
            ).values(status="failed", output_update=None, finished_at=func.now(),
                     error_type="UnconfirmedStorageResult", error_message="上次执行结果未确认；用户已主动重试。"))

    async def checkpoint_committed(self, record_ids, ref):
        """仅在官方 saver 确认提交后回填输出检查点，保留第一次关联。

        :param record_ids: 已进入检查点 state 或 task pending writes 的阶段 UUID。
        :param ref: 已确认保存的检查点引用；task 输出额外记录 task_id 和 channel。
        """
        ids = [UUID(str(value)) for value in record_ids]
        if not ids:
            return
        async with self.database.engine.begin() as conn:
            await conn.execute(update(stages).where(stages.c.id.in_(ids), stages.c.output_checkpoint.is_(None)).values(output_checkpoint=ref))

    async def records(self, task_id, *, stage=None, limit=50, offset=0):
        """分页查询阶段摘要，完整输入输出仅在详情接口返回。

        :param task_id: 已由服务解析归属的根任务。
        :param stage: 可选阶段筛选。
        :param limit: 每页 1 至 100 条。
        :param offset: 非负偏移。
        """
        columns = [c for c in stages.c if c.name not in {"input_state", "output_update"}]
        query = select(*columns).where(stages.c.task_id == task_id)
        if stage:
            query = query.where(stages.c.stage == stage)
        async with self.database.engine.connect() as conn:
            return [dict(r) for r in (await conn.execute(query.order_by(stages.c.started_at, stages.c.id).limit(max(1, min(limit, 100))).offset(max(0, offset)))).mappings()]

    async def detail(self, task_id, record_id):
        """读取指定任务下的阶段详情、调用用量和媒体版本。

        :param task_id: 根任务标识。
        :param record_id: 阶段 UUID；不能跨任务读取。
        """
        try:
            record_id = UUID(str(record_id))
        except ValueError as exc:
            raise TaskNotFound("阶段记录不存在") from exc
        async with self.database.engine.connect() as conn:
            row = (await conn.execute(select(stages).where(stages.c.id == record_id, stages.c.task_id == task_id))).mappings().first()
            if not row:
                raise TaskNotFound("阶段记录不存在")
            calls = (await conn.execute(select(llm_calls).where(
                llm_calls.c.stage_record_id == record_id, llm_calls.c.task_id == task_id,
            ).order_by(llm_calls.c.started_at))).mappings().all()
            assets = (await conn.execute(select(task_assets).where(task_assets.c.stage_record_id == record_id, task_assets.c.task_id == task_id))).mappings().all()
            return {**dict(row), "calls": [dict(r) for r in calls], "assets": [dict(r) for r in assets]}

    async def latest_artifact(self, task_id, key):
        """读取最新已落库的正式 state 产物，包括尚未完成的并行分支。

        :param task_id: 根任务标识。
        :param key: state.artifacts 的原始键名。
        """
        async with self.database.engine.connect() as conn:
            rows = (await conn.execute(select(stages.c.output_update["artifacts"][key]).where(
                stages.c.task_id == task_id, stages.c.output_update.is_not(None),
                stages.c.status.not_in(["failed", "cancelled", "awaiting_input"]),
            ).order_by(stages.c.finished_at.desc()))).scalars()
            for artifact in rows:
                if artifact is not None:
                    return artifact
        return None
