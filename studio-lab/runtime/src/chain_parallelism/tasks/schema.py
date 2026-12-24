"""会话、任务、媒体产物和模型调用的业务表；流程检查点由 LangGraph 单独维护。"""

from uuid import uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    column,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB

metadata = MetaData()
json_type = JSON().with_variant(JSONB(), "postgresql")
users = Table(
    "users", metadata,
    Column("user_id", Text, primary_key=True),
    CheckConstraint("length(user_id) BETWEEN 1 AND 1024", name="ck_user_id_length"),
    CheckConstraint(~column("user_id").regexp_match("[^!-~]|,"), name="ck_user_id_alphabet"),
)

chat_sessions = Table(
    "chat_sessions", metadata,
    Column("session_id", String(200), primary_key=True),
    Column("user_id", Text, ForeignKey("users.user_id"), nullable=False),
    Column("title", String(64), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("length(session_id) BETWEEN 1 AND 200", name="ck_chat_session_id"),
    comment="开拍前即创建，归属与任务、控制台登录会话相互独立",
)
Index("ix_chat_sessions_owner_updated", chat_sessions.c.user_id, chat_sessions.c.updated_at, chat_sessions.c.session_id)

chat_messages = Table(
    "chat_messages", metadata,
    Column("id", BigInteger().with_variant(Integer, "sqlite"), Identity(always=True), primary_key=True),
    Column("session_id", String(200), ForeignKey("chat_sessions.session_id"), nullable=False),
    Column("message_id", String(384), nullable=False, comment="同一会话内的稳定幂等键"),
    Column("task_id", Text, nullable=True, comment="可为预留或临时任务，不要求 tasks 已有对应行"),
    Column("role", String(16), nullable=False),
    Column("kind", Text, nullable=False),
    Column("content", Text, nullable=False),
    Column("attachments", json_type, nullable=False, server_default="[]", comment="发送时的附件版本快照"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("stage", Text, nullable=True),
    UniqueConstraint("session_id", "message_id", name="uq_chat_message"),
    CheckConstraint("length(message_id) BETWEEN 1 AND 384", name="ck_chat_message_id"),
    CheckConstraint("role IN ('user', 'assistant')", name="ck_chat_message_role"),
    CheckConstraint("jsonb_typeof(attachments) = 'array'", name="ck_chat_attachments").ddl_if(dialect="postgresql"),
    CheckConstraint("json_type(attachments) = 'array'", name="ck_chat_attachments").ddl_if(dialect="sqlite"),
    comment="用户与助手的历史消息；只追加，重试不覆盖正文或附件",
)
Index("ix_chat_messages_session_id", chat_messages.c.session_id, chat_messages.c.id)
Index("ix_chat_messages_task_id", chat_messages.c.task_id, chat_messages.c.id)

tasks = Table(
    "tasks", metadata,
    Column("id", Text, primary_key=True, comment="业务 task_id"),
    Column("user_id", Text, ForeignKey("users.user_id"), nullable=False),
    Column("thread_id", Text, nullable=True, unique=True, comment="LangGraph 线程/会话标识"),
    Column("status", String(40), nullable=False, server_default="pending", comment="任务总体状态"),
    Column("current_stage", Text, nullable=True, comment="展示用总体阶段，不作为恢复位置"),
    Column("error_summary", Text, nullable=True, comment="任务级错误摘要"),
    Column("storage_backend", String(24), nullable=True, comment="postgres 为新任务；NULL 保留旧存储"),
    Column("execution_mode", String(16), nullable=True, comment="任务实际执行位置 local / cloud"),
    Column("workflow_version", Text, nullable=True),
    Column("request", json_type, nullable=True, comment="创建时的完整请求；恢复以 checkpoint 为准"),
    Column("result", json_type, nullable=True, comment="查询用最终结果投影"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    comment="根任务；用户归属、总体状态与流程线程映射",
)
Index("ix_tasks_owner_created", tasks.c.user_id, tasks.c.created_at)
Index("ix_tasks_status_updated", tasks.c.status, tasks.c.updated_at)

task_stage_records = Table(
    "task_stage_records", metadata,
    Column("id", Uuid, primary_key=True, default=uuid4),
    Column("task_id", Text, ForeignKey("tasks.id"), nullable=False),
    Column("stage", Text, nullable=False),
    Column("unit_key", Text, nullable=False, server_default="default", comment="段、外观、图片资产或生成单元；普通阶段为 default"),
    Column("attempt", Integer, nullable=False),
    Column("execution_key", Text, nullable=False, comment="LangGraph 节点任务与输入指纹；用于识别回放"),
    Column("input_digest", String(64), nullable=False),
    Column("status", String(32), nullable=False),
    Column("input_state", json_type, nullable=False, comment="节点实际收到的 state，包含并行分发的局部输入"),
    Column("output_update", json_type, nullable=True, comment="实际写入 state 的增量，含正式产物和审查信息"),
    Column("input_checkpoint", json_type, nullable=True),
    Column("output_checkpoint", json_type, nullable=True, comment="仅在检查点提交后回填，不等同于节点返回"),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True), nullable=True),
    Column("duration_ms", BigInteger, nullable=True),
    Column("error_type", Text, nullable=True),
    Column("error_message", Text, nullable=True),
    Column("replay_count", Integer, nullable=False, server_default="0"),
    UniqueConstraint("task_id", "id"),
    UniqueConstraint("task_id", "stage", "unit_key", "attempt", name="uq_stage_attempt"),
    CheckConstraint("attempt > 0", name="ck_stage_attempt"),
    comment="每个阶段执行的完整记录；并行分支和每个生成单元分别记账",
)
Index("ix_stage_execution", task_stage_records.c.task_id, task_stage_records.c.execution_key)
Index("ix_stage_task_started", task_stage_records.c.task_id, task_stage_records.c.started_at)

task_assets = Table(
    "task_assets", metadata,
    Column("id", Uuid, primary_key=True, default=uuid4),
    Column("task_id", Text, ForeignKey("tasks.id"), nullable=False),
    Column("stage_record_id", Uuid, nullable=True),
    ForeignKeyConstraint(["task_id", "stage_record_id"], ["task_stage_records.task_id", "task_stage_records.id"]),
    Column("kind", String(24), nullable=False, comment="image / video / final_video"),
    Column("resource_key", Text, nullable=False, comment="图片资产或视频段标识"),
    Column("version", Integer, nullable=False, server_default="1"),
    Column("storage_uri", Text, nullable=False, comment="稳定对象位置；不存临时签名 URL"),
    Column("checkpoint_ref", json_type, nullable=True, comment="关联的 thread_id、namespace、checkpoint_id"),
    Column("details", json_type, nullable=True, comment="分辨率、时长等媒体信息"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("task_id", "kind", "resource_key", "version", name="uq_task_asset_version"),
    CheckConstraint("version > 0", name="ck_task_asset_version"),
    CheckConstraint("kind IN ('image', 'video', 'final_video')", name="ck_task_asset_kind"),
    comment="图片、段视频和成片的可查询产物索引",
)

llm_calls = Table(
    "llm_calls", metadata,
    Column("id", Uuid, primary_key=True, comment="调用发起前生成，重复落库复用同一 UUID"),
    Column("task_id", Text, ForeignKey("tasks.id"), nullable=False),
    Column("stage_record_id", Uuid, nullable=True),
    ForeignKeyConstraint(["task_id", "stage_record_id"], ["task_stage_records.task_id", "task_stage_records.id"]),
    Column("request_uri", Text, nullable=True),
    Column("response_uri", Text, nullable=True),
    Column("archive_status", String(24), nullable=True, comment="pending 为调用中 / archived / failed；NULL 为旧记录"),
    Column("stage", Text, nullable=False),
    Column("step", Text, nullable=False, comment="具体调用名，含镜头/批次/检索阶段"),
    Column("model", Text, nullable=False),
    Column("protocol", String(40), nullable=True),
    Column("model_params", json_type, nullable=True),
    Column("status", String(24), nullable=False, server_default="running"),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True), nullable=True),
    Column("call_duration_ms", BigInteger, nullable=True, comment="模型调用端到端耗时，不含数据库写入"),
    Column("input_tokens", BigInteger, nullable=True, comment="输入 token；NULL 表示未知"),
    Column("output_tokens", BigInteger, nullable=True, comment="输出 token；NULL 表示未知"),
    Column("total_tokens", BigInteger, nullable=True),
    Column("cache_read_tokens", BigInteger, nullable=True, comment="输入中的缓存读取分项"),
    Column("cache_creation_tokens", BigInteger, nullable=True, comment="输入中的缓存写入分项"),
    Column("reasoning_tokens", BigInteger, nullable=True, comment="输出中的推理分项"),
    Column("usage_status", String(24), nullable=False, server_default="unknown"),
    Column("usage_details", json_type, nullable=True, comment="完整可用的 usage 元数据，不含提示词或响应正文"),
    Column("provider_response_id", Text, nullable=True),
    Column("trace_run_id", Text, nullable=True),
    Column("checkpoint_ref", json_type, nullable=True),
    Column("error_type", Text, nullable=True),
    Column("error_message", Text, nullable=True),
    CheckConstraint("status IN ('running', 'succeeded', 'failed', 'cancelled')", name="ck_llm_call_status"),
    CheckConstraint("usage_status IN ('unknown', 'partial', 'reported')", name="ck_llm_usage_status"),
    *[CheckConstraint(f"{key} >= 0", name=f"ck_llm_{key}") for key in (
        "call_duration_ms", "input_tokens", "output_tokens", "total_tokens", "cache_read_tokens",
        "cache_creation_tokens", "reasoning_tokens",
    )],
    comment="一次应用级模型调用一行；纠错/显式重试分别计量，不重复累加运行汇总",
)
Index("ix_llm_calls_task_stage_started", llm_calls.c.task_id, llm_calls.c.stage, llm_calls.c.started_at)
Index("ix_llm_calls_model_started", llm_calls.c.model, llm_calls.c.started_at)
