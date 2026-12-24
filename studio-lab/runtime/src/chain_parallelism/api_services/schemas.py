"""Wire models for Grok image generation and Wan async video.

Requests are ``extra="forbid"`` so a typo fails locally. Responses are
``extra="ignore"`` so new upstream fields do not break a running Runtime.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_serializer,
    model_validator,
)

BUSINESS_SUCCESS_CODE = 200

GrokModel = Literal["grok-imagine-image", "grok-imagine-image-quality"]
GrokSize = Literal["1k", "2k"]
GrokAspectRatio = Literal[
    "1:1",
    "3:4",
    "4:3",
    "9:16",
    "16:9",
    "2:3",
    "3:2",
    "9:19.5",
    "19.5:9",
    "9:20",
    "20:9",
    "1:2",
]

WanResolution = Literal["480P", "720P", "1080P"]
WanMediaType = Literal[
    "first_frame",
    "last_frame",
    "reference_image",
    "reference_video",
    "reference_audio",
]

_MEDIA_LIMITS: Mapping[WanMediaType, int] = {
    "first_frame": 1,
    "last_frame": 1,
    "reference_image": 10,
    "reference_video": 5,
    "reference_audio": 5,
}


class ImageGenerateRequest(BaseModel):
    """POST body for Grok still generation."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    prompt: str = ""
    model: GrokModel = "grok-imagine-image"
    images: list[str] | None = None
    size: GrokSize | None = "1k"
    aspect_ratio: GrokAspectRatio | None = Field(
        default="16:9",
        validation_alias="aspectRatio",
        serialization_alias="aspect_ratio",
    )
    n: int | None = Field(default=1, ge=1, le=10)

    def to_payload(self) -> dict[str, Any]:
        if not self.prompt.strip():
            raise ValueError("prompt must not be empty")
        payload = self.model_dump(by_alias=True, exclude_none=True)
        payload["prompt"] = self.prompt.strip()
        return payload


