"""字幕 Agent 的最小运行依赖，不继承包含创作记录的 TaskContext。"""

from dataclasses import dataclass
from typing import Any

from chain_parallelism.llm_gateway.params import StepParams
from chain_parallelism.observability.reporter import RunReporter


@dataclass(frozen=True)
class SrtWorkerDeps:
    """可共享模型传输与审计设施，但没有创作会话、媒体生成或 ASR 提交能力。"""

    model: Any
    params: StepParams
    reporter: RunReporter
