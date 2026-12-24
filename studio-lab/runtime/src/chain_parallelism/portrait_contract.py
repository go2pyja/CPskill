"""A draft portrait action addresses one character or one immutable image version."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class PortraitOperation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    mode: Literal["create", "edit", "select"]
    name: str = Field(default="", max_length=100, description="创建时为单个角色命名。")
    version_id: str = Field(default="", max_length=35, description="编辑和采用时必须填本集已有的 pv_ 版本编号。")
    prompt: str = Field(default="", max_length=4000, description="定妆图完整生图要求；编辑时写这一张的改动及保持项。")

    @model_validator(mode="after")
    def check_operation(self):
        if self.mode == "create":
            if not self.name or not self.prompt or self.version_id:
                raise ValueError("创建角色需要名字和定妆图描述。")
        elif not self.version_id or self.name or (self.mode == "edit") != bool(self.prompt):
            raise ValueError("编辑须指定已有版本及改动，采用只须指定已有版本。")
        return self


class DraftPortrait(BaseModel):
    """Catalog metadata supplied by the owner of the draft; no media URLs in model inputs."""

    model_config = ConfigDict(extra="forbid")

    character_id: str = Field(pattern=r"^character_[1-9][0-9]*$")
    name: str = Field(min_length=1, max_length=100)
    version_id: str = Field(pattern=r"^pv_[a-f0-9]{32}$")
    version: int = Field(ge=1)
    selected: bool
    description: str = Field(default="", max_length=320)
