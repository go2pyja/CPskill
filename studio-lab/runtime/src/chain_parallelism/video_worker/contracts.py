"""任务配置与视频执行器共用的数据合同。

模型字段和默认值需与历史持久化请求兼容，避免改变已付费任务的输入摘要。
保留旧参考图绑定数据用于读取和恢复，模型本身不执行规划、提交或存储操作。
"""

from pydantic import BaseModel, ConfigDict, Field, model_validator

from chain_parallelism.api_services.schemas import (
    DirectRoutingOptions,
    WanResolution,
    WanVideoRequest,
)
from chain_parallelism.api_services.video_routes import DEFAULT_VIDEO_PROVIDER, VideoProvider
from chain_parallelism.media_worker.appearance import ReferenceBinding


# 执行合同统一拒绝未知字段，并规范字符串首尾空白。
class VideoModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# 任务侧可覆盖的视频选项；未指定的值由供应商目录补齐。
class VideoPlanOptions(DirectRoutingOptions):
    model_config = ConfigDict(str_strip_whitespace=True)

    provider: VideoProvider = DEFAULT_VIDEO_PROVIDER
    model: str | None = Field(default=None, min_length=1)
    resolution: WanResolution | None = None
    ratio: str | None = Field(default=None, pattern=r"^(adaptive|[1-9][0-9]*:[1-9][0-9]*)$")
    audio: bool | None = None

    @model_validator(mode="after")
    def validate_provider_route(self):
        self.validate_routing(self.provider)
        return self


# 单段视频的执行输入，保留旧参考图绑定字段供持久化请求恢复。
class VideoSegment(VideoModel):
    """One generation segment, including its complete provider request."""

    segment_id: str = Field(pattern=r"^segment_[1-9][0-9]*$")
    shot_ids: list[str]
    scene_ids: list[str]
    duration: int = Field(ge=1)
    resource_ids: list[str]
    reference_bindings: list[ReferenceBinding] = Field(default_factory=list)
    prompt_sections: dict[str, str] | None = None
    prompt: str = ""
    video_request: WanVideoRequest | None
    issues: list[str]


# 已编译请求的汇总产物，保留旧名称以兼容任务结果展示与读取。
class PlotOutput(VideoModel):
    """Persisted compiled-video result consumed by existing task views."""

    story_id: str
    provider: str
    create_path: str
    duration_seconds: int
    request_ready: bool
    segments: list[VideoSegment]
