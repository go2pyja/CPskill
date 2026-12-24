"""Isolated author contexts and opt-in, read-only opening-frame inspection."""

from langchain_core.messages import HumanMessage

from chain_parallelism.creative.artifacts import ArtifactError
from chain_parallelism.creative.episode_layouts import layout_id_for_scene
from chain_parallelism.creative.image_prompt import SCENE_SKILL_ID
from chain_parallelism.skill_runtime.registry import reference_content

ROLE = {
    "story": "writer", "estimate": "director", "layout": "director", "director": "director",
    "assets": "assets", "photography": "cinematographer", "frames": "cinematographer",
    "character_image_plan": "director", "character_image": "director",
    "videos": "cinematographer", "delivery": "cinematographer",
}
ROLE_BRIEFS = {
    "writer": "You are the episode screenwriter. Adapt the source, preserve locked lines, and write an emotion curve. Classify every scene's physical space in layout_id. Reuse a stable location ID for scenes in the same important space, including changes of light or time. Set null for an independent cutaway whose spatial relationships do not matter. A place appearing once can merit a plan when movement, occlusion or a reverse angle matters.",
    "director": "You are the episode director and production designer. Estimate before planning. Stage the whole episode against its approved floor plans. Design only necessary base visuals and user-requested variants. Leave video grouping to photography.",
    "assets": "Design episode reference assets from the approved script, shots and current asset register. Keep locked identities, costume changes, prop handoffs, spatial relationships and the user's revision scope. Use read_artifact to resolve omitted or incomplete evidence before authoring an affected asset.",
    "cinematographer": "You are the episode cinematographer. Read the approved script, director shots and approved asset catalogue. Schedule one independently cut take per video, treating all its uncut beats as one. Only takes shorter than five seconds may join adjacent takes from the same scene. Write paired prompts in batches, by scene for long episodes. Keep every segment independently addressable.",
}
ROLE_SKILLS = {
    "writer": (),
    "director": ("shaowenwei-location-layout",),
    "assets": ("image-prompt-writing",),
    "cinematographer": ("take-segment-prompts",),
}
_PRIOR_SKILLS = {"shaowenwei-location-layout": ("scene-layout-design",),
                 "take-segment-prompts": ("location-segment-prompts", "segment-prompt-authoring")}
LOCAL_FIELDS = ("creative_messages", "creative_loaded", "creative_dialog_turn", "creative_answer_round",
                "creative_known_record_ids")


def enabled(state):
    return state["request"].get("production", {}).get("review_workflow") == "episode_v2"


def switch_author(state):
    """Archive the outgoing role; keep token/turn/retrieval budgets shared across roles."""
    role = ROLE[state["dialog"]["phase"]]
    old = state.get("creative_role")
    # 资产设计只在已有的阶段交接或新一轮用户修订时重新投影。同一轮的模型调用及工具回执必须成对保留。
    fresh_asset_turn = role == "assets" and state["dialog"].get("turn") != state.get("creative_dialog_turn")
    if old == role and not fresh_asset_turn:
        return state, {}
    archive = dict(state.get("creative_role_contexts") or {})
    if old and old != "assets":
        archive[old] = {k: state[k] for k in LOCAL_FIELDS if k in state}
    restored = {"creative_messages": [], "creative_loaded": [], "creative_dialog_turn": 0, "creative_known_record_ids": [],
                "creative_answer_round": state.get("clarification_round", 0), **archive.pop(role, {})}
    delta = {**restored, "creative_role": role, "creative_role_contexts": archive}
    return {**state, **delta}, delta


def role_skill_ids(role, references):
    """按任务快照选用已固定的角色技能版本。"""
    selected = []
    for name in ROLE_SKILLS[role]:
        for candidate in (name, *_PRIOR_SKILLS.get(name, ())):
            key = "skill." + candidate
            if key in references:
                selected.append(key)
                break
        else:
            raise KeyError(f"No pinned {name} skill for {role}")
    if role == "assets" and SCENE_SKILL_ID in references:
        selected.append(SCENE_SKILL_ID)
    return selected


def role_instructions(role, references):
    skill_ids = role_skill_ids(role, references)
    instructions = [ROLE_BRIEFS[role]]
    if SCENE_SKILL_ID in skill_ids:
        instructions.append(
            "Apply scene-environment-prompt only to a people-free location asset with its approved floor plan "
            "as Image 1. For that asset, use its rules in place of image-prompt-writing. For character and prop "
            "assets and locations without an approved floor plan, use image-prompt-writing."
        )
    instructions.extend(reference_content(references[key]) for key in skill_ids)
    return "\n\n".join(instructions)


def new_answers(state):
    begin = state.get("creative_answer_round", 0)
    end = state.get("clarification_round", 0)
    expected = {f"obs_clarification_{i}" for i in range(begin + 1, end + 1)}
    keys = [row["evidence_locator"].removeprefix("record:") for row in state.get("observations", [])
            if row.get("source_system") == "producer.ask_user" and row.get("id") in expected
            and str(row.get("evidence_locator", "")).startswith("record:")]
    return {key: state["records"][key] for key in keys if key in state["records"]}


