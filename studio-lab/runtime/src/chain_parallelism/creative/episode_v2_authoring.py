"""Versioned creative writes for the layout-first, human-reviewed episode."""

import json
from collections import Counter
from typing import Annotated, Literal

from langchain_core.tools import StructuredTool
from pydantic import Field, PlainValidator, ValidationError, model_validator
from pydantic.json_schema import SkipJsonSchema

from chain_parallelism.api_services.video_routes import VideoCatalog

from . import episode_artifacts as legacy
from .artifacts import ArtifactError, _next_version
from .contracts import AssetId, CreativeModel, EventId, ManagerAssetSpec, SegmentId, Text
from .episode_contracts import (
    GroupReference,
    ManagerDirectorScene,
    ManagerDirectorShot,
    Seconds,
    VideoGroup,
    VideoGroups,
)
from .episode_image_revision import (
    authored_image_revision,
    bound_pixel_revision,
    image_pixel_revision,
)
from .episode_layouts import layout_id_for_scene, layout_ids, same_location
from .episode_portraits import require_visible_portraits
from .episode_timing import rounded_schedule, shot_endpoints
from .episode_tools import VersionedWrite
from .image_prompt import (
    SCENE_LAYOUT_PREFIX_V1,
    SCENE_LAYOUT_PREFIX_V2,
    scene_layout_version,
    validate_image_prompt,
)
from .video_prompt import validate_final_prompt, validate_opening_blocking


class Estimate(VersionedWrite):
    estimated_ms: int = Field(gt=0, description="Unrounded total performance estimate in milliseconds.")
    reason: Text


class Layout(VersionedWrite):
    layout_id: EventId | None = Field(default=None, description="Important physical place ID from the script. Submit one plan for all scenes sharing it.")
    scene_id: EventId | None = Field(default=None, description="Older callers may identify the plan by a scene that uses it.")
    image_prompt: Text


class LayoutDirectorShot(ManagerDirectorShot):
    continues_previous_shot: bool = Field(description=(
        "True when this beat stays in the previous shot's uninterrupted camera take, including a pan, "
        "track or push-in. False for the scene opening or a visible edit (insert, reverse angle, new framing); "
        "describe that cut in camera. A fresh shot ID or slight reframing does not break the take. "
        "Fit each uncut take in one VP clip, at most 15 seconds or the shorter fixed clip duration."
    ))


class LayoutDirectorScene(ManagerDirectorScene):
    shots: list[LayoutDirectorShot] = Field(min_length=1)


class Draft(VersionedWrite):
    payload: LayoutDirectorScene


def _strip_empty_annotations(value, fields, *, asset=False):
    """Drop blank model annotations only on this object, never on declared fields."""
    if not isinstance(value, dict):
        return value
    result = value.copy()
    for key, note in value.items():
        if not isinstance(key, str) or key in fields or not key.endswith(("_note", "_placeholder")):
            continue
        field = key.rsplit("_", 1)[0]
        if not field or not (note is None or isinstance(note, str) and not note.strip()):
            continue
        if asset and field in ("image_prompt", "description"):
            body = value.get("payload", value)
            text = body.get(field) if isinstance(body, dict) else None
            if not isinstance(text, str) or not text.strip():
                continue
        del result[key]
    return result


def strip_null_asset_notes(value, fields=()):
    """An empty annotation cannot replace the asset description or prompt."""
    return _strip_empty_annotations(value, fields, asset=True)


class NewSubject(CreativeModel):
    action: Literal["create"]


class NewVariant(CreativeModel):
    action: Literal["add_variant"]
    subject_id: AssetId = Field(description="Base subject's item_id.")
    variant_id: EventId = Field(description="New state key, unique within this subject. Never default.")


class UpdateVariant(CreativeModel):
    action: Literal["update"]
    asset_id: AssetId = Field(description="Exact item_id of the saved state to edit.")
    expected_version: int = Field(ge=1, description="Current version from the receipt or register.")


# The gateway inlines the three branches and drops $defs. Keep the discriminator
# for validation only, since its schema mapping would point at removed definitions.
AssetTarget = Annotated[
    NewSubject | NewVariant | UpdateVariant,
    Field(discriminator="action", json_schema_extra=lambda schema: schema.pop("discriminator", None)),
]


class VariantBody(ManagerAssetSpec):
    # Old tool calls carry storage metadata here. Keep it out of new model requests.
    asset_id: SkipJsonSchema[AssetId | Literal[""]] = ""
    version: SkipJsonSchema[int] = Field(default=0, ge=0)
    image_prompt_format: SkipJsonSchema[Literal["manager_final"]] = "manager_final"
    reference_id: str | None = Field(
        default=None, description="Task upload ID only. Omit to generate on create or preserve on update. Explicit null clears an ordinary upload.")


