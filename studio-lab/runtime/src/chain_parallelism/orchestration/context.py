"""Host dependencies shared by IFC and deterministic task execution."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict

from chain_parallelism.config import Settings, get_settings
from chain_parallelism.infrastructure.s3 import S3ArtifactStore
from chain_parallelism.observability.reporter import RunReporter
from chain_parallelism.web_search.client import WebSearchService

STAGE_NAME = "creative"


class TaskContext(BaseModel):
    """Live services stay outside the checkpoint's serializable task state."""

    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True)

    task_id: str
    project_id: str
    run_id: str
    records: dict[str, Any]
    output_language: str = "zh-Hans"
    reporter: RunReporter
    report_profile: str
    stage: str = STAGE_NAME
    web_search: WebSearchService | None = None


def build_task_context(
    task_id: str,
    *,
    records: Mapping[str, Any],
    project_id: str,
    run_id: str,
    settings: Settings | None = None,
    report_profile: str | None = None,
    output_language: str = "zh-Hans",
    reporter: RunReporter | None = None,
    store: S3ArtifactStore | None = None,
    log_id: str | None = None,
) -> TaskContext:
    """装配任务标识、原文副本和报告器，返回本次执行使用的依赖上下文。

    新建与恢复都可调用；已有报告器优先复用，否则根据配置创建。
    此处不构建模型、不修改图状态，活跃服务对象也不写入检查点。
    """
    resolved = settings or get_settings()
    profile = report_profile or resolved.log_report_profile
    return TaskContext(
        task_id=task_id,
        project_id=project_id,
        run_id=run_id,
        records=dict(records),
        output_language=output_language,
        report_profile=profile,
        reporter=reporter or RunReporter.from_settings(
            task_id=task_id, stage=STAGE_NAME, settings=resolved,
            profile_name=profile, store=store, log_id=log_id,
        ),
    )
