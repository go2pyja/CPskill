"""单集剧本、导演分镜与最终生成输入的合同。镜号独立于生成段号。"""

from typing import Annotated, Literal

from pydantic import Field, model_serializer, model_validator

from .contracts import AssetId, CreativeModel, EventId, SegmentId, SegmentSeconds, SourceDialogue, StoryEvent, Text
from .staging import MAX_ON_SCREEN_PEOPLE

Seconds = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Digest = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]


class CharacterBio(CreativeModel):
    name: Text
    biography: Text
    asset_id: AssetId | None = Field(default=None, description="Existing character resource ID when writing from a saved character image.")

    @model_serializer(mode="wrap")
    def keep_existing_shape(self, handler):
        # 普通剧本和历史封版不新增空字段，避免改变已确认内容的摘要。
        data = handler(self)
        if self.asset_id is None:
            data.pop("asset_id", None)
        return data


class SceneBeat(CreativeModel):
    action: Text
    event_ids: list[EventId] = Field(default_factory=list)
    dialogue_ids: list[EventId] = Field(default_factory=list)


class EpisodeScene(CreativeModel):
    scene_id: EventId
    setting: Text
    layout_id: EventId | None = Field(default=None, description=(
        "For layout-first episodes, give every scene in the same important physical place the same "
        "stable ID, including revisits, reverse angles and day/night changes. Use null for an independent "
        "cutaway without spatial continuity. Historical scripts without this field use the scene ID."
    ))
    blocking: str = ""
    characters: list[str] = Field(default_factory=list)
    beats: list[SceneBeat] = Field(min_length=1)

    @model_serializer(mode="wrap")
    def keep_layout_assignment(self, handler):
        data = handler(self)
        if "layout_id" not in self.model_fields_set:
            data.pop("layout_id", None)
        return data


class EmotionPoint(CreativeModel):
    scene_id: EventId
    beat_number: int = Field(ge=1, description="1-based beat number in this scene.")
    label: str = Field(min_length=1, max_length=50, pattern=r"\S", description="Short label for the actual event.")
    intensity: float = Field(ge=0, le=10, allow_inf_nan=False, description="Audience emotional impact, 0 to 10.")
    reason: str = Field(min_length=1, max_length=240, pattern=r"\S", description="One sentence grounded in the scripted action or spoken line.")


class StoryEmotionCurve(CreativeModel):
    story_version: int = Field(ge=1)
    points: list[EmotionPoint] = Field(min_length=1)


class EpisodeStory(CreativeModel):
    """只保存当前一集；目标时长属于用户请求，精确段长在审导演分镜时分配。"""

    schema_version: Literal[3] = 3
    version: int = Field(default=0, ge=0)
    title: Text
    director_brief: Text
    synopsis: Text
    characters: list[CharacterBio] = Field(default_factory=list)
    scenes: list[EpisodeScene] = Field(min_length=1)
    events: list[StoryEvent] = Field(min_length=1)
    dialogues: list[SourceDialogue] = Field(default_factory=list)
    visual_style: Text
    source_record_ids: list[str] = Field(default_factory=list)
    locked_requirements: list[Text] = Field(default_factory=list)

    @model_validator(mode="after")
    def ordered_performance(self):
        scene_ids = [scene.scene_id for scene in self.scenes]
        characters = [character.name for character in self.characters]
        event_ids = [event.event_id for event in self.events]
        dialogue_ids = [line.dialogue_id for line in self.dialogues]
        for values in (scene_ids, characters, event_ids, dialogue_ids):
            if len(values) != len(set(values)):
                raise ValueError("scene, character, event and dialogue identifiers must each be unique")
        if any(name not in characters for scene in self.scenes for name in scene.characters):
            raise ValueError("unknown character in scene")
        beats = [beat for scene in self.scenes for beat in scene.beats]
        if {key for beat in beats for key in beat.event_ids} != set(event_ids):
            raise ValueError("scene beats must cover all and only the episode's events")
        if sorted(key for beat in beats for key in beat.dialogue_ids) != sorted(dialogue_ids):
            raise ValueError("each dialogue must be assigned to exactly one scene beat")
        if any(line.locked != bool(line.source_record_ids) for line in self.dialogues):
            raise ValueError("locked dialogue needs original source IDs; authored dialogue uses locked=false and no sources")
        return self


class OnScreenCast(CreativeModel):
    start_seconds: float = Field(ge=0, allow_inf_nan=False)
    end_seconds: Seconds
    characters: list[Text] = Field(max_length=MAX_ON_SCREEN_PEOPLE, description=(
        "All distinct physical people visible simultaneously in this interval, including background extras. "
        "Use individual scene character names, not a collective name hiding a crowd. "
        "Exclude offscreen voices; a plausible reflection of the same person "
        "is not a second character. Empty list means no visible people. Maximum three people."
    ))

    @model_validator(mode="after")
    def valid_interval(self):
        if self.end_seconds <= self.start_seconds:
            raise ValueError("on_screen_cast end_seconds must be greater than start_seconds")
        if len(self.characters) != len(set(self.characters)):
            raise ValueError("on_screen_cast must list each physical person once, not their reflections")
        return self


