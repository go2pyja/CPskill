"""Small prompt and image contracts, with explicit failures outside resources."""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from chain_parallelism.api_services.schemas import LEGACY_BYTE_IMAGE_MODEL, ByteImageModel
from chain_parallelism.media_worker.appearance import Appearance
from chain_parallelism.reference_cdn import is_cdn_image
from chain_parallelism.reference_images import ReferenceImage


class MediaPrompt(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    # Producers pass the selected model. A missing field in a serialized job means legacy Pro.
    image_model: ByteImageModel = LEGACY_BYTE_IMAGE_MODEL
    resource_id: str = Field(pattern=r"^((character|location|prop|frame)_[1-9][0-9]*|layout_[a-f0-9]{20})$")
    prompt: str = Field(min_length=1)
    conversion_notes: list[str] = Field(default_factory=list)
    reference_images: list[str] = Field(default_factory=list)
    reference_image_hashes: dict[str, str] = Field(default_factory=dict)
    aspect_ratio: str = "16:9"
    appearance: Appearance | None = None
    asset_id: str | None = Field(default=None, pattern=r"^image_[a-f0-9]{20}$")
    reference_source: ReferenceImage | None = None
    purpose: Literal["appearance", "standard"] = "appearance"

    @model_validator(mode="after")
    def validate_reference_hashes(self):
        # Older S3 jobs may predate reference_image_hashes. A CDN input must always be pinned.
        if self.reference_image_hashes.keys() - set(self.reference_images):
            raise ValueError("内容哈希必须对应当前引用的图片")
        for uri in self.reference_images:
            if not uri.startswith("s3://") and not (
                is_cdn_image(uri) and re.fullmatch(r"[a-f0-9]{64}", self.reference_image_hashes.get(uri, ""))
            ):
                raise ValueError("图床参考图必须使用可信地址并提供内容哈希")
        return self

    @model_serializer(mode="wrap")
    def serialize_image_job(self, handler):
        data = handler(self)
        if self.image_model == LEGACY_BYTE_IMAGE_MODEL:
            data.pop("image_model", None)
        return data


class MediaResource(MediaPrompt):
    prompt: str = ""
    source_type: Literal["generated", "uploaded"] = "generated"
    s3_url: str
    https_url: str | None = Field(default=None, pattern=r"^https://[^/]+/.+")
    content_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def validate_image_location(self):
        # Only an adopted original may live on the CDN. Generated outputs stay in task storage.
        if re.fullmatch(r"s3://[^/]+/.+", self.s3_url):
            return self
        ref = self.reference_source
        if not (self.source_type == "uploaded" and ref and is_cdn_image(self.s3_url)
                and ref.s3_uri == self.s3_url and ref.content_hash == self.content_sha256):
            raise ValueError("图床地址与已绑定的参考图不一致")
        return self


class MediaFailure(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resource_id: str
    appearance_id: str | None = None
    asset_id: str | None = None
    error: str
    prompt: str | None = None
    aspect_ratio: str | None = None
    model: str | None = None
    submission_attempt: int | None = None
    submission_status: str | None = None
    error_type: str | None = None
    http_status: int | None = None
    retry_block_reason: str | None = None
    original_error: str | None = None


class MediaOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resources: list[MediaResource]
    errors: list[MediaFailure] = Field(default_factory=list)
