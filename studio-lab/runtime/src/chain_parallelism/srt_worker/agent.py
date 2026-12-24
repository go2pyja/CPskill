"""单步骤字幕校对：每次从明确证据建立新会话，最多使用公共调用器的一轮纠错。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from langchain_core.runnables import RunnableConfig

from chain_parallelism.llm_gateway.structured import structured_call
from chain_parallelism.srt_worker.deps import SrtWorkerDeps
from chain_parallelism.subtitles.schema import SubtitleDocument, SubtitleEvidence, SubtitlePlan
from chain_parallelism.subtitles.validation import validate_plan

# 第 2 版采用符合 Responses strict 规则的出站 schema；不复用第 1 版未知请求。
WORKER_VERSION = 2


def _system_prompt() -> str:
    """随包读取专属提示词；不读取创作 Guide、Skill 或当前任务的消息历史。"""
    return Path(__file__).with_name("system.md").read_text(encoding="utf-8").replace("\r\n", "\n")


def prompt_digest() -> str:
    """提示词变化影响字幕校对复用身份，不改变上游图片或视频的身份。"""
    return hashlib.sha256(_system_prompt().encode("utf-8")).hexdigest()


def worker_contract() -> dict[str, str | int]:
    """向宿主公开可持久化的协议版本，审计记录不包含模型客户端或凭据。"""
    schemas = {"evidence": SubtitleEvidence.model_json_schema(),
               "plan": SubtitlePlan.model_json_schema(), "document": SubtitleDocument.model_json_schema()}
    body = json.dumps(schemas, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {"version": WORKER_VERSION, "prompt_digest": prompt_digest(),
            "schema_digest": hashlib.sha256(body.encode("utf-8")).hexdigest()}


async def review_subtitles(
    evidence: SubtitleEvidence,
    *,
    deps: SrtWorkerDeps,
    instructions: str = "",
    writer: Any,
    config: RunnableConfig,
) -> SubtitleDocument:
    """校对最小字幕证据并返回工程，不保存文件或触发媒体任务。

    第一版只做一次独立交互；有限纠错由 structured_call 统一计量，
    不叠加图层重试、不接受外部历史或完整 Creative 状态。
    """
    if not isinstance(evidence, SubtitleEvidence):
        raise TypeError("字幕校对必须接收已规范化的 SubtitleEvidence。")
    if not isinstance(instructions, str):
        raise TypeError("字幕编辑要求必须是文本。")
    # 无语音没有可校对的内容，不向模型提交空任务。
    if not evidence.units:
        return validate_plan(SubtitlePlan(cues=[]), evidence)

    document: SubtitleDocument | None = None

    def validate(plan: SubtitlePlan) -> SubtitlePlan:
        """业务校验失败会进入同一个调用器的一轮纠错，不静默重写模型结果。"""
        nonlocal document
        document = validate_plan(plan, evidence)
        return plan

    await structured_call(
        model=deps.model,
        params=deps.params,
        schema=SubtitlePlan,
        system=_system_prompt(),
        payload={"instructions": instructions, "evidence": evidence.model_dump(mode="json")},
        reporter=deps.reporter,
        stage="srt_worker",
        step="review",
        writer=writer,
        config=config,
        validate=validate,
        correction_retry=True,
        correction_instructions=(
            "只修正反馈指出的字幕协议或校对问题。保持 ASR 单位完整、连续、按序覆盖；"
            "时间仍由来源单位决定，不添加时间字段，不为通过校验而编写新对白。"
        ),
    )
    if document is None:
        raise RuntimeError("字幕校对调用没有产生已验证的工程。")
    return document