async def image_block(store, task_id, row):
    from .production import _verify_image

    image = row["image"]
    await _verify_image(store, task_id, image["resource_id"], image)
    url = await store.reference_image_url(image["s3_url"], task_id=task_id, expires_in=900)
    return {"type": "image_url", "image_url": {"url": url}}


def layouts_for_direction(state):
    if not enabled(state) or state["dialog"]["phase"] != "director":
        return []
    art = state["artifacts"]
    requested = state["dialog"].get("targets") or []
    candidates = requested or [s["scene_id"] for s in art["story_spec"]["scenes"]]
    approved = art.get("approved_layouts") or {}
    drafts, revisions = art.get("director_draft") or {}, art.get("director_layout_revisions") or {}
    plans = {sid: layout_id_for_scene(art, sid) for sid in candidates}
    remaining = [lid for sid, lid in plans.items() if lid and
                 (sid not in drafts or revisions.get(sid) != approved.get(lid))]
    if requested and not remaining:
        remaining = [lid for lid in plans.values() if lid]
    return list(dict.fromkeys(remaining))[:4]


async def director_images(state, ctx):
    ids = layouts_for_direction(state)
    blocks = []
    art = state["artifacts"]
    for key in ids:
        row = (art.get("layout_images") or {}).get(key) or {}
        if not row.get("image") or not row.get("revision") or row["revision"] != (art.get("approved_layouts") or {}).get(key):
            raise ArtifactError(f"Missing approved floor plan for {key}")
        scenes = [s["scene_id"] for s in art["story_spec"]["scenes"] if layout_id_for_scene(art, s["scene_id"]) == key]
        blocks.append({"type": "text", "text": f"Approved floor plan {key}, revision {row['revision']}. Scenes: {', '.join(scenes)}."})
        blocks.append(await image_block(ctx.reporter.store, ctx.task_id, row))
    return [HumanMessage(content=blocks)] if blocks else []


def asset_plan_scenes(state):
    """Map each approved plan needed for this asset turn to its script scenes."""
    if (not enabled(state) or state["dialog"]["phase"] != "assets"
            or SCENE_SKILL_ID not in (state.get("creative_references") or {})):
        return {}
    art = state["artifacts"]
    scenes = (art.get("story_spec") or {}).get("scenes") or []
    plans = {s["scene_id"]: layout_id_for_scene(art, s["scene_id"]) for s in scenes}
    selected = set(art.get("approved_layouts") or {})
    targets = state["dialog"].get("targets") or []
    if targets:
        specs, variants = art.get("asset_specs") or {}, art.get("asset_variants") or {}
        requested = set()
        for target in targets:
            if target in specs:
                if specs[target]["kind"] == "location":
                    scene_id = variants.get(target, {}).get("scene_id")
                    requested.add(plans.get(scene_id))
            else:
                requested.add(plans.get(target, target))
        selected.intersection_update(requested)
    by_layout = {}
    for scene_id, layout_id in plans.items():
        if layout_id and layout_id in selected:
            by_layout.setdefault(layout_id, []).append(scene_id)
    return by_layout


async def asset_layout_images(state, ctx):
    """Attach verified approved plans transiently to this model call."""
    blocks = []
    art = state["artifacts"]
    for lid, scene_ids in asset_plan_scenes(state).items():
        row = (art.get("layout_images") or {}).get(lid) or {}
        if not row.get("image") or not row.get("revision") or row["revision"] != (art.get("approved_layouts") or {}).get(lid):
            raise ArtifactError(f"Missing approved floor plan for {lid}")
        label = (f"Approved floor plan layout_id={lid}, revision={row['revision']}, "
                 f"scene_ids: {', '.join(scene_ids)}. Use this plan only for the listed scenes.")
        blocks.append({"type": "text", "text": label})
        blocks.append(await image_block(ctx.reporter.store, ctx.task_id, row))
    return [HumanMessage(content=blocks)] if blocks else []


async def inspect_frames(state, runtime, writer, config, *, segment_ids):
    """Keep the explicit review receipt while independently inspecting each selected segment."""
    from .frame_assessment import assess_frame

    ids = list(dict.fromkeys(segment_ids))
    frames = state["artifacts"].get("first_frames") or {}
    if not ids or set(ids) - set(frames):
        raise ArtifactError("Select one or more available opening frames")
    result = {}
    for key in ids:
        assessment = await assess_frame(state, runtime, writer, config, segment_id=key, allow_rewrite=False,
                                        focus=state["dialog"].get("feedback") or "")
        result[key] = {"segment_id": key, "frame_revision": frames[key]["revision"],
                       "observation": assessment["observation"], "suggestion": assessment["suggestion"]}
    return result