class Variant(VersionedWrite):
    payload: VariantBody
    target: AssetTarget | SkipJsonSchema[None] = Field(
        default_factory=lambda: None, description="Choose one action. Omission creates a new default subject.")
    edit_instruction: Text | None = Field(default=None, description="For edit mode only: describe the requested change to the current image, identifying what to preserve. The host assigns reference numbers. Keep payload.image_prompt as the complete description of the desired result for future regeneration.")
    scene_id: EventId | None = Field(default=None, description="Script scene_id required for a new location state. Omit on update to keep the current scene.")
    required: bool | SkipJsonSchema[None] = Field(default_factory=lambda: None, description="Defaults to true on creation. Omit on update to preserve.")
    selected: bool | SkipJsonSchema[None] = Field(default_factory=lambda: None, description="Select an additional requested state. Omit on update to preserve.")
    # Accept recorded calls using the original flat identity fields, never a mixture.
    expected_version: SkipJsonSchema[int] = Field(default=0, ge=0)
    subject_id: SkipJsonSchema[AssetId | None] = None
    variant_id: SkipJsonSchema[EventId | None] = None

    @model_validator(mode="before")
    @classmethod
    def check_arguments(cls, value):
        value = strip_null_asset_notes(value, cls.model_fields)
        if isinstance(value, dict):
            for key in ("target", "variant_id", "required", "selected"):
                if key in value and value[key] is None:
                    raise ValueError(f"Omit {key} instead of sending null")
            if "target" in value:
                body = value.get("payload")
                if ({"expected_version", "subject_id", "variant_id"} & value.keys()
                        or isinstance(body, dict) and {"asset_id", "version", "image_prompt_format"} & body.keys()):
                    raise ValueError("Use target alone for identity and version. Remove payload.asset_id, "
                                     "payload.version, payload.image_prompt_format and top-level identity fields.")
        return value


def _existing_asset_error(key, spec):
    version = spec.get("version")
    target = {"action": "update", "asset_id": key, "expected_version": version}
    hint = f"target={json.dumps(target)}" if version else "target.action=update with the saved item_id and version"
    return ArtifactError(
        f"Asset already exists. To edit it use {hint}. Remove subject_id, variant_id, expected_version "
        "from the top level and asset_id, version, image_prompt_format from payload. "
        "For a different state use target.action=add_variant with subject_id and a new non-default variant_id.")


class Groups(VersionedWrite):
    payload: VideoGroups = Field(description=(
        "Keep every director no-cut take in a single VP request. Across independent clips, transition=continue "
        "matches visible action across an edit; restate entry state and establish the new framing in the opening "
        "image. List visual asset variants needed anywhere in each segment, including later entrances."
    ))

    @model_validator(mode="before")
    @classmethod
    def strip_annotations(cls, value):
        request = _strip_empty_annotations(value, cls.model_fields)
        if not isinstance(request, dict) or not isinstance(request.get("payload"), dict):
            return request
        payload = request["payload"] = _strip_empty_annotations(request["payload"], VideoGroups.model_fields)
        if isinstance(payload.get("groups"), list):
            payload["groups"] = [_strip_empty_annotations(row, VideoGroup.model_fields) for row in payload["groups"]]
            for row in payload["groups"]:
                if isinstance(row, dict) and isinstance(row.get("references"), list):
                    row["references"] = [_strip_empty_annotations(ref, GroupReference.model_fields)
                                         for ref in row["references"]]
        return request


class PromptPair(CreativeModel):
    segment_id: SegmentId
    image_prompt: Text
    edit_instruction: Text | None = Field(default=None, description="For edit mode only: state the requested change to the existing opening and what stays. Refer to subjects by name; the host assigns image slots. Keep image_prompt as a complete standalone description for future regeneration.")
    video_prompt: Text = Field(description="Image 1 is the opening. For a mapped location, Image 2 is the floor plan. For an independent cutaway, assets start at Image 2. Cite assets in group.references order followed by any remaining reference_ids and explain each image's visible role.")
    shot_end_seconds: list[Seconds] | None = Field(
        default=None, min_length=1, description=(
            "Omit to derive the cuts from the director. For custom cuts provide one cumulative endpoint "
            "per shot in order. The host sets the final endpoint to the booked request_seconds."
        ))
    reference_ids: list[AssetId] = Field(default_factory=list, description="Selected visual variants for the opening, including the location photo for an important place. An independent cutaway needs only its relevant assets. Up to seven unique assets with a plan, eight without, across group.references and reference_ids.")
    expected_version: int = Field(default=0, ge=0)

    @model_validator(mode="before")
    @classmethod
    def strip_annotations(cls, value):
        return _strip_empty_annotations(value, cls.model_fields)


class Pairs(CreativeModel):
    # 工具仍向模型公开完整 PromptPair 合同。列表内逐项校验，某段缺字段时其他段仍能保存。
    pairs: list[Annotated[object, PlainValidator(lambda value: value, json_schema_input_type=PromptPair)]] = Field(
        min_length=1, description="One or more prompt pairs. Submit only new or failed segments.")

    @model_validator(mode="before")
    @classmethod
    def strip_annotations(cls, value):
        return _strip_empty_annotations(value, cls.model_fields)


class PromptPairSaveError(ArtifactError):
    """将逐段处理结果交给 Manager；错误回执与成功写入在同一个图节点落盘。"""

    def __init__(self, receipt):
        self.receipt = receipt
        messages = []
        for issue in receipt["failed"]:
            target = issue["segment_id"] or f"pairs[{issue['index']}]"
            messages.append(f"{target}: {issue['error']}")
        super().__init__("\n".join(messages))


