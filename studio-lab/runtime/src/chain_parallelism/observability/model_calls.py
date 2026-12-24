"""独立模型调用计量；保留原有报告格式，由注入的仓储负责持久化。"""

from __future__ import annotations

import asyncio
import copy
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from time import perf_counter
from typing import Any, Protocol
from uuid import UUID, uuid4

from chain_parallelism.infrastructure.storage import (
    DATABASE_WRITE_TIMEOUT_SECONDS,
    StorageError,
    storage_write,
)

logger = logging.getLogger(__name__)
CLOSE_TIMEOUT_SECONDS = 5.0


class CallRepository(Protocol):
    """模型调用记录的异步持久化边界。"""

    async def start(self, record: dict, thread_id: str | None) -> None:
        """提交调用开始记录。

        :param record: 尚未发起模型请求的调用信息。
        :param thread_id: 所属流程线程，可为空。
        """
        ...

    async def finish(self, record: dict) -> None:
        """幂等更新调用结果。

        :param record: 含同一调用 UUID 的完整结果。
        """
        ...

    async def close(self) -> None:
        """释放仓储持有的数据库资源。"""
        ...

    async def finish_task(self, task_id: str, status: str, error: str | None) -> None:
        """同步任务最终状态。

        :param task_id: 根任务标识。
        :param status: 最终状态。
        :param error: 可选的错误摘要。
        """
        ...


def usage_columns(message: Any) -> dict:
    """从响应提取可用的 token 分项；缺失值保留 NULL，细分项不重复加总。

    :param message: LangChain 消息，或调用失败时的 None。
    """
    metadata = getattr(message, "response_metadata", None) or {}
    usage = metadata.get("reported_usage", getattr(message, "usage_metadata", None))
    usage = copy.deepcopy(dict(usage)) if isinstance(usage, Mapping) else {}

    def count(value):
        """保留非负整数计数，拒绝将缺失或布尔值当作 token 数。

        :param value: 上游提供的候选计数。
        """
        return value if type(value) is int and value >= 0 else None

    inputs = usage.get("input_token_details") or {}
    outputs = usage.get("output_token_details") or {}
    inputs = inputs if isinstance(inputs, Mapping) else {}
    outputs = outputs if isinstance(outputs, Mapping) else {}
    columns = {name: count(usage.get(name)) for name in (
        "input_tokens", "output_tokens", "total_tokens",
    )}
    columns.update(
        cache_read_tokens=count(inputs.get("cache_read")),
        cache_creation_tokens=count(inputs.get("cache_creation")),
        reasoning_tokens=count(outputs.get("reasoning")),
    )
    known = [columns[name] is not None for name in ("input_tokens", "output_tokens", "total_tokens")]
    columns["usage_status"] = "reported" if all(known) else "partial" if any(
        value is not None for value in columns.values()
    ) else "unknown"
    columns["usage_details"] = usage or None
    columns["provider_response_id"] = metadata.get("response_id") or metadata.get("id")
    return columns