class ImageB64Item(BaseModel):
    """One still in the Grok ``data`` list."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    b64_json: str = ""
    mime_type: str = "image/jpeg"


ByteImageModel = Literal["dola-seedream-5-0-pro-260628", "seedream-5-0-260128", "seedream 5.5"]
DEFAULT_BYTE_IMAGE_MODEL: ByteImageModel = "seedream 5.5"
# Frozen requests and media journals written before model selection omitted 5.0 Pro.
LEGACY_BYTE_IMAGE_MODEL: ByteImageModel = "dola-seedream-5-0-pro-260628"


class ByteImageModelOptions(BaseModel):
    image_model: ByteImageModel = DEFAULT_BYTE_IMAGE_MODEL

ByteOutputFormat = Literal["png", "jpeg"]
ByteGenerationSpeed = Literal["standard", "fast"]

_NAMED_BYTE_SIZES = frozenset({"1k", "2k"})
_CUSTOM_SIZE = re.compile(r"^(\d+)x(\d+)$", re.IGNORECASE)
_RATIO = re.compile(r"^(\d+):(\d+)$")
_MIN_CUSTOM_PIXELS = 921_600
_MAX_CUSTOM_PIXELS = 4_624_220
_MIN_ASPECT = 1 / 16
_MAX_ASPECT = 16


def _aspect_in_range(width: int, height: int) -> bool:
    return height > 0 and _MIN_ASPECT <= width / height <= _MAX_ASPECT


class ByteImageGenerateRequest(BaseModel):
    """POST body for BytePlus Seedream still generation."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    prompt: str = ""
    model: ByteImageModel = DEFAULT_BYTE_IMAGE_MODEL
    image: list[str] | None = None
    size: str | None = "1k"
    ratio: str | None = "16:9"
    output_format: ByteOutputFormat | None = Field(
        default="png",
        validation_alias="outputFormat",
        serialization_alias="outputFormat",
    )
    optimize_prompt: bool | None = Field(
        default=False,
        validation_alias="optimizePrompt",
        serialization_alias="optimizePrompt",
    )
    generation_speed: ByteGenerationSpeed | None = Field(
        default="standard",
        validation_alias="generationSpeed",
        serialization_alias="generationSpeed",
    )

    @field_validator("image")
    @classmethod
    def image_urls_are_non_empty(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return value
        cleaned = [item.strip() for item in value]
        if any(not item for item in cleaned):
            raise ValueError("image URLs must not be empty")
        return cleaned or None

    @field_validator("size")
    @classmethod
    def size_is_named_or_pixels(cls, value: str | None) -> str | None:
        if value is None:
            return value
        token = value.strip()
        if token in _NAMED_BYTE_SIZES:
            return token
        match = _CUSTOM_SIZE.fullmatch(token)
        if match is None:
            raise ValueError("size must be 1k, 2k, or widthxheight pixels")
        width, height = int(match.group(1)), int(match.group(2))
        pixels = width * height
        if not _MIN_CUSTOM_PIXELS <= pixels <= _MAX_CUSTOM_PIXELS:
            raise ValueError("custom size total pixels must be in [921600, 4624220]")
        if not _aspect_in_range(width, height):
            raise ValueError("custom size aspect ratio must be in [1/16, 16]")
        return f"{width}x{height}"

    @field_validator("ratio")
    @classmethod
    def ratio_is_width_colon_height(cls, value: str | None) -> str | None:
        if value is None:
            return value
        match = _RATIO.fullmatch(value.strip())
        if match is None:
            raise ValueError("ratio must be width:height with positive integers")
        width, height = int(match.group(1)), int(match.group(2))
        if width < 1 or height < 1 or not _aspect_in_range(width, height):
            raise ValueError("ratio must be in [1:16, 16:1]")
        return f"{width}:{height}"

    @model_validator(mode="after")
    def custom_size_and_speed_match_optimize(self) -> ByteImageGenerateRequest:
        named_size = self.size in _NAMED_BYTE_SIZES or self.size is None
        optimize = True if self.optimize_prompt is None else self.optimize_prompt
        if not named_size and optimize:
            raise ValueError("custom widthxheight size requires optimizePrompt=false")
        if not optimize and self.generation_speed not in (None, "standard"):
            raise ValueError("generationSpeed requires optimizePrompt=true")
        return self

    def to_payload(self) -> dict[str, Any]:
        if not self.prompt.strip():
            raise ValueError("prompt must not be empty")
        checked = type(self).model_validate(self.model_dump())
        payload = checked.model_dump(by_alias=True, exclude_none=True)
        payload["prompt"] = checked.prompt.strip()
        if not payload.get("image"):
            payload.pop("image", None)
        if payload.get("optimizePrompt") is False:
            payload.pop("generationSpeed", None)
        return payload


class WanMediaItem(BaseModel):
    """One reference in the Wan ``media`` array. ``file`` / ``link`` are not sent."""

    model_config = ConfigDict(extra="forbid")

    url: str = Field(min_length=1)
    type: WanMediaType


class DirectRoutingOptions(BaseModel):
    """Optional VP Direct server group, preserved in authored and compiled requests."""

    model_config = ConfigDict(extra="forbid")

    censoring_level: int | None = Field(
        default=None, ge=0, le=1, strict=True,
        validation_alias=AliasChoices("censoring_level", "censoringLevel"),
    )

    @model_serializer(mode="wrap")
    def serialize_routing(self, handler):
        data = handler(self)
        if self.censoring_level is None:
            # Historical request digests also identify paid jobs and callback receipts.
            data.pop("censoring_level", None)
        return data

    def validate_routing(self, provider: str) -> None:
        if self.censoring_level is not None and provider != "veyra-pro-direct":
            raise ValueError("censoring_level is only supported by veyra-pro-direct")


class WanVideoRequest(DirectRoutingOptions):
    """POST body for Wan async create. Sync generation is not wrapped."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    prompt: str = ""
    model: str = "wan3.0-video"
    media: list[WanMediaItem] = Field(default_factory=list)
    duration: int = 5
    resolution: WanResolution = "1080P"
    ratio: str = "adaptive"
    audio: bool = True

    @field_validator("duration")
    @classmethod
    def duration_is_positive_or_auto(cls, value: int) -> int:
        if value != -1 and value < 1:
            raise ValueError("duration must be >= 1, or -1 for intelligent length")
        return value

    @model_validator(mode="after")
    def media_counts_within_wan3_limits(self) -> WanVideoRequest:
        counts: dict[str, int] = {}
        for item in self.media:
            counts[item.type] = counts.get(item.type, 0) + 1
        for kind, limit in _MEDIA_LIMITS.items():
            if counts.get(kind, 0) > limit:
                raise ValueError(f"{kind} accepts at most {limit} item(s)")
        return self

    def to_payload(self) -> dict[str, Any]:
        if not self.prompt.strip():
            raise ValueError("prompt must not be empty")
        self.media_counts_within_wan3_limits()
        payload = self.model_dump(mode="python", exclude_none=True)
        payload["prompt"] = self.prompt.strip()
        payload["media"] = [item.model_dump() for item in self.media]
        return payload


class WanTaskResult(BaseModel):
    """``data`` of GET ``/async/{taskId}``."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    task_id: str = Field(default="", validation_alias="taskId")
    task_status: str = Field(default="", validation_alias="taskStatus")
    video_url: str = Field(default="", validation_alias="videoUrl")
    end_frame_image: str = Field(default="", validation_alias="endFrameImage")
    code: str = ""
    message: str = ""
    original_prompt: str = Field(default="", validation_alias="originalPrompt")
    actual_prompt: str = Field(default="", validation_alias="actualPrompt")


class MediaEnvelope(BaseModel):
    """Platform envelope shared by image and video routes."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    code: int
    message: str | None = None
    data: Any = None

    @property
    def is_success(self) -> bool:
        return self.code == BUSINESS_SUCCESS_CODE


# Neutral public names; keep legacy imports and stored canonical request shapes.
# Provider strategies translate this internal format to the actual wire body.
VideoRequest = WanVideoRequest
VideoTaskResult = WanTaskResult


__all__ = [
    "BUSINESS_SUCCESS_CODE",
    "ByteImageGenerateRequest",
    "ImageB64Item",
    "ImageGenerateRequest",
    "MediaEnvelope",
    "VideoRequest",
    "VideoTaskResult",
    "WanMediaItem",
    "WanTaskResult",
    "WanVideoRequest",
]
