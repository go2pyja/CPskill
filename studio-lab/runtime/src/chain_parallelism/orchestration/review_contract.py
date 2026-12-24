"""章节审阅的宿主协议；与创作澄清分离，不让模型自行授权生成或改写原文。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_serializer,
    model_validator,
)

from chain_parallelism.orchestration.clarification import ClarificationReply


class CutRange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start_ms: int = Field(ge=0, strict=True)
    end_ms: int = Field(gt=0, strict=True)

    @model_validator(mode="after")
    def ordered(self):
        if self.start_ms >= self.end_ms:
            raise ValueError("删除区间的终点必须晚于起点")
        return self


class SegmentEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    segment_id: str = Field(pattern=r"^segment_[1-9][0-9]*$")
    source_revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_duration_ms: int | None = Field(default=None, gt=0, strict=True)
    remove: list[CutRange] = Field(min_length=1, max_length=64)


def approved_edits(sources, edits):
    """校验实际审阅版本并按原片顺序合并区间，供审批、缓存和媒体处理共用。"""
    by_id = {edit.segment_id: edit for edit in edits}
    if len(by_id) != len(edits):
        raise ValueError("同一段只能提交一份剪辑清单")
    result = []
    for source in sources:
        edit = by_id.pop(source["segment_id"], None)
        if edit is None:
            continue
        if edit.source_revision != source["source_revision"]:
            raise ValueError("原片版本已更新，请重新标记剪辑")
        declared = source["duration_ms"]
        duration = edit.source_duration_ms or declared
        if abs(duration - declared) > max(1000, declared // 10):
            raise ValueError("播放器时长与已审源片不一致")
        ranges = []
        for cut in sorted(edit.remove, key=lambda item: item.start_ms):
            if cut.end_ms > duration:
                raise ValueError("剪辑区间超出原片时长")
            if ranges and cut.start_ms <= ranges[-1]["end_ms"]:
                ranges[-1]["end_ms"] = max(ranges[-1]["end_ms"], cut.end_ms)
            else:
                ranges.append(cut.model_dump())
        if sum(r["end_ms"] - r["start_ms"] for r in ranges) >= duration:
            raise ValueError("每段至少须保留一部分画面")
        result.append({**edit.model_dump(exclude={"remove"}, exclude_none=True), "remove": ranges})
    if by_id or not result:
        raise ValueError("剪辑必须属于本轮可交付的分段视频")
    return result


class GalleryItem(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: str = Field(min_length=1, max_length=200)
    title: str = Field(min_length=1)
    note: str
    mode: Literal["edit", "regenerate"] | None = None
    base_revision: str | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def check_operation(self):
        if (self.mode is None) != (self.base_revision is None):
            raise ValueError("图片操作必须同时指定方式和所见图片的版本。")
        if not self.note and self.mode != "regenerate":
            raise ValueError("请填写所选素材的修改意见。")
        return self

    @model_serializer(mode="wrap")
    def serialize_item(self, handler):
        data = handler(self)
        if self.mode is None:
            data.pop("mode", None)
            data.pop("base_revision", None)
        return data


class GalleryRevision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["assets", "frames", "videos"]
    items: list[GalleryItem] = Field(min_length=1, max_length=512)

    @model_validator(mode="after")
    def check_items(self):
        if len({item.id for item in self.items}) != len(self.items):
            raise ValueError("同一素材在一次提交中只能选择一种操作。")
        modes = [item.mode is not None for item in self.items]
        if any(modes) and (self.kind == "videos" or not all(modes)):
            raise ValueError("修图或重新生图需要为每张选中的图片指定操作。")
        return self

    @property
    def target_stage(self):
        return "photography" if self.kind == "frames" else self.kind

    def instruction(self):
        label = {"assets": "资产参考图", "frames": "分段首帧", "videos": "分段视频"}[self.kind]
        lines = [f"请修改以下{len(self.items)}项{label}："]
        labels = {"edit": "修这张图", "regenerate": "重新生成"}
        for i, item in enumerate(self.items, 1):
            mode = f" · {labels[item.mode]}" if item.mode else ""
            lines.append(f"{i}. {item.title}（{item.id}）{mode}：{item.note or '沿用原方案'}")
        return "\n".join(lines)

    def image_requests(self, revisions):
        requests = {}
        for item in self.items:
            if item.mode:
                if revisions.get(self.kind, {}).get(item.id) != item.base_revision:
                    raise ValueError(f"图片 {item.id} 的版本已变化或不可用，请刷新后重新选择。")
                requests[item.id] = {"mode": item.mode, "base_revision": item.base_revision, "note": item.note}
        return requests


def available_image_revisions(artifacts, revision_targets):
    """只接受本轮可修改且已实际出图的版本。"""
    result = {}
    for kind, stage, key in (("assets", "assets", "variant_images"), ("frames", "photography", "first_frames")):
        rows = artifacts.get(key) or {}
        revisions = {}
        for item_id in revision_targets.get(stage, []):
            row = rows.get(item_id) or {}
            image = row.get("image") or {}
            resource_id = item_id.replace("segment_", "frame_", 1) if kind == "frames" else item_id
            if not isinstance(image, dict) or image.get("resource_id") != resource_id:
                continue
            if row.get("revision") and all(image.get(k) for k in ("s3_url", "asset_id", "content_sha256")):
                revisions[item_id] = row["revision"]
        if revisions:
            result[kind] = revisions
    return result


class ReviewReply(BaseModel):
    """用户对某一确切产物版本的决定；修改建议不会隐式确认后续制作。"""

    model_config = ConfigDict(extra="forbid")

    action: Literal["approve", "revise", "cancel", "write_story", "deliver_selected", "deliver_edited",
                    "review_frames", "apply_suggestions", "regenerate"]
    segment_ids: list[str] = Field(default_factory=list, max_length=60)
    target_ids: list[str] = Field(default_factory=list, max_length=512)
    target_stage: Literal["story", "layout", "director", "assets", "photography", "videos"] | None = None
    gallery_revision: GalleryRevision | None = None
    edits: list[SegmentEdit] = Field(default_factory=list, max_length=60)
    text: str = Field(default="", max_length=12_000)
    revision: str = Field(min_length=1, max_length=200)
    allow_source_rewrite: bool = Field(default=False, strict=True)

    @model_serializer(mode="wrap")
    def serialize_reply(self, handler):
        # 旧审阅回执参与幂等比较，仅新动作才序列化选段字段。
        data = handler(self)
        if not self.segment_ids:
            data.pop("segment_ids", None)
        if not self.edits:
            data.pop("edits", None)
        if not self.target_ids:
            data.pop("target_ids", None)
        if self.target_stage is None:
            data.pop("target_stage", None)
        if self.gallery_revision is None:
            data.pop("gallery_revision", None)
        return data

    @field_validator("revision")
    @classmethod
    def revision_not_blank(cls, value: str) -> str:
        """修订标识由宿主生成，不能用空白字符串替代版本绑定。"""
        if not value.strip():
            raise ValueError("review revision must not be blank")
        return value.strip()

    @model_validator(mode="after")
    def action_matches_content(self):
        """只有明确修改操作能携带意见及原文改写授权，确认不能夹带修改。"""
        if gallery := self.gallery_revision:
            if (self.action != "revise" or self.allow_source_rewrite or self.target_stage != gallery.target_stage
                    or self.target_ids != [item.id for item in gallery.items] or self.text != gallery.instruction()):
                raise ValueError("修改阶段、选中素材或消息正文与逐项意见不一致。")
        if ((self.action == "deliver_selected" and not self.segment_ids)
                or self.segment_ids and self.action not in {"deliver_selected", "review_frames", "apply_suggestions"}
                or len(set(self.segment_ids)) != len(self.segment_ids)):
            raise ValueError("缺段交付须选择至少一个成功片段，编号不能重复")
        if (self.action == "regenerate" and not self.target_ids
                or self.target_ids and self.action not in {"regenerate", "revise"}
                or len(set(self.target_ids)) != len(self.target_ids)
                or self.target_stage is not None and self.action != "revise"):
            raise ValueError("请为本次修改或重抽指定有效的局部范围。")
        if ((self.action == "deliver_edited" and not self.edits)
                or (self.edits and self.action not in {"deliver_edited", "deliver_selected"})):
            raise ValueError("只有按剪辑交付可携带非空剪辑清单")
        if self.action in {"revise", "write_story"}:
            if not self.text.strip():
                raise ValueError("work instruction text must not be blank")
        elif self.text and self.action != "review_frames":
            raise ValueError("text requires action=revise, write_story or review_frames")
        if self.allow_source_rewrite and self.action != "revise":
            raise ValueError("source rewrite permission requires action=revise")
        return self


def validate_resume_reply(question: dict, reply: ClarificationReply | ReviewReply) -> None:
    """绑定中断类型、动作和版本；旧澄清与章节审阅不能借同名 cancel 混用。"""
    if question.get("kind") == "chapter_review":
        if not isinstance(reply, ReviewReply):
            raise ValueError("chapter review requires a version-bound review reply")
        if reply.revision != question.get("revision"):
            raise ValueError("review revision is stale; refresh the current review before submitting")
    elif not isinstance(reply, ClarificationReply):
        raise ValueError("clarification requires a clarification reply, not a chapter review decision")
    elif reply.action == "answer":
        from .chapter_status import progress_query
        if progress_query(reply.text):
            raise ValueError("这条消息在查询进度，原澄清问题仍待回答。")
    rejected = question.get("policy_blocked_segments")
    if isinstance(reply, ReviewReply) and rejected:
        if (reply.action == "approve" and not question.get("recoverable_video_ids")
                or reply.action == "regenerate" and set(reply.target_ids).intersection(rejected)):
            raise ValueError("供应商已拒绝该段视频提示词，请修改后重新审阅。")
    if isinstance(reply, ReviewReply) and (error := question.get("media_error")):
        if reply.action == "approve" and not error["retryable"]:
            raise ValueError(error["message"])
        failed = {item["id"] for item in error["failed_items"]}
        redraws = reply.target_ids if reply.action == "regenerate" else []
        if reply.gallery_revision:
            redraws = [item.id for item in reply.gallery_revision.items if item.mode == "regenerate"]
        if failed.intersection(redraws):
            raise ValueError("本轮未完成的素材不能直接重抽，请按失败原因恢复或修改。")
    if reply.action not in question.get("actions", []):
        raise ValueError("this clarification cannot be delegated; the current action is not allowed")
    if isinstance(reply, ReviewReply):
        if (reply.target_ids or reply.target_stage) and question.get("workflow") != "episode_v2":
            raise ValueError("当前工作流不支持指定局部修改范围。")
        if reply.action == "revise" and (reply.target_ids or reply.target_stage):
            current = question.get("stage")
            stage = reply.target_stage or ("photography" if current in {"frames", "videos", "delivery"} else current)
            allowed = question.get("revision_targets", {})
            if stage not in allowed or not set(reply.target_ids) <= set(allowed[stage]):
                raise ValueError("修改对象不属于当前或先前的创作阶段。")
            if reply.gallery_revision and "image_revisions" in question:
                reply.gallery_revision.image_requests(question["image_revisions"])
        if reply.action == "regenerate" and not set(reply.target_ids) <= set(question.get("target_ids", [])):
            raise ValueError("重抽对象不属于本轮审阅。")
        if reply.action in {"review_frames", "apply_suggestions"}:
            key = "frame_segments" if reply.action == "review_frames" else "frame_suggestions"
            if not set(reply.segment_ids) <= set(question.get(key, [])):
                raise ValueError("选择的段不属于当前首帧或建议。")
            if reply.action == "apply_suggestions" and any(
                not question[key][sid]["suggestion"].strip() for sid in reply.segment_ids
            ):
                raise ValueError("所选首帧没有可采纳的修改建议。")
    if reply.action == "deliver_selected" and not set(reply.segment_ids) <= set(question.get("deliverable_segments", [])):
        raise ValueError("所选片段不属于本轮已可交付的视频")
    if getattr(reply, "edits", None):
        sources = question.get("editable_segments", [])
        if reply.action == "deliver_selected":
            sources = [row for row in sources if row["segment_id"] in reply.segment_ids]
        approved_edits(sources, reply.edits)


def dialog_view(value: Any) -> dict:
    """只公开对话展示字段；内部基线、制作授权和路由状态不进入控制台摘要。"""
    if not isinstance(value, dict):
        return {}
    result = {name: value[name] for name in ("phase", "stage", "mode", "message", "revision")
              if isinstance(value.get(name), str)}
    result.update({name: value[name] for name in ("round", "turn")
                   if type(value.get(name)) is int})
    result.update({name: value[name] for name in ("terminal", "media_failure", "retry")
                   if type(value.get(name)) is bool})
    for name in ("planned_segments", "deliverable_segments", "editable_segments"):
        if name in value:
            result[name] = list(value[name])
    history = value.get("history")
    if isinstance(history, list):
        # 这是字段投影，不摘要或裁剪对话。用户原文完整保留供页面查看。
        result["history"] = [
            {key: item[key] for key in ("role", "text", "stage", "round")
             if (type(item.get(key)) is int if key == "round" else isinstance(item.get(key), str))}
            for item in history if isinstance(item, dict)
        ]
    return result
