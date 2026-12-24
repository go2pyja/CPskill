"""Validate the Runtime / CLI payload."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_serializer,
    model_validator,
)

from chain_parallelism.api_services.schemas import DEFAULT_BYTE_IMAGE_MODEL, LEGACY_BYTE_IMAGE_MODEL
from chain_parallelism.llm_gateway.params import StepParamOverride
from chain_parallelism.observability.profiles import PROFILES
from chain_parallelism.orchestration.clarification import ClarificationReply
from chain_parallelism.orchestration.review_contract import ReviewReply
from chain_parallelism.production import ProductionOptions
from chain_parallelism.prompting import freeze_prompts
from chain_parallelism.reference_images import (
    MAX_REFERENCES,
    ReferenceImage,
    SelectedPortrait,
    validate_selected_portraits,
    validate_task_references,
)
from chain_parallelism.video_concat.client import MAX_CLIPS, validate_urls
from chain_parallelism.video_concat.errors import ConcatConfigError
from chain_parallelism.workflow import WORKFLOW_VERSION

_RECORD_ID = "rec_01"


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def records_from_brief(text: str) -> dict[str, dict[str, Any]]:
    """把剧情文本包装为一条带接收时间的任务输入记录。

    调用方负责确认文本非空；返回记录会去掉文本首尾空白，并标记为用户的
    任务指令，供正式创作与文本测试复用。"""

    return {
        _RECORD_ID: {
            "raw_text": text.strip(),
            "received_at": _utc_now(),
            "content_role": "task_instruction",
            "attachment_refs": [],
            "supersedes_refs": [],
        }
    }


class ProducerRequest(BaseModel):
    """Validated IFC task request; historical names remain wire-compatible."""

    model_config = ConfigDict(extra="forbid")

    records: dict[str, dict[str, Any]]
    reference_images: list[ReferenceImage] = Field(default_factory=list)
    selected_portraits: list[SelectedPortrait] = Field(default_factory=list, max_length=MAX_REFERENCES)
    project_id: str = "proj_local"
    run_id: str = ""
    task_id: str = Field(default="")
    report_profile: str | None = None
    output_language: str = "zh-Hans"
    production: ProductionOptions = Field(default_factory=ProductionOptions)
    dialog_manager: StepParamOverride | None = Field(
        default=None, description="Optional episode V2 user-facing chat model override.",
    )
    workflow_version: Literal[WORKFLOW_VERSION] = WORKFLOW_VERSION
    execution_fingerprint: str = ""
    system_prompts: dict[str, str] = Field(default_factory=dict, validate_default=True)

    @model_serializer(mode="wrap")
    def serialize_request(self, handler):
        data = handler(self)
        if self.dialog_manager is None:
            data.pop("dialog_manager", None)
        if not self.selected_portraits:
            data.pop("selected_portraits", None)
        return data

    @model_validator(mode="after")
    def dialog_model_requires_episode_v2(self):
        if self.dialog_manager is not None and self.production.review_workflow != "episode_v2":
            raise ValueError("dialog_manager is supported for episode_v2 only")
        return self

    def with_manager_budget(self, tokens: int) -> ProducerRequest:
        """固定宿主实际采用的输出额度；不改写调用方显式指定的预算。"""
        if self.production.manager.max_completion_tokens is not None:
            return self
        manager = self.production.manager.model_copy(update={"max_completion_tokens": tokens})
        return self.model_copy(update={"production": self.production.model_copy(update={"manager": manager})})

    @model_validator(mode="after")
    def references_belong_to_task(self):
        """检查上传清单归属；param self 为当前任务请求。"""
        validate_task_references(self.reference_images, self.task_id)
        if self.selected_portraits:
            if self.production.review_workflow != "episode_v2":
                raise ValueError("本集所选定妆图需要使用 V2 单集制作")
            validate_selected_portraits(self.selected_portraits, self.reference_images)
        return self

    @field_validator("system_prompts")
    @classmethod
    def snapshot_system_prompts(cls, value: dict[str, str], info: ValidationInfo) -> dict[str, str]:
        """校验 Manager SP 覆盖项，并补齐当前默认提示词形成请求快照。"""
        production = info.data.get("production")
        if production and production.review_workflow in {"episode_v1", "episode_v2"}:
            return freeze_prompts(value, episode=production.review_workflow if production.review_workflow == "episode_v2" else True)
        return freeze_prompts(value)

    @field_validator("project_id", "output_language")
    @classmethod
    def not_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must not be blank")
        return stripped

    @field_validator("run_id", "task_id")
    @classmethod
    def strip_id(cls, value: str) -> str:
        return value.strip()

    @field_validator("records")
    @classmethod
    def records_not_empty(cls, value: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        if not value:
            raise ValueError("records must not be empty")
        return value

    @field_validator("report_profile")
    @classmethod
    def profile_is_known(cls, value: str | None) -> str | None:
        """规范化报告档位；空值沿用服务端默认，未知档位在请求边界报错。"""
        if value is None:
            return None
        name = value.strip()
        if not name:
            return None
        if name not in PROFILES:
            raise ValueError(f"unknown report_profile {name!r}; expected one of {sorted(PROFILES)}")
        return name

    @model_validator(mode="before")
    @classmethod
    def fill_ids(cls, data: Any) -> Any:
        """补齐任务与运行标识，保证后续存储和检查点拥有稳定的归属键。

        对字典输入复制后补值，不修改原字典；缺少 task_id 时生成新标识，
        缺少 run_id 时由该任务标识派生。"""
        if not isinstance(data, dict):
            return data
        raw_task = data.get("task_id")
        task_id = raw_task.strip() if isinstance(raw_task, str) else ""
        if not task_id:
            task_id = f"task-v2-{uuid.uuid4().hex[:12]}"
        raw_run = data.get("run_id")
        run_id = raw_run.strip() if isinstance(raw_run, str) else ""
        if not run_id:
            run_id = f"run_{task_id}"
        filled = dict(data)
        filled["task_id"] = task_id
        filled["run_id"] = run_id
        return filled


class ResumeRequest(BaseModel):
    """Resume the exact pending question; task configuration comes from the checkpoint."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    task_id: str = Field(min_length=1)
    interrupt_id: str = Field(min_length=1)
    resume: ClarificationReply | ReviewReply