class RevisePrompt(VersionedWrite):
    expected_version: int = Field(ge=1)
    segment_id: SegmentId
    image_prompt: Text | None = None
    edit_instruction: Text | None = Field(default=None, description="Required for an opening image in edit mode, together with a standalone image_prompt for the revised opening. The renderer sends only the edit instruction to the image model.")
    video_prompt: Text | None = None


def _check_target(state, key):
    targets = state["dialog"].get("targets") or []
    if targets and key not in targets:
        raise ArtifactError(f"Only the selected items may be changed: {targets}")


def _scenes(artifacts):
    return {s["scene_id"] for s in artifacts["story_spec"]["scenes"]}


def validate_story_scope(artifacts, script, points, targets, *, require_layout_ids=False):
    """A scene-level rewrite preserves other scenes and the lines/people used there."""
    if require_layout_ids:
        existing = {s["scene_id"]: s for s in (artifacts.get("story_spec") or {}).get("scenes", [])}
        missing = [s.scene_id for s in script.scenes if "layout_id" not in s.model_fields_set
                   and existing.get(s.scene_id) != s.model_dump()]
        if missing:
            raise ArtifactError(f"{', '.join(missing)}: give every new or edited scene an explicit layout_id. "
                                "Reuse one ID per important physical location or write null for an independent cutaway.")
    if not targets:
        return
    old = artifacts["story_spec"]
    new = script.model_dump()
    fixed = [row for row in old["scenes"] if row["scene_id"] not in targets]
    if (not set(targets) <= _scenes(artifacts)
            or [s["scene_id"] for s in new["scenes"]] != [s["scene_id"] for s in old["scenes"]]
            or fixed != [row for row in new["scenes"] if row["scene_id"] not in targets]):
        raise ArtifactError("A scene-level rewrite must retain the other scenes and the approved scene order")
    for collection, field, ids in (
        ("events", "event_id", {k for s in fixed for b in s["beats"] for k in b["event_ids"]}),
        ("dialogues", "dialogue_id", {k for s in fixed for b in s["beats"] for k in b["dialogue_ids"]}),
        ("characters", "name", {k for s in fixed for k in s["characters"]}),
    ):
        if [r for r in new[collection] if r[field] in ids] != [r for r in old[collection] if r[field] in ids]:
            raise ArtifactError("A local change cannot replace story facts used by another scene")
    fixed_curve = [p for p in (artifacts.get("story_emotion_curve") or {}).get("points", [])
                   if p["scene_id"] not in targets]
    if points is not None and fixed_curve != [p.model_dump() for p in points if p.scene_id not in targets]:
        raise ArtifactError("Keep emotional beats for the unselected scenes")


def invalidate_story(before, after):
    """Keep unchanged scenes/visuals, withdraw approvals after a changed script."""
    old = before.get("story_spec") or {}
    new = after["story_spec"]
    if not old:
        return
    old_scenes = {s["scene_id"]: s for s in old["scenes"]}
    shared = all(old.get(k) == new.get(k) for k in ("visual_style", "locked_requirements"))
    unchanged = {s["scene_id"] for s in new["scenes"] if shared and old_scenes.get(s["scene_id"]) == s}
    active = _scenes(after)

    def performance_inputs(script, scene):
        beats = scene["beats"]
        events = {i for beat in beats for i in beat.get("event_ids", [])}
        lines = {i for beat in beats for i in beat.get("dialogue_ids", [])}
        names = set(scene.get("characters", []))
        return ([row for row in script.get("events", []) if row["event_id"] in events],
                [row for row in script.get("dialogues", []) if row["dialogue_id"] in lines],
                [row for row in script.get("characters", []) if row["name"] in names])

    places = set(layout_ids(before)).intersection(layout_ids(after)) if shared else set()
    for scene in new["scenes"]:
        sid = scene["scene_id"]
        previous = old_scenes.get(sid)
        place = layout_id_for_scene(after, sid)
        if previous and previous.get("layout_id", sid) == place and any(
            previous.get(field) != scene.get(field) for field in ("setting", "blocking")
        ):
            places.discard(place)
    matching_drafts = {
        s["scene_id"] for s in new["scenes"] if s["scene_id"] in unchanged
        and (layout_id_for_scene(after, s["scene_id"]) in places or s.get("layout_id", s["scene_id"]) is None)
        and performance_inputs(old, s) == performance_inputs(new, s)
    }
    for name, retain in (("layout_specs", places), ("layout_images", places), ("approved_layouts", places),
                         ("director_draft", matching_drafts), ("director_layout_revisions", matching_drafts)):
        if name in after:
            after[name] = {k: v for k, v in after[name].items() if k in retain}
    scene_for_place = {}
    for scene in new["scenes"]:
        place = scene.get("layout_id", scene["scene_id"])
        if place is not None:
            scene_for_place.setdefault(place, scene["scene_id"])
    missing = set()
    for key, variant in (after.get("asset_variants") or {}).items():
        sid = variant.get("scene_id")
        if not sid:
            continue
        if (after.get("asset_specs", {}).get(key) or {}).get("kind") == "location" and sid in old_scenes:
            place = old_scenes[sid].get("layout_id", sid)
            if sid in active and layout_id_for_scene(after, sid) == place:
                continue
            if place in scene_for_place:
                variant["scene_id"] = scene_for_place[place]
                continue
            missing.add(key)
        elif sid not in active:
            missing.add(key)
    for name in ("asset_specs", "asset_variants", "variant_images"):
        if missing and name in after:
            after[name] = {k: v for k, v in after[name].items() if k not in missing}
    if missing and "selected_variant_ids" in after:
        after["selected_variant_ids"] = [k for k in after["selected_variant_ids"] if k not in missing]
    after.update(director_estimate={}, director_storyboard={}, video_groups={}, prompt_pairs={})


