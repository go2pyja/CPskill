"""任务内参考图绑定数据；由程序整理，不再作为独立 LLM 的输出协议。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


def image_spec(appearance: dict) -> dict:
    """提取不随消费镜头增长的图片规格；param appearance 为正式参考图绑定。"""
    return {k: v for k, v in appearance.items() if k != "shot_ids"}


class Appearance(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    resource_id: str
    variant_id: str | None
    state_id: str | None
    zone_ids: list[str]
    prop_scope: Literal["object", "single_member", "whole_collection", "material_study"] | None
    form: str | None
    main_view: str | None
    granularity: Literal["whole_environment", "local_environment"] | None = None
    source_appearance_id: str | None = None
    representation: Literal["perspective_environment", "top_down_layout"] | None = None
    layout_orientation: str | None = None
    layout_lock: str | None = None
    appearance_id: str = Field(pattern=r"^appearance_[a-f0-9]{20}$")
    label: str
    source_digest: str
    shot_ids: list[str]


class ReferenceBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resource_id: str
    appearance_id: str
    asset_id: str
    picture_index: int = Field(ge=1)
    subject_index: int = Field(default=1, ge=1)