class DirectorShot(CreativeModel):
    shot_id: EventId
    continues_previous_shot: bool | None = None
    focus: Text = Field(description="The information the audience can see or hear in this shot.")
    camera: Text = Field(description="Framing, viewpoint and screen axis; move or cut when it serves the approved action.")
    action: Text = Field(description=(
        "Establish visible opening positions, body/face orientation, gaze and prop grip/support, then a "
        "readable action and outcome. Preserve required walking, training and physical events; simplify "
        "incidental transfers or stage essential interactions as clear causal beats, not universal stillness."
    ))
    sound: str = ""
    estimated_seconds: Seconds
    event_ids: list[EventId] = Field(default_factory=list)
    dialogue_ids: list[EventId] = Field(default_factory=list, description="Lines starting here, in speaking order.")
    continued_dialogue_ids: list[EventId] = Field(default_factory=list, description="Speech continuing from the preceding shot.")
    visual_needs: list[str] = Field(default_factory=list)
    on_screen_cast: list[OnScreenCast] | None = Field(default=None, min_length=1, description=(
        "Ordered local intervals covering 0..estimated_seconds without gaps or overlaps. "
        "At most three physical people per interval. Historical shots may omit this field."
    ))

    @model_validator(mode="after")
    def cast_timeline(self):
        if self.on_screen_cast is not None:
            cursor = 0.0
            for block in self.on_screen_cast:
                if abs(block.start_seconds - cursor) > 0.001:
                    raise ValueError("on_screen_cast must cover the shot without gaps or overlaps")
                cursor = block.end_seconds
            if abs(cursor - self.estimated_seconds) > 0.001:
                raise ValueError("on_screen_cast must cover 0..estimated_seconds exactly")
        return self

    @model_serializer(mode="wrap")
    def preserve_historical_shape(self, handler):
        data = handler(self)
        if self.on_screen_cast is None:
            # Old shot hashes and image/video seals must not gain a new null field.
            data.pop("on_screen_cast", None)
        if self.continues_previous_shot is None:
            data.pop("continues_previous_shot", None)
        return data


class DirectorScene(CreativeModel):
    scene_id: EventId
    shots: list[DirectorShot] = Field(min_length=1)
    version: int = Field(default=0, ge=0)


class ManagerDirectorShot(DirectorShot):
    on_screen_cast: list[OnScreenCast] = Field(min_length=1, description=(
        "Required on every newly authored shot. Declare the actual visible cast per time interval, "
        "covering 0..estimated_seconds. Split cast changes into intervals, each with at most three people. "
        "Use camera framing, entrances/exits or offscreen dialogue to preserve a larger scene cast; "
        "do not erase required actions or lines."
    ))


class ManagerDirectorScene(DirectorScene):
    shots: list[ManagerDirectorShot] = Field(min_length=1)


class GroupReference(CreativeModel):
    resource_id: AssetId
    purpose: Text


class VideoGroup(CreativeModel):
    segment_id: SegmentId
    shot_ids: list[EventId] = Field(min_length=1)
    request_seconds: SegmentSeconds
    entry_state: Text = Field(description=(
        "Concrete English opening state for every group, including cuts: subject positions/depth, "
        "body/face orientation, gaze, prop ownership and hand grip/support. Copy the prior exit_state "
        "when continuing; never substitute 'continue' or 'same as before' for visible facts."
    ))
    exit_state: Text = Field(description=(
        "Concrete English end positions, orientations, prop ownership/support and action outcomes "
        "for the next segment; do not freeze necessary movement to avoid describing it."
    ))
    transition: Literal["cut", "continue"]
    transition_reason: str = ""
    references: list[GroupReference] = Field(default_factory=list, description=(
        "Only assets needed for the approved visible action; offscreen speakers do not need extra visible cast. "
        "List assets in binding order. After the opening, include the approved floor plan only for "
        "mapped locations, so asset slots start at Image 3 there or Image 2 for independent cutaways "
        "(Image 1 in the original episode workflow). Plan reference changes before writing provider prose."
    ))


class VideoGroups(CreativeModel):
    groups: list[VideoGroup] = Field(min_length=1)
    version: int = Field(default=0, ge=0)


class ImageBinding(GroupReference):
    slot: int = Field(ge=1)
    asset_id: Text
    content_sha256: Digest
    s3_url: Text


class BoundGroup(CreativeModel):
    segment_id: SegmentId
    bindings_revision: Digest
    bindings: list[ImageBinding]


class VideoPlanInput(CreativeModel):
    segment_id: SegmentId
    bindings_revision: Digest
    video_prompt: Text = Field(description=(
        "Final unchanged provider prose using frozen Image N slots and one local timeline. "
        "Follow video_prompt_contract.staging: start with self-contained positions, orientations and prop "
        "grip/support; preserve essential motion, stage complex interactions in clear beats and state the ending."
    ))
    shot_end_seconds: list[Seconds] = Field(min_length=1, description="Planned local endpoints in the reviewed shot order; last equals request_seconds.")


class EpisodeVideoPlan(VideoPlanInput):
    version: int
    direction_digest: Digest
    bindings: list[ImageBinding]
