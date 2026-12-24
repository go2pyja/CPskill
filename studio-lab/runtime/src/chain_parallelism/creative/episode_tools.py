"""独立的单集写入协议，历史任务仍使用原有 StorySpec / ShotPlan 工具。"""

import json

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from chain_parallelism.config import MAX_CONCAT_CLIPS
from chain_parallelism.creative import episode_artifacts as artifacts
from chain_parallelism.creative.episode_contracts import (
    EmotionPoint,
    EpisodeStory,
    ManagerDirectorScene,
    VideoGroups,
    VideoPlanInput,
)
from chain_parallelism.creative.episode_skills import require_prior_reads


class VersionedWrite(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_version: int = Field(default=0, ge=0)


class PendingEpisodeWrite(VersionedWrite):
    payload: EpisodeStory


class SaveEpisode(PendingEpisodeWrite):
    emotion_points: list[EmotionPoint] = Field(min_length=1, description="Audience impact at selected beats in scene order, including rises and releases.")


class SaveScene(VersionedWrite):
    payload: ManagerDirectorScene


class SaveGroups(VersionedWrite):
    payload: VideoGroups


class SavePlan(VersionedWrite):
    payload: VideoPlanInput


def episode_write_tools(state, *, prompt_read_ids, asset_tool, max_clips=MAX_CONCAT_CLIPS, replay_old_story=False):
    """作者只能写当前步骤或返修前序产物；付费与封版交给审阅节点。"""
    dialog = state["dialog"]
    phase = dialog["phase"]
    revise = dialog.get("mode") == "revise"
    references = state["creative_references"]
    loaded = state.get("creative_loaded", []) if prompt_read_ids is None else prompt_read_ids
    group_limit = max_clips if state["request"]["production"].get("stop_after") == "video_concat" else MAX_CONCAT_CLIPS

    def commit(updated, name, item_id=""):
        state["artifacts"] = updated
        row = updated[name][item_id] if item_id else updated[name]
        return json.dumps({"status": "saved", "name": name, "item_id": item_id, "version": row["version"]})

    def save_story(payload, emotion_points=None, expected_version=0):
        require_prior_reads(references, loaded, "story")
        if state["request"]["production"].get("review_workflow") == "episode_v2":
            from .episode_v2_authoring import validate_story_scope
            validate_story_scope(state["artifacts"], payload, emotion_points, dialog.get("targets"),
                                 require_layout_ids="skill.shaowenwei-location-layout" in references)
        updated = artifacts.save_episode_story(
            state["artifacts"], payload, expected_version, records=state.get("records", {}),
            allow_source_rewrite=dialog.get("allow_source_rewrite", False),
            character_asset_id=dialog.get("character_asset_id"), emotion_points=emotion_points)
        return commit(updated, "story_spec")

    def save_scene(payload, expected_version=0):
        require_prior_reads(references, loaded, "preview")
        updated = artifacts.save_director_scene(state["artifacts"], payload, expected_version)
        return commit(updated, "director_storyboard", payload.scene_id)

    def save_groups(payload, expected_version=0):
        require_prior_reads(references, loaded, "preview")
        provider = (state["request"]["production"].get("video") or {}).get("provider")
        updated = artifacts.save_video_groups(state["artifacts"], payload, expected_version,
                                              max_clips=group_limit, provider=provider)
        return commit(updated, "video_groups")

    def save_plan(payload, expected_version=0):
        from chain_parallelism.creative.production import _options

        require_prior_reads(references, loaded, "video_plan")
        _, defaults = _options(state)
        updated = artifacts.save_video_plan(state["artifacts"], payload, expected_version,
                                            production=state["request"]["production"], audio=defaults["audio"])
        return commit(updated, "video_plan", payload.segment_id)

    tools = []
    if phase in {"character_image_plan", "character_image"}:
        return [asset_tool]
    if phase == "story" or revise:
        schema = PendingEpisodeWrite if replay_old_story else SaveEpisode
        tools.append(StructuredTool.from_function(save_story, name="save_story_spec", args_schema=schema,
            description="Save exactly this episode's director brief, synopsis, characters, ordered scene script and spoken lines. Read episode story references in a previous turn."))
    if phase == "preview" or revise and phase != "story":
        tools.extend([StructuredTool.from_function(save_scene, name="save_director_scene", args_schema=SaveScene,
            description="Save one scene's continuous ordered cinematic shots before final prompts. Keep stable shot IDs. Read S9 preview materials in a previous turn."),
            StructuredTool.from_function(save_groups, name="save_video_groups", args_schema=SaveGroups,
            description=f"Group the ordered shots into at most {group_limit} video requests and specify each group's image purposes. Preserve the shot IDs; no final video text at this stage."),
            asset_tool])
    if phase == "video_plan" or revise and phase in {"videos", "delivery"}:
        tools.append(StructuredTool.from_function(save_plan, name="save_video_plan", args_schema=SavePlan,
            description="Save one final video prompt and local shot end times using this segment's current, actual image bindings_revision. Read required S9/H3 references in a previous turn."))
    return tools
