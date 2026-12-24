"""上传图片的共用输入合同，不依赖模型或 HTTP 框架。"""

import re
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer

from chain_parallelism.reference_cdn import is_cdn_image

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_REFERENCES = 12


class ReferenceImage(BaseModel):
    """保存不可变的上传引用；名称和类别由用户填写。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reference_id: str = Field(pattern=r"^reference_[a-f0-9]{32}$")
    category: Literal["character", "scene"]
    name: str = Field(min_length=1, max_length=100)
    # The legacy field name is part of stored task and retry fingerprints.
    s3_uri: str
    content_hash: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("s3_uri")
    @classmethod
    def source_uri(cls, uri: str) -> str:
        if not re.fullmatch(r"s3://[^/]+/.+", uri) and not is_cdn_image(uri):
            raise ValueError("无效的参考图存储地址。")
        return uri


class SelectedPortrait(BaseModel):
    """A chosen version from this episode, paired with a task-owned image upload."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reference_id: str = Field(pattern=r"^reference_[a-f0-9]{32}$")
    character_id: str = Field(pattern=r"^character_[1-9][0-9]{0,8}$")
    version_id: str = Field(pattern=r"^pv_[a-f0-9]{32}$")
    prompt: str = Field(default="", max_length=60000)
    origin: Literal["upload", "generated"] | None = None
    # User utterances collected while this exact original was selected. Only populated at start.
    user_notes: list[Annotated[str, Field(min_length=1, max_length=4000)]] = Field(default_factory=list, max_length=16)

    @model_serializer(mode="wrap")
    def serialize_selection(self, handler):
        data = handler(self)
        if self.origin is None:
            data.pop("origin", None)
        if not self.user_notes:
            data.pop("user_notes", None)
        return data


def validate_selected_portraits(selected: list[SelectedPortrait], references: list[ReferenceImage]) -> None:
    uploads = {image.reference_id: image for image in references if image.category == "character"}
    if any(item.reference_id not in uploads for item in selected):
        raise ValueError("定妆图必须引用本次任务已登记的人物图片")
    identities = [(item.character_id, item.version_id, item.reference_id, uploads[item.reference_id].name)
                  for item in selected]
    if any(len(set(column)) != len(selected) for column in zip(*identities)):
        raise ValueError("本集角色名、角色编号、所选版本和定妆图引用须各自唯一")


def upload_key_pattern(task_id: str, prefix: str = "", reference_id: str | None = None) -> str:
    """返回当前任务上传路径的正则；param task_id、prefix、reference_id 限定归属。"""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", task_id):
        raise ValueError("上传 task_id 只允许字母、数字、下划线和短横线")
    root = (prefix.strip("/") + "/" if prefix.strip("/") else "") + "uploads/"
    rid = re.escape(reference_id) if reference_id else r"reference_[a-f0-9]{32}"
    return re.escape(root + task_id + "/") + rid + r"\.(?:png|jpg|webp)"


def validate_task_references(references: list[ReferenceImage], task_id: str) -> None:
    """校验图片清单及任务归属；param references 为已解析引用，task_id 为任务编号。"""
    if len(references) > MAX_REFERENCES:
        raise ValueError(f"最多上传 {MAX_REFERENCES} 张参考图")
    if len({r.reference_id for r in references}) != len(references):
        raise ValueError("参考图片编号不能重复")
    for ref in references:
        if is_cdn_image(ref.s3_uri):
            # CDN paths have no task prefix. The Runtime admits them by database ID.
            continue
        uri = urlsplit(ref.s3_uri)
        key = uri.path.lstrip("/")
        marker = "uploads/" + task_id + "/"
        prefix, found, _ = key.rpartition(marker)
        if (
            not found
            or uri.query
            or uri.fragment
            or uri.username
            or uri.password
            or not re.fullmatch(upload_key_pattern(task_id, prefix, ref.reference_id), key)
        ):
            raise ValueError("上传图片不属于当前任务")


def validate_owned_uploads(references: list[ReferenceImage], task_id: str, *, bucket: str, prefix: str,
                           allow_bound_cdn: bool = False) -> None:
    """Raw callers can only submit their own S3 objects. CP bindings are resolved separately."""
    for ref in references:
        if allow_bound_cdn and is_cdn_image(ref.s3_uri):
            continue
        uri = urlsplit(ref.s3_uri)
        if (uri.scheme != "s3" or uri.netloc != bucket or uri.query or uri.fragment or
                not re.fullmatch(upload_key_pattern(task_id, prefix, ref.reference_id), uri.path.removeprefix("/"))):
            raise ValueError("参考图不属于当前租户、用户及任务。")