class ConcatRequest(BaseModel):
    """Invoke contract for the video concat stage."""

    urls: list[str] = Field(json_schema_extra={"minItems": 2, "maxItems": MAX_CLIPS})
    task_id: str = Field(default="")
    report_profile: str | None = None

    @field_validator("task_id")
    @classmethod
    def strip_task_id(cls, value: str) -> str:
        return value.strip()

    @field_validator("urls")
    @classmethod
    def urls_are_clips(cls, value: list[str]) -> list[str]:
        """校验独立合成输入的类型、片段数量和资源地址。

        返回通过合成服务规则校验的地址列表；将配置错误转换为 ValueError，
        使其由统一请求校验边界处理，不在此处读取视频资源。"""
        if not isinstance(value, list):
            raise ValueError("urls must be a list of strings")
        texts: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise ValueError("urls must be a list of strings")
            texts.append(item)
        try:
            return validate_urls(texts, max_clips=MAX_CLIPS)
        except ConcatConfigError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator("report_profile")
    @classmethod
    def profile_is_known(cls, value: str | None) -> str | None:
        return ProducerRequest.profile_is_known(value)

    def with_task_id(self) -> ConcatRequest:
        """为缺少任务标识的独立合成请求返回带新标识的副本。

        已有标识时直接返回当前请求，保证同一请求后续调用继续使用原任务键。"""
        if self.task_id:
            return self
        return self.model_copy(update={"task_id": f"task-v2-{uuid.uuid4().hex[:12]}"})


def _as_mapping(payload: Any) -> dict[str, Any]:
    """把已验证请求、JSON 字节串或文本输入统一为字典。

    普通文本视为 brief，JSON 文本解码后必须为对象；不支持的输入类型
    直接报错。这里只规范化输入形态，业务字段由后续请求模型校验。"""
    if isinstance(payload, (ProducerRequest, ConcatRequest, ResumeRequest)):
        return payload.model_dump()
    if isinstance(payload, (bytes, bytearray)):
        payload = json.loads(payload.decode("utf-8"))
    elif isinstance(payload, str):
        stripped = payload.strip()
        if not stripped:
            return {}
        if stripped[0] == "{":
            payload = json.loads(stripped)
        else:
            return {"brief": stripped}
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object or a non-empty string")
    return payload


_INNER_KEYS = ("brief", "records", "task_id", "prompt", "steps", "report_profile", "urls", "resume")


def unwrap_payload(payload: Any) -> dict[str, Any]:
    """识别 Runtime 或 HTTP 常见包装层，返回其中的业务请求。

    只展开包含已知请求标记的 input、body 或 request 字典，避免把无关
    子对象误当作请求；不修改原始载荷。"""
    raw = _as_mapping(payload)
    for key in ("input", "body", "request"):
        inner = raw.get(key)
        if isinstance(inner, dict) and any(name in inner for name in _INNER_KEYS):
            return inner
    return raw


def _task_id(raw: dict[str, Any]) -> str:
    task_id = raw.get("task_id")
    return task_id if isinstance(task_id, str) else ""


def _report_profile(raw: dict[str, Any]) -> str | None:
    profile = raw.get("report_profile")
    return profile if isinstance(profile, str) else None


