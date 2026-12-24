"""Resolve the chat tool's portrait choices against this episode's ready image versions."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.json_schema import SkipJsonSchema

from chain_parallelism.portrait_contract import DraftPortrait, PortraitOperation

# The episode catalog uses SQLite COLLATE NOCASE, which folds ASCII only.
_NAME_CASE = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


class PortraitCreate(PortraitOperation):
    mode: Literal["create"]
    name: str = Field(min_length=1, max_length=100, description="这一张定妆图的角色名。")
    prompt: str = Field(min_length=1, max_length=4000, description="完整的定妆图生成要求。")
    version_id: SkipJsonSchema[Literal[""]] = ""


class PortraitEdit(PortraitOperation):
    mode: Literal["edit"]
    version_id: str = Field(min_length=1, max_length=35, description="要修改的本集现有图片的 pv_ 版本编号。")
    prompt: str = Field(min_length=1, max_length=4000, description="对这一张图的修改要求和需要保持的内容。")
    name: SkipJsonSchema[Literal[""]] = ""


class PortraitChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    mode: Literal["select"]
    name: str = Field(default="", max_length=100, description="用户指明的角色名，按本集目录原名填写。")
    version: int | None = Field(default=None, gt=0, description="用户指明的版次，例如第 1 版填 1。仅说角色名时省略。")
    version_id: str = Field(default="", max_length=35, description="明确指向本集某一张图时可用其 pv_ 编号。仅说名字时省略。")
    prompt: Literal[""] = Field(default="", description="采用已有图时留空。")

    def resolve(self, catalog: list[DraftPortrait]) -> DraftPortrait:
        candidates = catalog
        if self.version_id:
            candidates = [row for row in candidates if row.version_id == self.version_id]
            if not candidates:
                raise PortraitClarification("本集找不到这个定妆图编号。请告诉我想采用的角色名和版次。")
        if self.name:
            name = self.name.translate(_NAME_CASE)
            candidates = [row for row in candidates if row.name.translate(_NAME_CASE) == name]
        if self.version is not None:
            candidates = [row for row in candidates if row.version == self.version]
        if len(candidates) == 1:
            return candidates[0]
        if candidates:
            options = "、".join(f"「{row.name}」第 {row.version} 版" for row in candidates[:8])
            if len(candidates) > 8:
                options += f"等 {len(candidates)} 张"
            raise PortraitClarification(f"符合条件的定妆图有{options}。你想采用哪张？")
        if self.version_id:
            raise PortraitClarification("这张定妆图的编号与角色名或版次对不上。请确认想采用的角色名和版次。")
        if not catalog:
            raise PortraitClarification("本集还没有可采用的定妆图。你想先为哪个角色出图？")
        raise PortraitClarification("本集找不到对应的角色定妆版本。请确认想采用的角色名和版次。")


class PortraitClarification(ValueError):
    """A chat reply is needed before this batch can be dispatched."""


def selection_question(arguments: dict, exc: ValidationError) -> str | None:
    """Only translate errors concerning a select item; other work contracts retain their errors."""
    items = arguments.get("portraits")
    if isinstance(items, list):
        for error in exc.errors():
            loc = error["loc"]
            if len(loc) < 2 or loc[0] != "portraits" or not isinstance(loc[1], int):
                continue
            item = items[loc[1]]
            if isinstance(item, dict) and item.get("mode") == "select":
                if item.get("prompt"):
                    return "你想采用原图，还是先修改再采用？"
                return "请告诉我想采用的定妆图角色名和版次。"
    return None


def resolve_portrait_operations(operations: list[PortraitChoice | PortraitEdit | PortraitCreate],
                               catalog: list[DraftPortrait]) -> list[dict]:
    selected = {}
    resolved = []
    for op in operations:
        if isinstance(op, PortraitChoice):
            row = op.resolve(catalog)
            previous = selected.get(row.character_id)
            if previous is not None:
                if previous.version_id == row.version_id:
                    continue
                raise PortraitClarification(
                    f"「{row.name}」这次同时指定了第 {previous.version} 版和第 {row.version} 版。你希望采用哪一版？"
                )
            selected[row.character_id] = row
            op = PortraitOperation(mode="select", version_id=row.version_id)
        resolved.append(op.model_dump(exclude_defaults=True))
    return resolved
