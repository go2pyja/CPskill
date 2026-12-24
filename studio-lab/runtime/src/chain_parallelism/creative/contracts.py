"""Small creative contracts shared by the chapter manager and media executor.

These contracts contain creative intent, never provider task IDs, URLs or paid
job state. Versions and stable asset IDs are assigned by ``artifacts.py``.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.json_schema import SkipJsonSchema

Text = Annotated[str, Field(min_length=1, max_length=60_000)]
SegmentSeconds = Annotated[int, Field(ge=5, le=15)]
EventId = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,79}$")]
AssetId = Annotated[str, Field(pattern=r"^(character|location|prop)_[1-9][0-9]*$")]
SegmentId = Annotated[str, Field(pattern=r"^segment_[1-9][0-9]*$")]


class CreativeModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class StoryEvent(CreativeModel):
    event_id: EventId
    summary: Text
    source_record_ids: list[str] = Field(default_factory=list)


class SourceDialogue(CreativeModel):
    dialogue_id: EventId
    speaker: Text
    text: Text
    source_record_ids: list[str] = Field(default_factory=list)
    locked: bool = True


class SceneSpec(CreativeModel):
    scene_id: EventId
    setting: Text
    blocking: Text


class SegmentOutline(CreativeModel):
    segment_id: SegmentId
    index: int = Field(ge=1)
    summary: Text
    event_ids: list[EventId] = Field(min_length=1)
    duration_seconds: SegmentSeconds = 15
    scene_id: str = ""
    dialogue_ids: list[EventId] = Field(default_factory=list)


class StorySpec(CreativeModel):
    schema_version: Literal[1, 2] = 1
    version: int = Field(default=0, ge=0)
    title: Text
    premise: Text
    source_record_ids: list[str] = Field(default_factory=list)
    locked_requirements: list[Text] = Field(default_factory=list)
    events: list[StoryEvent] = Field(min_length=1)
    dialogues: list[SourceDialogue] = Field(default_factory=list)
    scenes: list[SceneSpec] = Field(default_factory=list)
    visual_style: Text
    total_duration_seconds: int = Field(ge=5)
    segments: list[SegmentOutline] = Field(min_length=1)

    @model_validator(mode="after")
    def coherent_chapter(self):
        if sum(segment.duration_seconds for segment in self.segments) != self.total_duration_seconds:
            raise ValueError("segment durations must sum to total_duration_seconds")
        count = len(self.segments)
        expected = [(f"segment_{i}", i) for i in range(1, count + 1)]
        if [(s.segment_id, s.index) for s in self.segments] != expected:
            raise ValueError("segments must be ordered segment_1..N with matching indexes")
        event_ids = [event.event_id for event in self.events]
        dialogue_ids = [line.dialogue_id for line in self.dialogues]
        if len(event_ids) != len(set(event_ids)):
            raise ValueError("event_id must be unique")
        if len(dialogue_ids) != len(set(dialogue_ids)):
            raise ValueError("dialogue_id must be unique")
        assigned = {key for segment in self.segments for key in segment.event_ids}
        if assigned != set(event_ids):
            raise ValueError("segment outlines must cover every event and use only known event IDs")
        if self.schema_version == 2:
            scene_ids = [scene.scene_id for scene in self.scenes]
            if not scene_ids or len(scene_ids) != len(set(scene_ids)):
                raise ValueError("v2 scenes must be nonempty with unique scene_id values")
            if any(segment.scene_id not in scene_ids for segment in self.segments):
                raise ValueError("every v2 segment must reference a known scene_id")
            assigned_lines = [key for segment in self.segments for key in segment.dialogue_ids]
            if sorted(assigned_lines) != sorted(dialogue_ids):
                raise ValueError("segment dialogue_ids must cover every story dialogue exactly once")
        return self


class ManagerStorySpec(StorySpec):
    """New manager writes use v2; StorySpec still reads frozen v1 artifacts."""

    schema_version: Literal[2] = 2


class AssetSpec(CreativeModel):
    asset_id: str = Field(default="", pattern=r"^$|^(character|location|prop)_[1-9][0-9]*$")
    version: int = Field(default=0, ge=0)
    kind: Literal["character", "location", "prop"]
    name: Text
    description: str = Field(default="", max_length=60_000)
    image_prompt: Text
    image_prompt_format: Literal["legacy_compiled", "manager_final"] = "legacy_compiled"
    reference_id: str | None = Field(
        default=None,
        description="ID of an existing task upload to reuse unchanged; never a URL. Omit to generate an image.",
    )

    @model_validator(mode="after")
    def stable_kind(self):
        if self.asset_id and not self.asset_id.startswith(self.kind + "_"):
            raise ValueError("asset_id prefix must match kind")
        return self


class ManagerAssetSpec(AssetSpec):
    """Manager writes complete image text; older saved assets remain readable."""

    image_prompt_format: Literal["manager_final"] = "manager_final"


class ShotDialogue(CreativeModel):
    speaker: Text
    text: Text
    source_dialogue_id: EventId | None = None
    start_seconds: float | None = Field(default=None, ge=0, lt=15)
    end_seconds: float | None = Field(default=None, gt=0, le=15)

    @model_validator(mode="after")
    def dialogue_timing(self):
        if (self.start_seconds is None) != (self.end_seconds is None):
            raise ValueError("dialogue timing requires both start_seconds and end_seconds")
        if self.start_seconds is not None and self.end_seconds <= self.start_seconds:
            raise ValueError("dialogue end_seconds must be greater than start_seconds")
        return self


class Shot(CreativeModel):
    shot_id: EventId
    start_seconds: float = Field(ge=0, lt=15)
    end_seconds: float = Field(gt=0, le=15)
    action: Text
    camera: str = Field(default="", max_length=10_000)
    dialogue: list[ShotDialogue] = Field(default_factory=list)
    asset_ids: list[AssetId] = Field(default_factory=list)
    source_event_ids: list[EventId] = Field(min_length=1)

    @model_validator(mode="after")
    def positive_duration(self):
        if self.end_seconds <= self.start_seconds:
            raise ValueError("shot end_seconds must be greater than start_seconds")
        for line in self.dialogue:
            if line.start_seconds is not None and (
                line.start_seconds < self.start_seconds or line.end_seconds > self.end_seconds
            ):
                raise ValueError("dialogue timing must be inside its shot")
        return self


class ShotPlan(CreativeModel):
    segment_id: SegmentId
    index: int = Field(ge=1)
    version: int = Field(default=0, ge=0)
    duration_seconds: SegmentSeconds = 15
    entry_state: str = Field(default="", max_length=10_000)
    exit_state: str = Field(default="", max_length=10_000)
    # 宿主只为新写的英文落幅保存此标记；老分镜的落幅可能以项目语言记录。
    exit_state_language: SkipJsonSchema[Literal["en"] | None] = None
    transition: Literal["continue", "cut"] = "cut"
    transition_reason: str = Field(default="", max_length=10_000)
    shots: list[Shot] = Field(min_length=1)
    asset_ids: list[AssetId] = Field(default_factory=list)
    video_prompt: Text
    video_prompt_format: Literal["legacy_compiled", "manager_final"] = "legacy_compiled"
    source_event_ids: list[EventId] = Field(min_length=1)

    @model_validator(mode="after")
    def coherent_segment(self):
        if self.segment_id != f"segment_{self.index}":
            raise ValueError("segment_id must match index")
        cursor = 0.0
        shot_ids = []
        for shot in self.shots:
            if abs(shot.start_seconds - cursor) > 0.001:
                raise ValueError("shots must cover the segment in order without gaps or overlap")
            cursor = shot.end_seconds
            shot_ids.append(shot.shot_id)
        if abs(cursor - self.duration_seconds) > 0.001:
            raise ValueError("shots must cover the full segment duration_seconds")
        if len(set(shot_ids)) != len(shot_ids):
            raise ValueError("shot_id must be unique within a segment")
        if len(set(self.asset_ids)) != len(self.asset_ids):
            raise ValueError("segment asset_ids must be unique")
        used_assets = {key for shot in self.shots for key in shot.asset_ids}
        if used_assets != set(self.asset_ids):
            raise ValueError("segment asset_ids must exactly match the assets used by shots")
        used_events = {key for shot in self.shots for key in shot.source_event_ids}
        if used_events != set(self.source_event_ids):
            raise ValueError("source_event_ids must exactly match the events used by shots")
        return self


class ManagerShotPlan(ShotPlan):
    """New writes carry final text; old sealed plans retain their request identity."""

    video_prompt_format: Literal["manager_final"] = "manager_final"
    entry_state: str = Field(min_length=1, max_length=10_000, description=(
        "Required on every segment, including the opener and cuts: concrete screen positions/depth, "
        "body/face orientation, gaze and important prop ownership, hand grip or physical support. "
        "For continue, copy the planned previous exit_state; describe visible facts, not 'as before'."
    ))
    exit_state: str = Field(min_length=1, max_length=10_000, description=(
        "One concise English sentence stating planned end positions, orientations, prop ownership/support "
        "and visible action results that matter for the following shot. Keep required movement in the plan."
    ))
    opening_blocking: str | None = Field(default=None, max_length=10_000, exclude=True, description=(
        "Only when continuing a historical non-English exit_state: give its concrete English translation "
        "and use it verbatim to start the first timeline block. Otherwise omit."
    ))
    video_prompt: Text = Field(description=(
        "Complete final video prompt, sent unchanged. Read required H3 materials in an earlier turn. "
        "Write English visual direction, original-language dialogue, Image N bindings in asset_ids order, "
        "one 0-Ns: timeline and the required production controls. For continue, start its first block with "
        "the exact entry_state sentence inherited from the previous exit_state. Cuts establish their own opening. "
        "Follow video_prompt_contract.staging: explicit opening positions, orientation and prop state; "
        "simplify incidental interactions but preserve and clearly stage essential movement. "
        "The host never adds missing prose."
    ))
