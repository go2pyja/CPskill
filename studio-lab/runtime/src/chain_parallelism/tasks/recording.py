"""在图装配时统一包裹业务节点，保留原节点签名及业务行为。"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
from datetime import UTC, datetime
from time import perf_counter
from urllib.parse import urlsplit
from uuid import uuid4

from langchain_core.runnables import RunnableConfig
from langchain_core.runnables.config import merge_configs
from langgraph.errors import GraphInterrupt
from langgraph.graph import StateGraph
from langgraph.runtime import Runtime
from langgraph.types import StreamWriter

from chain_parallelism.infrastructure.storage import storage_write

logger = logging.getLogger(__name__)
CANCEL_CLEANUP_SECONDS = 5.0


def json_value(value):
    """复制可持久化的数据，避免后续节点修改原字典。

    :param value: JSON 或含 Pydantic / 消息对象的数据。
    """
    def encode(item):
        """转换额外对象。

        :param item: 待转换对象。
        """
        return item.model_dump(mode="json") if hasattr(item, "model_dump") else str(item)
    return json.loads(json.dumps(value, ensure_ascii=False, default=encode))


def identity(name, state, config):
    """解析显式业务身份或单个媒体工具的执行单元。

    :param name: 图节点名称。
    :param state: 节点实际输入。
    :param config: LangGraph 运行配置。
    """
    explicit = (config.get("metadata") or {}).get("stage_identity")
    if explicit:
        return explicit["stage"], explicit["unit"]
    if "image_job" in state and name == "generate":
        job = state["image_job"]
        return "image_generation", job.get("asset_id") or job["resource_id"]
    if "video_job" in state and name == "generate":
        return "video_generation", state["video_job"]["segment"]["segment_id"]
    if name == "single_step":
        return (config.get("metadata") or {}).get("debug_step", "single_step"), "debug"
    return name, "default"


def media_assets(output):
    """登记叶节点生成资产及上传原图，避免汇总时重复登记生成资产。

    :param output: 本节点返回的 state 增量。
    """
    artifacts = output.get("artifacts") or {}
    rows = dict(artifacts)
    # 上传图直接复用源资源，由汇总阶段登记。
    for image in artifacts.get("media_worker", {}).get("resources", []):
        if image.get("source_type") == "uploaded":
            rows.setdefault("image_" + image["asset_id"], image)
    for key, item in rows.items():
        if not isinstance(item, dict):
            continue
        kind = "final_video" if key == "video_concat" else "image" if key.startswith("image_") else "video" if key.startswith("video_") and item.get("segment_id") else None
        # A composite node carries its recorded children's output for recovery.
        # Their generated assets already belong to the child stage records;
        # only direct uploads and the composite's own final video belong here.
        if output.get("stage_record_refs") and (
            kind == "video" or (kind == "image" and item.get("source_type") != "uploaded")
        ):
            continue
        uri = item.get("s3_url") or (item.get("output_uri") if kind == "final_video" else None)
        if not kind or not uri:
            continue
        parsed = urlsplit(uri)
        if parsed.scheme != "s3" and (parsed.query or parsed.scheme != "https"):
            continue
        yield {
            "kind": kind, "resource_key": item.get("asset_id") or item.get("segment_id") or key,
            "storage_uri": uri, "details": {k: v for k, v in item.items() if k not in {"https_url", "video_url"}},
        }


def output_status(output, state):
    """识别节点主动返回的失败、部分完成和复用，不只判断 Python 异常。

    :param output: 节点增量。
    :param state: 原输入，用于辨别已有产物复用。
    """
    status = output.get("last_status")
    if status in {"blocked", "partial", "cancelled"}:
        return status
    artifacts = output.get("artifacts") or {}
    for key, value in artifacts.items():
        if key.startswith("failure_"):
            return "failed"
        if isinstance(value, dict):
            if value.get("status") in {"failed", "cancelled", "unknown", "pending", "running", "blocked", "needs_review"}:
                return "partial" if value["status"] in {"pending", "running", "unknown"} else value["status"]
            if value.get("error") or value.get("errors"):
                return "partial"
    if artifacts and all((state.get("artifacts") or {}).get(k) == v for k, v in artifacts.items()):
        return "reused"
    return "succeeded"


class StageRecorder:
    """节点执行前登记，执行后保存增量；持久化重试绝不再次调用节点。"""

    def __init__(self, repository, task_id):
        """绑定任务范围。

        :param repository: 阶段仓储。
        :param task_id: 所属根任务。
        """
        self.repository, self.task_id = repository, task_id

    async def invoke(self, name, state, config, call):
        """记录一次业务节点执行，并给内部模型调用传入阶段 UUID。

        :param name: 节点名称。
        :param state: 实际节点输入。
        :param config: 原运行配置。
        :param call: 接收增强配置并调用原节点的函数。
        """
        stage, unit = identity(name, state, config)
        inputs = json_value({k: v for k, v in state.items() if k != "stage_record_refs"})
        digest = hashlib.sha256(json.dumps(inputs, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        configurable = config.get("configurable") or {}
        ref = {key: str(configurable[key]) for key in ("thread_id", "checkpoint_ns", "checkpoint_id") if configurable.get(key) is not None}
        task_key = configurable.get("__pregel_task_id") or (config.get("metadata") or {}).get("langgraph_step")
        execution_key = hashlib.sha256(f"{ref.get('checkpoint_ns', '')}|{task_key}|{stage}|{unit}|{digest}".encode()).hexdigest()
        beginning = {
            "id": uuid4(),
            "task_id": self.task_id, "stage": stage, "unit_key": unit,
            "execution_key": execution_key, "input_digest": digest, "input_state": inputs,
            "input_checkpoint": ref, "status": "running", "started_at": datetime.now(UTC),
        }
        record, replay = await storage_write(
            lambda: self.repository.begin_stage(beginning), backend="postgres", name="begin_stage",
        )
        record_id = str(record["id"])
        if replay:
            return {**record["output_update"], "stage_record_refs": {
                **record["output_update"].get("stage_record_refs", {}), record_id: record_id,
            }}
        started = perf_counter()
        output = None
        error = None
        try:
            output = await call(merge_configs(config, {"metadata": {"stage_record_id": record_id}}))
            record["status"] = output_status(output, inputs)
            record["output_update"] = json_value(output)
            return {**output, "stage_record_refs": {
                **output.get("stage_record_refs", {}), record_id: record_id,
            }}
        except GraphInterrupt as exc:
            error = exc
            record.update(status="awaiting_input", output_update={"interrupts": json_value([i.value for i in exc.args[0]])})
            raise
        except BaseException as exc:
            error = exc
            from chain_parallelism.execution import UnitFailed
            if isinstance(exc, UnitFailed):
                output = exc.output
                record["output_update"] = json_value(output)
            record.update(status="cancelled" if isinstance(exc, asyncio.CancelledError) else "failed", error_type=type(exc).__name__, error_message=str(exc)[:1200])
            raise
        finally:
            record.update(finished_at=datetime.now(UTC), duration_ms=int((perf_counter() - started) * 1000))
            cancelled = isinstance(error, asyncio.CancelledError)
            try:
                # 取消时同时限制单次事务和整体清理，避免受 shield 保护的写入继续等待 30 秒。
                write = storage_write(
                    lambda: self.repository.finish_stage(record, list(media_assets(output or {}))),
                    backend="postgres", name="finish_stage",
                    timeout=CANCEL_CLEANUP_SECONDS if cancelled else None,
                )
                if cancelled:
                    await asyncio.wait_for(write, CANCEL_CLEANUP_SECONDS)
                else:
                    await write
            except Exception as exc:
                if cancelled:
                    logger.error("取消节点的结果未保存 stage_record_id=%s", record_id)
                else:
                    # 写入确认丢失也不能向下游发布成功。失败标记仅尽力保存，绝不暂存输出。
                    record.update(status="failed", output_update=None, error_type=type(exc).__name__,
                                  error_message=str(exc)[:1200])
                    try:
                        await storage_write(lambda: self.repository.finish_stage(record),
                                            backend="postgres", name="fail_stage", attempts=1)
                    except Exception:
                        logger.error("阶段失败标记未保存 stage_record_id=%s", record_id)
                    raise


def recorded_node(name, action, *, record_stage=None, record_unit=None):
    """为普通业务函数创建保留 LangGraph 参数注入的包装器。

    :param name: 节点名称。
    :param action: 原同步或异步节点函数。
    """
    parameters = inspect.signature(action).parameters

    async def wrapped(state: dict, runtime: Runtime, writer: StreamWriter, config: RunnableConfig):
        """读取运行依赖中的记录器，关闭开关时直接委托原节点。

        :param state: 节点 state。
        :param runtime: LangGraph 运行依赖。
        :param writer: 事件写入器。
        :param config: 调用配置。
        """
        if record_stage:
            unit = record_unit(state) if callable(record_unit) else (record_unit or "default")
            stage = record_stage(state) if callable(record_stage) else record_stage
            config = merge_configs(config, {"metadata": {"stage_identity": {"stage": stage, "unit": unit}}})
        async def call(actual_config):
            """按原函数参数调用节点。

            :param actual_config: 含阶段追踪信息的配置。
            """
            values = {"runtime": runtime, "writer": writer, "config": actual_config}
            result = action(state, **{k: v for k, v in values.items() if k in parameters})
            return await result if inspect.isawaitable(result) else result
        reporter = getattr(runtime.context, "reporter", None)
        recorder = getattr(reporter, "stage_recorder", None)
        return await recorder.invoke(name, state, config, call) if recorder else await call(config)
    return wrapped


class RecordedStateGraph(StateGraph):
    """只包装业务叶节点，编译后的子图仍使用原生 LangGraph 执行。"""

    def add_node(self, node, action=None, **kwargs):
        """在图装配时插入单一记录边界。

        :param node: 节点名称。
        :param action: 业务函数或编译后的子图。
        :param kwargs: 原生 add_node 参数。
        """
        record = kwargs.pop("record", True)
        if record and isinstance(node, str) and inspect.isfunction(action):
            action = recorded_node(node, action, record_stage=kwargs.pop("record_stage", None), record_unit=kwargs.pop("record_unit", None))
        return super().add_node(node, action, **kwargs)