def parse_request(payload: Any) -> ProducerRequest:
    """将 CLI 或 Runtime 输入转换为可执行的 IFC 创作请求。

    输入需要有效 records，或可转为记录的非空 brief/prompt；旧 Agent
    参数在此处拒绝。返回值包含任务标识、已验证的制作选项和冻结的 SP，
    不调用模型或创建外部任务。"""

    raw = unwrap_payload(payload)
    retired = {"steps", "max_research_rounds", "isSplicing"} & raw.keys()
    if retired:
        raise ValueError(f"旧 Agent 参数已停用：{sorted(retired)}；请使用 production.manager。")
    records = raw.get("records")
    if not isinstance(records, dict) or not records:
        brief = raw.get("brief")
        if not isinstance(brief, str) or not brief.strip():
            prompt = raw.get("prompt")
            brief = prompt if isinstance(prompt, str) else ""
        if not isinstance(brief, str) or not brief.strip():
            raise ValueError("brief must not be empty")
        records = records_from_brief(brief)

    project_id = raw.get("project_id")
    run_id = raw.get("run_id")
    language = raw.get("output_language")
    return ProducerRequest(
        records=records,
        reference_images=raw.get("reference_images", []),
        selected_portraits=raw.get("selected_portraits", []),
        project_id=project_id
        if isinstance(project_id, str) and project_id.strip()
        else "proj_local",
        run_id=run_id if isinstance(run_id, str) else "",
        task_id=_task_id(raw),
        report_profile=_report_profile(raw),
        output_language=language if isinstance(language, str) and language.strip() else "zh-Hans",
        production=raw.get("production", {}),
        dialog_manager=raw.get("dialog_manager"),
        system_prompts=raw.get("system_prompts", {}),
        workflow_version=raw.get("workflow_version", WORKFLOW_VERSION),
    )


def restore_request(saved: dict, *, records: dict) -> ProducerRequest:
    """从历史请求和检查点记录重建同版本 IFC 请求。

    拒绝版本不符或明确使用旧引擎的存档；只在这条历史恢复路径剥离已退役
    的阶段默认参数和 SP，保留 Manager 与媒体配置。返回重新校验的请求，
    不改写存档；执行指纹与检查点的兼容性仍由调用方检查。"""
    from copy import deepcopy

    data = deepcopy(saved)
    data["records"] = records
    if data.get("workflow_version") != WORKFLOW_VERSION:
        raise ValueError("流程版本不匹配，请创建新任务")
    production = data.get("production") or {}
    if production.get("engine", "ifc") != "ifc":
        raise ValueError("旧 Agent 流程已退役，仅支持查看历史记录，不能恢复执行")
    for name in ("steps", "max_research_rounds", "isSplicing"):
        data.pop(name, None)
    production = dict(production)
    production.setdefault("image_model", DEFAULT_BYTE_IMAGE_MODEL if production.get("review_workflow") == "episode_v2"
                          else LEGACY_BYTE_IMAGE_MODEL)
    # 仅老存档可能省略预算；当时的默认是 32，恢复时不能意外扩大已授权的执行次数。
    production.setdefault("manager_max_turns", 32)
    # 只在恢复入口保留历史语义；新请求由 ProductionOptions 默认选择后期 ASR。
    production.setdefault("subtitles_enabled", False)
    production.setdefault("subtitle_mode", "model")
    production.setdefault("subtitle_review", "verbatim")
    for name in ("outline", "bible", "media_worker", "story", "review", "plot", "conversion_concurrency"):
        production.pop(name, None)
    data["production"] = production
    data["system_prompts"] = {
        key: value for key, value in data.get("system_prompts", {}).items() if key == "creative.manager"
    }
    return ProducerRequest.model_validate(data)


def parse_invocation(payload: Any) -> ProducerRequest | ConcatRequest | ResumeRequest:
    """把统一调用载荷分派为创作、精确恢复或独立合成请求。

    resume 优先按恢复协议校验，urls 按合成协议校验且不能混入创作输入；
    其余输入交给 parse_request。返回已验证请求，不在此处执行对应图。"""

    if isinstance(payload, ConcatRequest):
        return payload.with_task_id()
    if isinstance(payload, (ProducerRequest, ResumeRequest)):
        return payload

    raw = unwrap_payload(payload)
    if "resume" in raw:
        return ResumeRequest.model_validate(raw)
    if "urls" in raw:
        brief = raw.get("brief")
        prompt = raw.get("prompt")
        records = raw.get("records")
        has_brief = (isinstance(brief, str) and brief.strip()) or (
            isinstance(prompt, str) and prompt.strip()
        )
        has_records = isinstance(records, dict) and bool(records)
        if has_brief or has_records:
            raise ValueError("payload cannot include both urls and brief")
        urls = raw.get("urls")
        if not isinstance(urls, list):
            raise ValueError("urls must be a list of strings")
        return ConcatRequest(
            urls=urls,
            task_id=_task_id(raw),
            report_profile=_report_profile(raw),
        ).with_task_id()
    return parse_request(payload)
