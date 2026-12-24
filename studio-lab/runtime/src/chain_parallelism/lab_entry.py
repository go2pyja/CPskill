"""Generated from studio.projects, console.production_payload and console.chapter_chat."""

import json
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from chain_parallelism.request import ProducerRequest, parse_invocation

"""在 Studio 暂存和发送制作请求时保留用户的参数选择。"""

from chain_parallelism.request import ProducerRequest

_POLLING_FIELDS = {"poll_interval_seconds", "poll_timeout_seconds"}


def production_payload(request: ProducerRequest) -> dict:
    """只省略未指定的轮询参数，交给实际执行的 Runtime 补齐。

    草稿、开拍记录和定妆图绑定都会重新解析请求。若在中间步骤展开默认值，
    下一次校验就会把它们当作显式配置。历史记录中已保存的值则应原样保留。
    """
    implicit = _POLLING_FIELDS - request.production.video_generation.model_fields_set
    return request.model_dump(mode="json", exclude={"production": {"video_generation": implicit}})

class ProjectInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=80)
    kind: Literal["剧情演绎", "旁白解说", "商业广告"] = "剧情演绎"
    ratio: Literal["16:9", "9:16"] = "16:9"
    style: str = Field(default="", max_length=2000)
    resolution: Literal["720P", "1080P"] = "720P"
    route: Literal["green", "non-green"] = "green"
    target_seconds: int | None = Field(default=None, ge=5, le=36000)
    generated_segment_duration_seconds: int | None = Field(default=None, ge=5, le=15, strict=True)
    first_episode_source: str = Field(default="", max_length=220000)
    idea_session_id: str | None = Field(default=None, pattern=r"^idea-[a-f0-9]{32}$")
    idea_revision: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def check_segment_duration(self):
        fixed = self.generated_segment_duration_seconds
        if fixed is not None and self.target_seconds is not None and self.target_seconds % fixed:
            raise ValueError(f"目标单集时长须为固定段长 {fixed} 秒的整数倍")
        return self

    @model_validator(mode="after")
    def check_idea_handoff(self):
        if (self.idea_session_id is None) != (self.idea_revision is None):
            raise ValueError("灵感会话和版本需要一起提供")
        if self.idea_session_id and not self.first_episode_source:
            raise ValueError("请提供这次会话确定的分集草稿")
        return self

def production_input(row, project, task_id, *, enable_web_search):
    opts = json.loads(project["settings"])
    return {
        "task_id": task_id,
        "brief": row["source"],
        "project_id": project["id"],
        "output_language": "zh-Hans",
        "production": {
            "engine": "ifc",
            "interaction_mode": "review",
            "review_workflow": "episode_v2",
            "enable_web_search": enable_web_search,
            "manager_max_turns": 648,
            "stop_after": "video_concat",
            "image_model": "seedream 5.5",
            "total_duration_seconds": opts.get("target_seconds"),
            **({"generated_segment_duration_seconds": opts["generated_segment_duration_seconds"]}
               if opts.get("generated_segment_duration_seconds") is not None else {}),
            "creative_notes": " · ".join(filter(None, (opts["kind"], opts["style"]))),
            "aspect_ratio": opts["ratio"],
            "subtitles_enabled": True,
            "subtitle_mode": "asr",
            "subtitle_review": "llm",
            "video": {
                "provider": "veyra-pro-direct",
                "censoring_level": int(opts["route"] == "non-green"),
                "ratio": opts["ratio"],
                "resolution": opts["resolution"],
            },
        },
    }

def producer_template(raw):
    # 和正式创建入口使用同样的结构化参数校验，保留用户自选模型及上传引用。
    if unknown := set(raw) - (set(ProducerRequest.model_fields) | {"brief", "prompt"}):
        raise ValueError(f"未知请求参数：{', '.join(sorted(unknown))}。请参考 brief / records 示例。")
    if "records" in raw and ({"brief", "prompt"} & raw.keys()):
        raise ValueError("brief / prompt 与 records 只能选择一种")
    parsed = parse_invocation(raw)
    if not isinstance(parsed, ProducerRequest):
        raise ValueError("请输入章节创作请求")
    return ProducerRequest.model_validate({
        **production_payload(parsed), **{k: v for k, v in raw.items() if k in ProducerRequest.model_fields},
    })
