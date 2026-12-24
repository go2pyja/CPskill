"""Pure, versioned artifact operations and the mandatory paid-production gate."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from chain_parallelism.creative.contracts import AssetSpec, ManagerShotPlan, ShotPlan, StorySpec
from chain_parallelism.creative.video_prompt import validate_opening_blocking


class ArtifactError(ValueError):
    """An actionable artifact, dependency or seal validation failure."""


class VersionConflict(ArtifactError):
    """The writer used an outdated artifact version; read before retrying."""


def empty_artifacts() -> dict[str, Any]:
    """创建故事、资产、分镜、封版和制作清单的初始容器，每次返回独立字典。"""
    return {
        "story_spec": None,
        "asset_specs": {},
        "shot_plan": {},
        "storyboard_seal": None,
        "render_manifest": {},
    }


def content_digest(value: Any) -> str:
    """对去除 version 计数后的内容计算稳定摘要，用于判断实际内容是否变化。"""
    def plain(item):
        if isinstance(item, dict):
            return {key: plain(val) for key, val in item.items() if key != "version"}
        if isinstance(item, list):
            return [plain(val) for val in item]
        return item

    encoded = json.dumps(plain(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _copy(artifacts: Mapping[str, Any]) -> dict[str, Any]:
    """深拷贝产物并补齐默认容器，避免保存操作直接修改传入的图状态。"""
    result = empty_artifacts()
    result.update(deepcopy(dict(artifacts)))
    return result


def _next_version(previous: dict | None, expected_version: int) -> int:
    """核对调用方读取的版本并生成下一版；版本过期时拒绝覆盖其他轮次的修改。"""
    current = (previous or {}).get("version", 0)
    if type(expected_version) is not int or expected_version != current:
        raise VersionConflict(f"version_conflict: expected {expected_version}, current {current}")
    return current + 1


def _validate_sources(story: StorySpec, record_ids=None, records=None) -> None:
    """核对故事引用的记录 ID；有原文时进一步确认锁定对白确实出自对应记录。"""
    if records is not None:
        record_ids = set(records)
    if record_ids is None:
        return
    used = set(story.source_record_ids)
    used.update(key for event in story.events for key in event.source_record_ids)
    used.update(key for line in story.dialogues for key in line.source_record_ids)
    unknown = used - set(record_ids)
    if unknown:
        raise ArtifactError(f"unknown source record IDs: {sorted(unknown)}")
    if records is not None:
        def source_text(value):
            # File names, metadata and attachment labels are not story evidence.
            text = value.get("raw_text", "") if isinstance(value, dict) else value
            return text if isinstance(text, str) else ""

        for line in story.dialogues:
            if line.locked and line.source_record_ids:
                originals = [source_text(records[key]) for key in line.source_record_ids]
                if not any(line.text in original for original in originals):
                    raise ArtifactError(f"locked dialogue {line.dialogue_id} is absent from its source records")


def save_story_spec(
    artifacts: Mapping[str, Any], payload: dict, expected_version: int = 0, *,
    record_ids=None, records=None, expected_duration: int | None = None,
    allow_source_rewrite: bool = False, prune_obsolete_plans: bool = False,
) -> dict[str, Any]:
    """校验并保存整章 StorySpec，返回新的产物字典。

    检查预期版本、原文引用、已锁定对白和请求时长；保存后递增故事版本，
    并清除旧封版，要求后续分镜基于当前故事重新通过整章校验。
    allow_source_rewrite 只由宿主的显式审阅授权开启；它放开旧对白不可改的限制，
    不跳过新引用原文校验，也不修改用户原始 records。
    """
    result = _copy(artifacts)
    version = _next_version(result.get("story_spec"), expected_version)
    story = StorySpec.model_validate(payload)
    _validate_sources(story, record_ids, records)
    previous_lines = (result.get("story_spec") or {}).get("dialogues", [])
    next_lines = {line.dialogue_id: line.model_dump() for line in story.dialogues}
    for line in previous_lines:
        if not allow_source_rewrite and line.get("locked") and line.get("source_record_ids"):
            if next_lines.get(line["dialogue_id"]) != line:
                raise ArtifactError(f"locked source dialogue {line['dialogue_id']} cannot be removed or rewritten")
    if expected_duration is not None and story.total_duration_seconds != expected_duration:
        raise ArtifactError("story duration must match the production request")
    result["story_spec"] = {**story.model_dump(), "version": version}
    if prune_obsolete_plans:
        # 只由审阅宿主开启：删减章节后移除不再存在的分镜，避免旧段永久阻止封版。
        # 原始用户 records 与媒体账本不改；保留下来的分镜仍需逐段通过当前故事校验。
        planned = {segment.segment_id for segment in story.segments}
        result["shot_plan"] = {key: value for key, value in result["shot_plan"].items() if key in planned}
    result["storyboard_seal"] = None
    return result


def save_asset_spec(
    artifacts: Mapping[str, Any], payload: dict, expected_version: int = 0, *,
    reference_ids=None,
) -> dict[str, Any]:
    """保存人物、场景或道具的文字资产设计，不调用生图服务。

    新资产由程序分配稳定 ID，修改已有资产时核对版本和上传参考图 ID。
    返回更新后的产物副本并清除旧封版；保留历史提示词字段形态以兼容付费任务摘要。
    """
    result = _copy(artifacts)
    asset = AssetSpec.model_validate(payload)
    assets = result["asset_specs"]
    if asset.asset_id:
        if asset.asset_id not in assets:
            raise ArtifactError("new asset IDs are assigned by the program; omit asset_id when creating")
        asset_id = asset.asset_id
    else:
        if any(item["kind"] == asset.kind and item["name"] == asset.name for item in assets.values()):
            raise ArtifactError("asset with this kind and name already exists; update its asset_id")
        numbers = [int(key.rsplit("_", 1)[1]) for key in assets if key.startswith(asset.kind + "_")]
        asset_id = f"{asset.kind}_{max(numbers, default=0) + 1}"
    version = _next_version(assets.get(asset_id), expected_version)
    if asset.reference_id and reference_ids is not None and asset.reference_id not in set(reference_ids):
        raise ArtifactError(f"unknown uploaded reference_id: {asset.reference_id}")
    saved = asset.model_dump()
    if asset.image_prompt_format == "legacy_compiled":
        # Preserve the exact historical dictionary used by seals and paid jobs.
        saved.pop("image_prompt_format")
    assets[asset_id] = {**saved, "asset_id": asset_id, "version": version}
    result["storyboard_seal"] = None
    return result


def _validate_segment(
    story: StorySpec, segment: ShotPlan, assets: Mapping[str, Any],
    segments: Mapping[str, Any],
) -> None:
    """核对单段分镜与故事计划的一致性，包括时长、事件、资产、对白和前后段衔接。"""
    outline = next((part for part in story.segments if part.segment_id == segment.segment_id), None)
    if outline is None or outline.index != segment.index:
        raise ArtifactError(f"segment is not in the chapter plan: {segment.segment_id}")
    if segment.duration_seconds != outline.duration_seconds:
        raise ArtifactError(f"{segment.segment_id} duration must match its planned duration_seconds")
    if set(segment.source_event_ids) != set(outline.event_ids):
        raise ArtifactError(f"{segment.segment_id} must cover exactly its planned source events")
    unknown_assets = set(segment.asset_ids) - set(assets)
    if unknown_assets:
        raise ArtifactError(f"unknown asset IDs: {sorted(unknown_assets)}")
    if story.schema_version == 2:
        if not segment.entry_state.strip() or not segment.exit_state.strip():
            raise ArtifactError(f"{segment.segment_id} requires entry_state and exit_state")
        if segment.transition == "cut":
            if not segment.transition_reason.strip():
                raise ArtifactError(f"{segment.segment_id} cut requires a transition_reason, including the opening")
        else:
            previous_id = f"segment_{segment.index - 1}"
            previous = segments.get(previous_id)
            if previous is None:
                raise ArtifactError(f"{segment.segment_id} continue requires the previous segment to be saved first")
            previous_outline = story.segments[segment.index - 2]
            if previous_outline.scene_id != outline.scene_id:
                raise ArtifactError(f"{segment.segment_id} changes scene and must use a cut with a reason")
            if " ".join(segment.entry_state.split()) != " ".join(previous.get("exit_state", "").split()):
                raise ArtifactError(f"{segment.segment_id} entry_state must continue the previous exit_state exactly")
    dialogue_by_id = {line.dialogue_id: line for line in story.dialogues}
    actual_dialogue_ids = []
    for shot in segment.shots:
        for line in shot.dialogue:
            if line.source_dialogue_id is None:
                if story.schema_version == 2:
                    raise ArtifactError("v2 dialogue requires a source_dialogue_id from the complete story dialogue")
                continue
            actual_dialogue_ids.append(line.source_dialogue_id)
            source = dialogue_by_id.get(line.source_dialogue_id)
            if source is None:
                raise ArtifactError(f"unknown source_dialogue_id: {line.source_dialogue_id}")
            if (source.locked or story.schema_version == 2) and (
                line.speaker != source.speaker or line.text != source.text
            ):
                raise ArtifactError(f"story dialogue {source.dialogue_id} must retain its exact speaker and text")
    if story.schema_version == 2 and sorted(actual_dialogue_ids) != sorted(outline.dialogue_ids):
        raise ArtifactError(f"{segment.segment_id} must contain every planned dialogue exactly once")


def _validate_manager_blocking(segment: ManagerShotPlan, plans: Mapping[str, Any]) -> str | None:
    """核对新写的开场与落幅；只读历史分镜的通道不触发此规则。"""
    if segment.transition == "continue":
        previous = plans.get(f"segment_{segment.index - 1}")
        if not previous or not previous.get("exit_state"):
            raise ArtifactError("a continue transition requires a previous planned exit_state; "
                                "establish a cut for the opening or a new scene")
        if segment.opening_blocking and previous.get("exit_state_language") == "en":
            raise ArtifactError("opening_blocking is only for translating a historical exit_state; "
                                "use the previous planned English exit_state verbatim")
        opening = segment.opening_blocking or previous["exit_state"]
        if not re.search(r"[a-zA-Z]", opening):
            raise ArtifactError("opening_blocking: translate the historical entry_state into an English "
                                "opening sentence; keep entry_state equal to the saved previous exit_state")
        try:
            validate_opening_blocking(segment.video_prompt, opening)
        except ValueError as exc:
            raise ArtifactError(str(exc)) from exc
    elif segment.opening_blocking:
        raise ArtifactError("opening_blocking is only for a continue transition; write a fresh opening for a cut")

    prior = plans.get(segment.segment_id, {})
    # 编辑老镜头但保留原落幅时，下段仍可翻译它；新写的落幅应直接用于英文提示词。
    if prior.get("exit_state") == segment.exit_state and not prior.get("exit_state_language"):
        return None
    if not re.search(r"[a-zA-Z]", segment.exit_state):
        raise ArtifactError("exit_state: write a concise English sentence describing the final blocking and action")
    return "en"


def save_shot_plan(artifacts: Mapping[str, Any], payload: dict | ManagerShotPlan,
                   expected_version: int = 0) -> dict[str, Any]:
    """在已有 StorySpec 的基础上保存一段分镜及完整视频提示词。

    核对版本与故事依赖后，更新该段、递增版本并使旧封版失效。
    一次只保存调用方提交的段，分批写哪些段由 Manager 的工具调用决定。
    """
    result = _copy(artifacts)
    if result.get("story_spec") is None:
        raise ArtifactError("save StorySpec before writing a segment")
    segment = payload if isinstance(payload, ManagerShotPlan) else ShotPlan.model_validate(payload)
    version = _next_version(result["shot_plan"].get(segment.segment_id), expected_version)
    story = StorySpec.model_validate(result["story_spec"])
    _validate_segment(story, segment, result["asset_specs"], result["shot_plan"])
    saved = segment.model_dump(exclude={"exit_state_language"})
    language = (_validate_manager_blocking(segment, result["shot_plan"])
                if isinstance(segment, ManagerShotPlan) else segment.exit_state_language)
    if language:
        saved["exit_state_language"] = language
    if segment.video_prompt_format == "legacy_compiled":
        # Old seals hash the exact stored dictionary, including absent fields.
        saved.pop("video_prompt_format")
    result["shot_plan"][segment.segment_id] = {**saved, "version": version}
    result["storyboard_seal"] = None
    return result


def segment_digest(artifacts: Mapping[str, Any], segment_id: str) -> str:
    """计算一段分镜及所引用故事、对白、资产、场景等依赖的内容摘要。

    连续镜头还包含上一段的结束状态；摘要用于识别真正受修改影响的媒体段。
    """
    segment = artifacts["shot_plan"][segment_id]
    story = artifacts["story_spec"]
    event_ids = set(segment.get("source_event_ids", []))
    dialogue_ids = {
        line.get("source_dialogue_id")
        for shot in segment.get("shots", []) for line in shot.get("dialogue", [])
    }
    outline = next((part for part in story.get("segments", []) if part["segment_id"] == segment_id), None)
    dependencies = {
        "segment": segment,
        "visual_style": story.get("visual_style"),
        "outline": outline,
        "events": [event for event in story.get("events", []) if event["event_id"] in event_ids],
        "dialogues": [line for line in story.get("dialogues", []) if line["dialogue_id"] in dialogue_ids],
        "assets": {key: artifacts.get("asset_specs", {}).get(key) for key in segment.get("asset_ids", [])},
    }
    if story.get("schema_version", 1) == 2:
        scene_id = (outline or {}).get("scene_id")
        dependencies["scene"] = next((scene for scene in story.get("scenes", []) if scene["scene_id"] == scene_id), None)
        if segment.get("transition") == "continue":
            previous = artifacts.get("shot_plan", {}).get(f"segment_{segment['index'] - 1}", {})
            dependencies["previous_exit_state"] = previous.get("exit_state")
    return content_digest(dependencies)


def changed_segments(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    """比较修改前后的分段依赖摘要，按段序返回新增、删除或需要重新制作的段 ID。"""
    candidates = set(before.get("shot_plan", {})) | set(after.get("shot_plan", {}))
    changed = []
    for key in sorted(candidates, key=lambda value: int(value.rsplit("_", 1)[1])):
        if key not in before.get("shot_plan", {}) or key not in after.get("shot_plan", {}):
            changed.append(key)
        elif segment_digest(before, key) != segment_digest(after, key):
            changed.append(key)
    return changed


def _make_seal(artifacts: Mapping[str, Any]) -> dict[str, Any]:
    """复核整章计划、分镜覆盖、对白和 ID 一致性，生成带依赖摘要的封版凭据。"""
    story = StorySpec.model_validate(artifacts.get("story_spec"))
    assets = artifacts.get("asset_specs", {})
    for key, raw in assets.items():
        asset = AssetSpec.model_validate(raw)
        if asset.asset_id != key:
            raise ArtifactError("asset key does not match its program-assigned asset_id")
    expected = [part.segment_id for part in story.segments]
    segments = artifacts.get("shot_plan", {})
    if set(expected) != set(segments):
        raise ArtifactError(f"seal requires every planned segment, with no extras: {expected}")
    used_assets = set()
    used_dialogues = set()
    shot_ids = set()
    for key in expected:
        segment = ShotPlan.model_validate(segments[key])
        if segment.segment_id != key:
            raise ArtifactError("segment map key does not match segment_id")
        _validate_segment(story, segment, assets, segments)
        used_assets.update(segment.asset_ids)
        for shot in segment.shots:
            if shot.shot_id in shot_ids:
                raise ArtifactError("shot_id must be unique across the chapter")
            shot_ids.add(shot.shot_id)
            used_dialogues.update(line.source_dialogue_id for line in shot.dialogue if line.source_dialogue_id)
    missing = [line.dialogue_id for line in story.dialogues
               if (line.locked or story.schema_version == 2) and line.dialogue_id not in used_dialogues]
    if missing:
        raise ArtifactError(f"locked source dialogues are missing from the chapter: {missing}")
    seal = {
        "schema_version": story.schema_version,
        "story_digest": content_digest(artifacts["story_spec"]),
        "segment_ids": expected,
        "total_duration_seconds": story.total_duration_seconds,
        "asset_digests": {key: content_digest(assets[key]) for key in sorted(used_assets)},
        "segment_digests": {key: segment_digest(artifacts, key) for key in expected},
    }
    return {**seal, "digest": content_digest(seal)}


def seal_storyboard(
    artifacts: Mapping[str, Any], *, record_ids=None, records=None,
    reference_ids=None, expected_duration: int | None = None,
) -> dict[str, Any]:
    """对完整章节封版，返回包含 storyboard_seal 的产物副本。

    原文、时长、上传引用和全部分镜必须同时通过校验；封版只确认创作内容，
    后续是否进入付费媒体制作仍由主图依据请求停止点决定。
    """
    result = _copy(artifacts)
    story = StorySpec.model_validate(result.get("story_spec"))
    _validate_sources(story, record_ids, records)
    if expected_duration is not None and story.total_duration_seconds != expected_duration:
        raise ArtifactError("story duration must match the production request")
    if reference_ids is not None:
        unknown = {
            item["reference_id"] for item in result["asset_specs"].values()
            if item.get("reference_id") and item["reference_id"] not in set(reference_ids)
        }
        if unknown:
            raise ArtifactError(f"unknown uploaded reference IDs: {sorted(unknown)}")
    result["storyboard_seal"] = _make_seal(result)
    return result


def require_storyboard_seal(artifacts: Mapping[str, Any]) -> dict[str, Any]:
    """在提交图片或视频前重新计算封版并与已存凭据比较。

    未封版或封版后内容发生变化时立即拒绝制作；一致时返回封版副本供执行器使用。
    """
    existing = artifacts.get("storyboard_seal")
    if not existing:
        raise ArtifactError("storyboard_not_sealed: finish and seal the complete chapter before production")
    fresh = _make_seal(artifacts)
    if existing != fresh:
        raise ArtifactError("storyboard_seal_stale: creative content changed; validate and seal again")
    return deepcopy(fresh)
