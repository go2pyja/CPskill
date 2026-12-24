from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from chain_parallelism.api_services.schemas import WanTaskResult
from chain_parallelism.api_services.video_routes import VideoProvider


class VideoGenerationOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    concurrency: int = Field(default=2, ge=1, le=5)
    # 每段独立等待。新任务未指定时最多等一小时，已有任务沿用创建时保存的设置。
    poll_interval_seconds: float = Field(default=15, ge=0.1, le=60)
    poll_timeout_seconds: float = Field(default=3600, ge=1, le=3600)
    archive_to_s3: bool = True


class VideoResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    segment_id: str
    shot_ids: list[str]
    scene_ids: list[str]
    submission_attempt: int = Field(default=1, ge=1)
    duration_seconds: int = 15
    request_digest: str
    status: Literal[
        "preparation_failed",
        "submitting",
        "submitted",
        "running",
        "pending",
        "succeeded",
        "failed",
        "cancelled",
        "unknown",
        "skipped",
    ]
    task_id: str = ""
    callback_id: str = ""
    video_url: str = ""
    s3_url: str = ""
    error: str = ""
    warnings: list[str] = Field(default_factory=list)
    provider_result: WanTaskResult | None = None


class VideoOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: VideoProvider = "wan"
    videos: list[VideoResult]
    completed: int
    total: int