def _receipt(name, version, **data):
    return json.dumps({"status": "saved", "name": name, "version": version, **data}, ensure_ascii=False)


def pair_direction(artifacts, group):
    """Content binding stays local even when the filmmaker revises another scene."""
    story, shots = legacy._ordered_shots(artifacts)
    return legacy._direction(story, shots, group)


def video_asset_references(artifacts, group, scene, opening_ids, *, frozen=()):
    """Freeze the ordered union of the whole segment's assets and its opening-specific assets."""
    sid = group["segment_id"]
    group_ids = [r["resource_id"] for r in group.get("references", [])]
    if len(group_ids) != len(set(group_ids)) or len(opening_ids) != len(set(opening_ids)):
        raise ArtifactError(f"{sid} 的分段或首帧素材清单内有重复 ID。")
    ids = list(dict.fromkeys([*group_ids, *opening_ids]))
    place = layout_id_for_scene(artifacts, scene)
    reserved = 2 if place is not None else 1
    limit = VideoCatalog.get("veyra-pro-direct").paths.max_reference_images - reserved
    if len(ids) > limit:
        raise ArtifactError(f"{sid} 选了 {len(ids)} 张不同资产图，当前分段最多 {limit} 张。请调整本段引用或拆分视频段。")
    selected = artifacts.get("selected_variant_ids") or []
    result = []
    frozen_revisions = {r["resource_id"]: r["revision"] for r in frozen}
    for rid in ids:
        variant = (artifacts.get("asset_variants") or {}).get(rid) or {}
        spec = (artifacts.get("asset_specs") or {}).get(rid) or {}
        row = (artifacts.get("variant_images") or {}).get(rid) or {}
        image = row.get("image") or {}
        if (not spec or not variant or not (variant.get("required") or rid in selected)
                or not row.get("revision") or image.get("resource_id") != rid
                or not image.get("asset_id") or not image.get("content_sha256")):
            raise ArtifactError(f"{sid} 的 {rid} 缺少已选择且生成完成的资产图。")
        if spec["kind"] == "location" and not same_location(artifacts, variant.get("scene_id"), scene):
            raise ArtifactError(f"{sid} 的 {rid} 场景图不属于当前场景 {scene}。")
        result.append({"resource_id": rid, "revision": bound_pixel_revision(artifacts, rid, frozen_revisions.get(rid)),
                       "asset_id": image["asset_id"], "content_sha256": image["content_sha256"]})
    return result


def pair_is_current(artifacts, group, pair):
    if not pair or pair.get("direction_digest") != pair_direction(artifacts, group):
        return False
    place = layout_id_for_scene(artifacts, pair["scene_id"])
    if pair.get("layout_id", pair["scene_id"]) != place:
        return False
    layout = (artifacts.get("approved_layouts") or {}).get(place)
    image = (artifacts.get("layout_images") or {}).get(place) or {}
    if pair.get("layout_revision") != layout:
        return False
    if place is not None and (not image.get("image") or not layout or image.get("revision") != layout):
        return False
    selected = set(artifacts.get("selected_variant_ids") or [])
    references = {}
    for rid in pair["reference_ids"]:
        variant = (artifacts.get("asset_variants") or {}).get(rid) or {}
        row = (artifacts.get("variant_images") or {}).get(rid) or {}
        if not (variant.get("required") or rid in selected) or not row.get("image") or not row.get("revision"):
            return False
        references[rid] = bound_pixel_revision(artifacts, rid, (pair.get("reference_revisions") or {}).get(rid))
    if pair.get("reference_revisions") != references:
        return False
    if "video_references" not in pair:
        return True  # This approved historical pair has a frozen two-input video prompt.
    try:
        return pair["video_references"] == video_asset_references(
            artifacts, group.model_dump(), pair["scene_id"], pair["reference_ids"], frozen=pair["video_references"])
    except ArtifactError:
        return False


def photography_candidates(state, artifacts):
    """Keep the last authored schedule and pairs in private checkpoint state through upstream reviews."""
    saved = state.get("creative_photography_candidates") or {}
    if not (artifacts.get("video_groups") or {}).get("groups"):
        return saved
    return {"video_groups": artifacts["video_groups"],
            "prompt_pairs": {**(saved.get("prompt_pairs") or {}), **(artifacts.get("prompt_pairs") or {})}}


def compatible_pairs(artifacts, groups, candidates):
    """Re-admit each complete pair only when its segment direction, floor plan and variant images still match."""
    active = artifacts.get("prompt_pairs") or {}
    restored = {}
    for group in groups:
        sid = group.segment_id
        for pair in (active.get(sid), candidates.get(sid)):
            if pair_is_current(artifacts, group, pair):
                restored[sid] = pair
                break
    return restored