class ModelCallRecorder:
    """每次应用级模型调用生成独立 UUID，开始先落库，结果写入失败只重试数据库。"""

    def __init__(self, repository: CallRepository, *, store=None):
        """绑定仓储；结果只在当前调用内写入，不建立补写队列。

        :param repository: 本记录器拥有并负责关闭的调用仓储。
        """
        self.repository = repository
        self.store = store
        self.closed = False
        self._close_lock = asyncio.Lock()

    async def _persist(self, record: dict) -> None:
        """短时重试同一次调用的结果写入，耗尽预算后使所属阶段失败。

        :param record: 已完成调用的计量与归档索引。
        """
        # 已取消的模型调用只做限时清理，不延长退出等待。
        timeout = CLOSE_TIMEOUT_SECONDS if record["status"] == "cancelled" else DATABASE_WRITE_TIMEOUT_SECONDS
        await storage_write(lambda: self.repository.finish(record), backend="postgres",
                            name="finish_model_call", timeout=timeout)

    async def invoke(
        self, call: Callable[[str], Awaitable[Any]], *, task_id: str, stage: str,
        step: str, params: Mapping[str, Any], config: Mapping[str, Any],
        request: Any = None, partial: list | None = None,
    ) -> Any:
        """包裹一次模型请求，记录响应或异常以及端到端调用耗时。

        :param call: 接受调用 UUID 并发起请求的异步函数。
        :param task_id: 业务任务标识。
        :param stage: 所属业务阶段。
        :param step: 具体调用、批次或镜头名称。
        :param params: 不含认证信息的模型参数。
        :param config: LangGraph 调用配置，用于提取线程和输入检查点引用。
        """
        if self.closed or self._close_lock.locked():
            raise RuntimeError("模型计量器正在关闭或已关闭")
        configurable = config.get("configurable") or {}
        checkpoint_ref = {key: str(configurable[key]) for key in (
            "thread_id", "checkpoint_ns", "checkpoint_id",
        ) if configurable.get(key) is not None}
        call_id = uuid4()
        record = {
            "id": call_id, "task_id": task_id, "stage": stage, "step": step,
            "model": str(params.get("model") or "unknown"),
            "protocol": params.get("protocol"), "model_params": dict(params),
            "status": "running", "started_at": datetime.now(UTC),
            "trace_run_id": str(config["run_id"]) if config.get("run_id") else None,
            "checkpoint_ref": checkpoint_ref or None,
        }
        # 开始记录失败时尚未调用模型，可以安全地停止流程。
        stage_id = (config.get("metadata") or {}).get("stage_record_id")
        if stage_id:
            record["stage_record_id"] = UUID(stage_id)
        if self.store is not None:
            record["archive_status"] = "pending"
        await storage_write(
            lambda: self.repository.start(record, configurable.get("thread_id")),
            backend="postgres", name="start_model_call", timeout=DATABASE_WRITE_TIMEOUT_SECONDS,
        )
        started = perf_counter()
        reply = None
        model_error = None
        try:
            reply = await call(str(call_id))
            record["status"] = "succeeded"
        except BaseException as exc:
            model_error = exc
            record.update(
                status="cancelled" if isinstance(exc, asyncio.CancelledError) else "failed",
                error_type=type(exc).__name__, error_message=str(exc)[:600],
            )
        record.update(
            finished_at=datetime.now(UTC),
            call_duration_ms=int((perf_counter() - started) * 1000),
            **usage_columns(reply if reply is not None else (partial[-1] if partial else None)),
        )

        async def finish():
            """原文先归档，再提交索引；LLM 成功与归档失败分别记录。"""
            archive_error = None
            if self.store is not None:
                from chain_parallelism.tasks.archive import archive_call
                from chain_parallelism.tasks.recording import json_value
                payload = {
                    "request": json_value(request),
                    "response": {
                        "message": json_value(reply if reply is not None else (partial[-1] if partial else None)),
                        "complete": reply is not None, "status": record["status"],
                        "error_type": record.get("error_type"), "error_message": record.get("error_message"),
                    },
                }
                try:
                    await archive_call(self.store, record, payload)
                except Exception as exc:
                    record["archive_status"] = "failed"
                    archive_error = exc
            await self._persist(record)
            if archive_error is not None:
                raise archive_error

        try:
            if isinstance(model_error, asyncio.CancelledError):
                await asyncio.wait_for(finish(), CLOSE_TIMEOUT_SECONDS)
            else:
                await finish()
        except Exception as exc:
            if model_error is None or (isinstance(exc, StorageError) and not isinstance(model_error, asyncio.CancelledError)):
                raise
            logger.error("模型失败后的记录保存也失败 call_id=%s", call_id)
        if model_error is not None:
            raise model_error
        return reply

    async def close(self) -> None:
        """只关闭自有资源，不补写、不重发请求；关闭失败允许调用方再次清理。"""
        async with self._close_lock:
            if self.closed:
                return
            await asyncio.wait_for(self.repository.close(), CLOSE_TIMEOUT_SECONDS)
            self.closed = True

    async def finish_task(self, task_id: str, status: str, error: str | None) -> None:
        """更新任务摘要，写入故障不把已完成的模型工作重新执行。

        :param task_id: 根任务标识。
        :param status: 报告器的结束状态。
        :param error: 任务级错误摘要。
        """
        try:
            await asyncio.wait_for(
                self.repository.finish_task(task_id, "completed" if status == "ok" else status, error),
                CLOSE_TIMEOUT_SECONDS if status == "interrupted" else DATABASE_WRITE_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            logger.error("任务摘要写入失败 task_id=%s error_type=%s", task_id, type(exc).__name__)


def recorder_from_settings(settings, *, database=None, store=None, owner=None):
    """按显式开关装配数据库计量器；关闭时不导入数据库依赖或打开连接。

    :param settings: 项目配置，包含数据库地址与计量开关。
    :param database: 可选的服务共享数据库，记录器不负责关闭它。
    """
    if not settings.database_llm_calls_enabled:
        return None
    from chain_parallelism.infrastructure.db import DatabaseConfig, create_database
    from chain_parallelism.tasks.call_repository import SqlCallRepository

    owns_database = database is None
    if database is None:
        database = create_database(DatabaseConfig.from_settings(settings))
    return ModelCallRecorder(SqlCallRepository(database, owns_database=owns_database, owner=owner), store=store)