def restore_photography(state, *, max_clips):
    """Recheck the old schedule against the newly approved shots before offering it to photography."""
    from .episode_v2_workflow import validate_groups

    art = state["artifacts"]
    candidate = photography_candidates(state, art)
    if not candidate:
        return {}
    schedule = candidate["video_groups"]
    try:
        groups = VideoGroups.model_validate(schedule).groups
        _, shots = legacy._ordered_shots(art)
        legacy._validate_groups(groups, shots, rounded=rounded_schedule(state))
        validate_groups({**state, "artifacts": {**art, "video_groups": schedule}}, max_clips=max_clips)
        if any(ref.resource_id not in (art.get("asset_specs") or {}) for g in groups for ref in g.references):
            raise ArtifactError("The old grouping references a removed asset")
    except ValueError:
        # The photographer can still reuse individual pairs after saving a corrected grouping.
        return {"video_groups": {}, "prompt_pairs": {}}
    return {"video_groups": schedule, "prompt_pairs": compatible_pairs(art, groups, candidate["prompt_pairs"])}


def write_tools(state, *, asset_tool, max_clips):
    from .episode_v2_workflow import record_pair_repairs, validate_groups, validate_takes
    from .production import _options

    phase = state["dialog"]["phase"]
    art = state["artifacts"]

    def estimate(estimated_ms, reason, expected_version=0):
        version = _next_version(art.get("director_estimate"), expected_version)
        art["director_estimate"] = {"estimated_ms": estimated_ms, "reason": reason, "version": version,
                                    "story_version": art["story_spec"]["version"]}
        return _receipt("director_estimate", version)

    def layout(image_prompt, layout_id=None, scene_id=None, expected_version=0):
        if scene_id is not None:
            place = layout_id_for_scene(art, scene_id)
            if layout_id is not None and layout_id != place:
                raise ArtifactError("The selected scene and floor plan refer to different locations")
            layout_id = place
        if layout_id not in layout_ids(art):
            raise ArtifactError("Choose an important location ID from the current script")
        _check_target(state, layout_id)
        layouts = art.setdefault("layout_specs", {})
        version = _next_version(layouts.get(layout_id), expected_version)
        try:
            validate_image_prompt({"image_prompt": image_prompt})
        except ValueError as exc:
            raise ArtifactError(str(exc)) from exc
        layouts[layout_id] = {"layout_id": layout_id, "image_prompt": image_prompt, "version": version}
        art.get("approved_layouts", {}).pop(layout_id, None)
        for sid in list(art.get("director_draft") or {}):
            if layout_id_for_scene(art, sid) == layout_id:
                art["director_draft"].pop(sid)
                art.get("director_layout_revisions", {}).pop(sid, None)
        return _receipt("layout_specs", version, item_id=layout_id)

    def draft(payload, expected_version=0):
        _check_target(state, payload.scene_id)
        place = layout_id_for_scene(art, payload.scene_id)
        image = (art.get("layout_images") or {}).get(place) or {}
        if place is not None and (not image.get("image") or not image.get("revision")
                or (art.get("approved_layouts") or {}).get(place) != image["revision"]
                or state.get("creative_seen_layouts", {}).get(place) != image["revision"]):
            raise ArtifactError("Author direction against the reviewed scene layout image")
        working = {**art, "director_storyboard": art.get("director_draft") or {}}
        scene = payload.model_dump()
        validate_takes(scene["shots"], state["request"]["production"])
        result = legacy.save_director_scene(working, scene, expected_version)
        art["director_draft"] = result["director_storyboard"]
        revisions = art.setdefault("director_layout_revisions", {})
        if place is not None:
            revisions[payload.scene_id] = image["revision"]
        else:
            revisions.pop(payload.scene_id, None)
        return _receipt("director_draft", expected_version + 1, item_id=payload.scene_id)

    def asset_variant(payload, target=None, subject_id=None, variant_id=None, scene_id=None, required=None,
                      selected=None, expected_version=0, edit_instruction=None):
        if isinstance(target, UpdateVariant):
            payload = payload.model_copy(update={"asset_id": target.asset_id})
            expected_version = target.expected_version
        elif isinstance(target, NewVariant):
            subject_id, variant_id = target.subject_id, target.variant_id
        key = payload.asset_id
        _check_target(state, key if state["dialog"].get("gallery_revision") else key or subject_id)
        art = state["artifacts"]
        specs = art.get("asset_specs", {})
        variants = art.get("asset_variants") or {}
        previous = variants.get(key)
        if key and (key not in specs or not key.startswith(payload.kind + "_")):
            raise ArtifactError("Update needs an existing target.asset_id of the same kind. Omit target to create.")
        if key:
            payload = payload.model_copy(update={
                field: specs[key][field] for field in ("description", "reference_id")
                if field not in payload.model_fields_set and field in specs[key]
            })
        if previous:
            if ((subject_id and subject_id != previous["subject_id"])
                    or (variant_id and variant_id != previous["variant_id"])):
                raise ArtifactError("A saved asset keeps its subject and variant identity")
            subject_id, variant_id = previous["subject_id"], previous["variant_id"]
            if scene_id is None:
                scene_id = previous.get("scene_id")
        variant_id = variant_id or "default"
        if not key and subject_id and variant_id == "default":
            if subject_id in specs and specs[subject_id]["kind"] == payload.kind:
                raise _existing_asset_error(subject_id, specs[subject_id])
            raise ArtifactError("Use an existing subject_id and a new non-default variant_id for add_variant.")
        if not key and expected_version:
            raise ArtifactError("Only an update uses expected_version. Provide the exact target.asset_id to update.")
        if required is None:
            required = (previous or {}).get("required", True)
        if selected is None:
            selected = key in (art.get("selected_variant_ids") or [])
        operation = authored_image_revision(state, key, edit_instruction)
        if previous and previous.get("portrait_version_id"):
            # An ordinary specification update retains the exact selected picture. An explicit
            # gallery edit or a new outfit can still render a new image using this source.
            payload = payload.model_copy(update={"reference_id": specs[key]["reference_id"]})
            if (art.get("portrait_evidence", {}).get(key) or {}).get("clarification"):
                actor = next((a for a in (art.get("story_spec") or {}).get("characters", [])
                              if a.get("asset_id") == key), None)
                if actor:
                    payload = payload.model_copy(update={"name": actor["name"]})
            required, scene_id = True, None
        if operation:
            if not previous or key not in specs:
                raise ArtifactError("图片操作必须对应当前素材的制作规格。")
            subject_id, variant_id = previous["subject_id"], previous["variant_id"]
            scene_id, required = previous.get("scene_id"), previous["required"]
            selected = key in (art.get("selected_variant_ids") or [])
            payload = payload.model_copy(update={
                "reference_id": specs[key].get("reference_id"),
                "name": specs[key]["name"],
                "description": specs[key].get("description", "") if "description" not in payload.model_fields_set
                    else payload.description,
            })
        if payload.kind == "location" and (scene_id not in _scenes(art) or payload.reference_id):
            raise ArtifactError("A location image needs its script scene_id outside payload. Omit reference_id for locations.")
        if scene_id and scene_id not in _scenes(art):
            raise ArtifactError("Unknown asset scene")
        if subject_id and ((subject_id not in specs and subject_id != key) or
                           not subject_id.startswith(payload.kind + "_")):
            raise ArtifactError("Choose an existing subject of the same kind for this variant")
        if subject_id in variants and variants[subject_id]["subject_id"] != subject_id:
            raise ArtifactError("Reference the base subject when registering another variant")
        if payload.kind == "location" and subject_id in variants and not same_location(
            art, variants[subject_id].get("scene_id"), scene_id
        ):
            raise ArtifactError("Location states must refer to the same physical place")
        if variant_id != "default" and not subject_id:
            raise ArtifactError("An alternate appearance needs its base subject ID")
        if subject_id:
            for rid, saved in variants.items():
                if rid != key and saved["subject_id"] == subject_id and saved["variant_id"] == variant_id:
                    raise _existing_asset_error(rid, specs[rid])
        elif not key:
            for rid, saved in specs.items():
                if saved["kind"] == payload.kind and saved["name"] == payload.name:
                    raise _existing_asset_error(rid, saved)
        if not key and subject_id and any(spec["kind"] == payload.kind and spec["name"] == payload.name
                                          for spec in specs.values()):
            payload = payload.model_copy(update={"name": f"{payload.name} ({variant_id})"})
        receipt = json.loads(asset_tool.invoke({"payload": payload.model_dump(), "expected_version": expected_version}))
        assets = state["artifacts"]
        rid = receipt["item_id"]
        assets.setdefault("asset_variants", {})[rid] = {
            "subject_id": subject_id or rid, "variant_id": variant_id, "scene_id": scene_id, "required": required}
        if previous and previous.get("portrait_version_id"):
            assets["asset_variants"][rid]["portrait_version_id"] = previous["portrait_version_id"]
        if operation:
            assets["asset_variants"][rid]["image_revision"] = operation
        elif previous and previous.get("image_revision") and specs[rid]["image_prompt"] == payload.image_prompt:
            assets["asset_variants"][rid]["image_revision"] = previous["image_revision"]
        if payload.kind == "location":
            # Keep frozen input for a legacy image on metadata-only saves.
            if not previous or previous.get("scene_id") != scene_id or specs[rid]["image_prompt"] != payload.image_prompt:
                assets["asset_variants"][rid]["layout_prompt_version"] = scene_layout_version(state.get("creative_references"))
            elif "layout_prompt_version" in previous:
                assets["asset_variants"][rid]["layout_prompt_version"] = previous["layout_prompt_version"]
        picks = list(assets.get("selected_variant_ids") or [])
        if selected and rid not in picks:
            picks.append(rid)
        elif not selected and rid in picks:
            picks.remove(rid)
        assets["selected_variant_ids"] = picks
        variant = assets["asset_variants"][rid]
        receipt.update({field: variant[field] for field in ("subject_id", "variant_id", "scene_id", "required")})
        receipt["selected"] = rid in picks
        return json.dumps(receipt)

    def groups(payload, expected_version=0):
        previous = art.get("video_groups") or {}
        updated = legacy.save_video_groups(art, payload, expected_version, max_clips=max_clips,
                                           provider="veyra-pro-direct", rounded=rounded_schedule(state))
        prior_plan = previous or (state.get("creative_photography_candidates") or {}).get("video_groups") or {}
        validate_groups({**state, "artifacts": updated}, max_clips=max_clips, previous_schedule=prior_plan)
        targets = set(state["dialog"].get("targets") or [])
        if targets:
            before = {g["segment_id"]: g for g in previous.get("groups", []) if g["segment_id"] not in targets}
            after = {g["segment_id"]: g for g in updated["video_groups"]["groups"] if g["segment_id"] not in targets}
            if before != after:
                raise ArtifactError("A local regroup must preserve other segments")
        candidates = photography_candidates(state, art)
        updated["prompt_pairs"] = compatible_pairs(updated, payload.groups, candidates.get("prompt_pairs") or {})
        pending = [g.segment_id for g in payload.groups if g.segment_id not in updated["prompt_pairs"]]
        _, shots = legacy._ordered_shots(updated)
        for group in payload.groups:
            if group.segment_id in pending:
                video_asset_references(updated, group.model_dump(), shots[group.shot_ids[0]][0], [])
        if candidates:
            state["creative_photography_candidates"] = candidates
        state["artifacts"] = updated
        if state["dialog"].get("pending_prompt_repairs"):
            record_pair_repairs(state, {})
        return _receipt("video_groups", expected_version + 1, needs_prompt_pairs=pending)

    def pairs(pairs):
        validate_groups(state, max_clips=max_clips)
        _, shots = legacy._ordered_shots(art)
        group_map = {g.segment_id: g for g in VideoGroups.model_validate(art["video_groups"]).groups}
        saved = dict(art.get("prompt_pairs") or {})
        changed = {}
        edit_bases = dict(art.get("opening_edit_bases") or {})
        _, defaults = _options(state)

        def save_one(pair):
            sid = pair.segment_id
            _check_target(state, sid)
            if sid not in group_map:
                raise ArtifactError("Select an existing segment from video_groups")
            group = group_map[sid]
            scene = shots[group.shot_ids[0]][0]
            refs = pair.reference_ids
            previous = saved.get(sid) or {}
            operation = authored_image_revision(state, sid, pair.edit_instruction)
            authored = pair.model_dump(exclude={"expected_version", "edit_instruction"})
            authored["shot_end_seconds"] = shot_endpoints(group, shots, pair.shot_end_seconds)
            current = pair_is_current(art, group, previous)
            identical = current and all(previous.get(k) == v for k, v in authored.items())
            # 批次被重放时，识别已成功的同一版正文；不同内容仍需通过乐观锁。
            if (identical and pair.expected_version + 1 == previous["version"]
                    and (operation is None or operation == previous.get("image_revision"))):
                return
            version = _next_version(previous, pair.expected_version)
            if current and state["dialog"].get("mode") != "revise":
                if not identical:
                    raise ArtifactError(f"{sid}: reuse the current prompt pair; submit only changed segments")
                return
            bindings = video_asset_references(art, group.model_dump(), scene, refs)
            require_visible_portraits(art, group, shots, refs, [item["resource_id"] for item in bindings])
            locations = [rid for rid in refs if (art.get("asset_specs", {}).get(rid) or {}).get("kind") == "location"]
            place = layout_id_for_scene(art, scene)
            if place is not None and not locations:
                raise ArtifactError("Select the approved location photo for this segment's scene")
            layout_revision = (art.get("approved_layouts") or {}).get(place)
            if place is not None and not layout_revision:
                raise ArtifactError("The segment's important location needs its approved floor plan")
            data = {**authored, "scene_id": scene, "version": version,
                    "video_references": bindings,
                    "direction_digest": pair_direction(art, group),
                    "layout_id": place, "layout_revision": layout_revision,
                    "reference_revisions": {rid: image_pixel_revision(art["variant_images"][rid]) for rid in refs}}
            projection = legacy.project_segment({**art, "video_plan": {sid: data}}, sid)
            prefix = ["opening", "floorplan"] if place is not None else ["opening"]
            projection["asset_ids"] = [*prefix, *(r["resource_id"] for r in bindings)]
            try:
                validate_image_prompt(pair.model_dump())
                validate_final_prompt(projection, state["request"]["production"], audio=defaults["audio"],
                                      rounded=rounded_schedule(state))
                if group.transition == "continue":
                    validate_opening_blocking(pair.video_prompt, group.entry_state)
            except ValueError as exc:
                slots = ", ".join(f"Image {i} = {rid}" for i, rid in enumerate(projection["asset_ids"], 1))
                raise ArtifactError(f"{exc}. {sid} VP reference order: {slots}") from exc
            if operation:
                data["image_revision"] = operation
                edit_bases.pop(sid, None)
            elif (previous.get("image_revision") and previous.get("image_prompt") == pair.image_prompt
                  and previous.get("scene_id") == scene and previous.get("reference_ids") == refs):
                data["image_revision"] = previous["image_revision"]
            elif previous.get("image_prompt") != pair.image_prompt and (state["dialog"].get("mode") == "revise"
                    and previous.get("scene_id") == scene and sid in (art.get("first_frames") or {})):
                edit_bases[sid] = art["first_frames"][sid]
            elif previous.get("scene_id") != scene:
                edit_bases.pop(sid, None)
            changed[sid] = data

        # 重复 ID 的两项均拒绝，避免第一次出现的位置决定最终内容。
        inputs = [item.model_dump() if isinstance(item, PromptPair) else item for item in pairs]
        ids = [item.get("segment_id") if isinstance(item, dict) else None for item in inputs]
        counts = Counter(sid for sid in ids if isinstance(sid, str))
        versions, failed = {}, []
        for index, (item, raw_id) in enumerate(zip(inputs, ids, strict=True)):
            sid = raw_id if isinstance(raw_id, str) and raw_id in group_map else None
            try:
                pair = PromptPair.model_validate(item)
                if counts[pair.segment_id] > 1:
                    raise ArtifactError("Select each segment at most once in a batch")
                save_one(pair)
            except (ValidationError, ArtifactError) as exc:
                issue = {"index": index, "segment_id": sid}
                if isinstance(exc, ValidationError):
                    fields = [{"field": ".".join(map(str, e["loc"])), "code": e["type"], "message": e["msg"]}
                              for e in exc.errors(include_input=False, include_context=False, include_url=False)]
                    issue.update(error="Invalid prompt pair fields", field_errors=fields)
                else:
                    issue["error"] = str(exc)
                if sid is not None:
                    group = group_map[sid]
                    issue.update(expected_version=(saved.get(sid) or {}).get("version", 0),
                                 request_seconds=group.request_seconds)
                    if "opening_blocking" in issue["error"]:
                        issue["entry_state"] = group.entry_state
                failed.append(issue)
            else:
                versions[pair.segment_id] = (changed.get(pair.segment_id) or saved[pair.segment_id])["version"]

        if changed:
            art["prompt_pairs"] = {**saved, **changed}
            art["opening_edit_bases"] = edit_bases
        receipt = {"status": "saved", "name": "prompt_pairs", "items": list(changed), "versions": versions}
        if failed:
            receipt.update(status="partial" if versions else "error", failed=failed)
        record_pair_repairs(state, receipt)
        if failed:
            raise PromptPairSaveError(receipt)
        return json.dumps(receipt)

    def revise_prompt(segment_id, expected_version, image_prompt=None, video_prompt=None, edit_instruction=None):
        previous = (art.get("prompt_pairs") or {}).get(segment_id)
        edits = {k: v for k, v in (("image_prompt", image_prompt), ("video_prompt", video_prompt)) if v is not None}
        error = None
        if not previous or not edits:
            error = "Choose an existing segment and the prompt text to update"
        elif segment_id in (state["dialog"].get("image_revision_requests") or {}):
            if image_prompt is None or video_prompt is not None and video_prompt != previous["video_prompt"]:
                error = "本轮只修改首帧图片，请提供其完整 image_prompt 并保留原视频词。"
        if error:
            failure = {"segment_id": segment_id, "index": 0, "expected_version": (previous or {}).get("version", 0),
                       "error": error}
            receipt = {"status": "error", "name": "prompt_pairs", "items": [], "versions": {}, "failed": [failure]}
            record_pair_repairs(state, receipt)
            raise PromptPairSaveError(receipt)
        kept = {key: previous[key] for key in PromptPair.model_fields if key not in {"expected_version", "edit_instruction"}}
        return pairs([{**kept, **edits, "expected_version": expected_version, "edit_instruction": edit_instruction}])

    duration_rule = ("Round the combined performance to the nearest whole second, .5 up (minimum 5, maximum 15). "
                     if rounded_schedule(state) else
                     "Use the shortest whole second (5–15) covering the performance unless a fixed duration "
                     "or episode total was requested. ")
    definitions = {
        "estimate": [(estimate, "save_director_estimate", Estimate, "Estimate this script, including actions and dialogue.")],
        "layout": [(layout, "save_layout_spec", Layout, "Save one top-down floor plan prompt per important location, shared by all scenes using it.")],
        "director": [(draft, "save_director_scene", Draft, "Save the shots for a script scene, using the approved shared floor plan when it has one.")],
        "assets": [(asset_variant, "save_asset_variant", Variant,
                    "Omit target to create a new subject. To revise an existing state use target.action=update "
                    "with its item_id as asset_id and version as expected_version. Only use add_variant for a new "
                    "state of the same subject. Supply scene_id outside payload for locations. Write the image_prompt "
                    "body for this asset. When creating or revising a scene image with its approved floor plan as Image 1, "
                    "the host prepends the following text. Start your body with the camera, visible areas, materials "
                    "and light. Leave the prefix to the host. Host prefix:\n" +
                    (SCENE_LAYOUT_PREFIX_V2 if scene_layout_version(state.get("creative_references")) == 2 else SCENE_LAYOUT_PREFIX_V1))],
        "photography": [
            (groups, "save_video_groups", Groups, "Schedule one independent take per video. Uncut beats make one take. "
             "Only takes shorter than 5 seconds may share a video with neighboring takes in the same scene; "
             "preserve spoken lines. " + duration_rule + "Save the schedule before writing prompt pairs."),
            (pairs, "save_prompt_pairs", Pairs, "Save the opening and motion prompt for each segment independently. "
             "A batch may return saved versions and failed segment IDs. Retry only the failed segments."),
        ],
    }
    if phase == "photography" and state["dialog"].get("mode") == "revise":
        if state["dialog"].get("image_revision_requests"):
            definitions[phase] = []
        definitions[phase].append((revise_prompt, "revise_segment_prompt", RevisePrompt,
            "Edit only the requested text on one segment. Omit image_prompt for a motion-only edit to reuse the exact opening."))
    return [StructuredTool.from_function(fn, name=name, args_schema=schema, description=desc)
            for fn, name, schema, desc in definitions.get(phase, ())]
