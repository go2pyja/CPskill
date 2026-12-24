"""单集工作流按阶段使用的原文入口和有来源的节选。"""

from chain_parallelism.creative.artifacts import ArtifactError
from chain_parallelism.creative.image_prompt import REQUIRED_IMAGE_FILE
from chain_parallelism.creative.video_prompt import REQUIRED_PROMPT_FILES

SCRIPT = "ai-script-writer/"
DIRECTOR = "laotang-cinematic-storyboard-s9/"
STAGE_MATERIALS = {
    "story": (SCRIPT + "SKILL.md", SCRIPT + "phase-guides/phase4-scene-script.md"),
    "preview": (
        DIRECTOR + "SKILL.md", DIRECTOR + "references/story-workflow.md",
        DIRECTOR + "references/routing-and-duration.md#duration",
        DIRECTOR + "references/routing-and-duration.md#preview-route",
        DIRECTOR + "references/output-templates.md#preview",
        DIRECTOR + "references/quality-checklist.md#coverage",
    ),
    "images": (REQUIRED_IMAGE_FILE,),
    "video_plan": (DIRECTOR + "references/output-templates.md#final", *REQUIRED_PROMPT_FILES),
}


def required_materials(references, stage):
    """按原文件及节名解析实际 ID，保证呈现给模型的导航和写入门槛一致。"""
    selected = []
    for key in STAGE_MATERIALS[stage]:
        path, _, section = key.partition("#")
        row = next((ref for ref in references.values()
                    if ref.get("source_file") == path and
                    (ref.get("section") == section if section else ref["id"] == ref["document_id"])), None)
        if row is None:
            raise ArtifactError(f"episode_skill_unavailable: {key}")
        selected.append({"file": key, "reference_id": row["id"]})
    return selected


def require_prior_reads(references, loaded, stage):
    """文件全文已读可覆盖节选；完整分页读取也可覆盖全文，搜索和同批读取均不计入。"""
    missing = []
    for item in required_materials(references, stage):
        ref = references[item["reference_id"]]
        if ref["id"] in loaded or ref["document_id"] in loaded:
            continue
        parts = [part["id"] for part in references.values()
                 if "span" in part and not part.get("section") and part["document_id"] == ref["document_id"]]
        if not parts or any(part not in loaded for part in parts):
            missing.append(item["reference_id"])
    if missing:
        raise ArtifactError("episode_skill_reads_required: use Retrieval_skill for "
                            + ", ".join(missing) + " and read the results before writing in the next turn.")


def review_turn_context(state, review):
    """媒体回到同一会话后只给版本索引；Manager 按需分页读取每个段的真实绑定。"""
    phase = state["dialog"]["phase"]
    artifacts = state["artifacts"]
    if state["request"]["production"].get("review_workflow") == "episode_v2" and phase not in {"character_image_plan", "character_image"}:
        dialog = state["dialog"]
        review["story_version"] = (artifacts.get("story_spec") or {}).get("version", 0)
        if dialog.get("mode") == "revise":
            if phase == "assets" and set(dialog.get("targets") or []).intersection(artifacts.get("portrait_evidence") or {}):
                review["goal"] += (" 针对上传角色，用主 Agent 本轮落实的原图可见特征和用户指定造型编写"
                                   "定妆图的修改或重生提示词。保留其余已采用的细节。")
            if gallery := dialog.get("gallery_revision"):
                review["user_feedback"] = {"kind": gallery["kind"], "items": gallery["items"]}
                if requests := dialog.get("image_revision_requests"):
                    review["image_revision_requests"] = requests
                    review["goal"] += (
                        " 按每项已选择的方式执行。edit：写 edit_instruction，直接说明要改画面中的什么、保留什么，"
                        "并在 image_prompt 保存改后画面的完整描述。程序把当前图作为 Image 1，只将增量指令发给生图接口，"
                        "自动编号其余参考图。在指令中使用人物或场景名称。regenerate：按意见写独立完整的 image_prompt，"
                        "使用原有角色、场景、平面图等参考。空意见的 regenerate 已按原案登记，仅处理其余条目。"
                    )
                else:
                    review["goal"] += " 逐项处理选中素材的意见，保持其它素材；如判断无需改动，可直接解释。"
            previous = next((row for row in reversed(dialog.get("history", []))
                             if row.get("role") == "assistant" and row.get("round") == dialog.get("round")), None)
            if previous:
                review["reviewed_message"] = {"stage": previous["stage"], "text": previous["text"]}
        stages = {"story": ["story"], "estimate": [], "layout": [], "director": ["preview"],
                  "assets": ["images"], "photography": ["video_plan"]}
        review["required_reads"] = {stage: required_materials(state["creative_references"], stage)
                                    for stage in stages.get(phase, [])}
        review["artifact_ids"] = {name: list(artifacts[name]) for name in
                                  ("layout_specs", "layout_images", "director_draft", "director_storyboard",
                                   "asset_variants", "variant_images", "prompt_pairs", "first_frames") if artifacts.get(name)}
        review["targets"] = state["dialog"].get("targets", [])
        if phase in {"layout", "director", "assets", "photography"}:
            scenes = (artifacts.get("story_spec") or {}).get("scenes", [])
            review["scene_layout_ids"] = {s["scene_id"]: s.get("layout_id", s["scene_id"]) for s in scenes}
        if phase == "photography":
            review["reference_order"] = (
                "Image 1 is the opening. With a location layout, use Image 2 for its floor plan and start assets at Image 3. "
                "For an independent cutaway, start assets at Image 2 or use the opening alone. "
                "Name each asset's visual purpose in group.references order, then append "
                "opening reference_ids not already included. These assets also go to the VP video request."
            )
            schedule = artifacts.get("video_groups") or {}
            if schedule.get("groups"):
                review["groups_version"] = schedule.get("version", 0)
                review["needs_prompt_pairs"] = [g["segment_id"] for g in schedule["groups"]
                                                if g["segment_id"] not in (artifacts.get("prompt_pairs") or {})]
                review["reuse"] = "Keep the validated grouping and existing pairs unless this turn changes them. Write only missing or explicitly revised segments."
        return review
    if phase in {"character_image_plan", "character_image"}:
        stages = ["images"]
    elif phase in {"video_plan", "videos", "delivery"}:
        stages = ["video_plan"]
    elif phase in {"preview", "images"}:
        stages = ["preview", "images"]
    else:
        stages = ["story"]
    review["required_reads"] = {stage: required_materials(state["creative_references"], stage) for stage in stages}
    resource_id = state["dialog"].get("character_asset_id")
    if resource_id:
        spec = (artifacts.get("asset_specs") or {}).get(resource_id) or {}
        # 暴露稳定资源标识，正文仍按需读取；图片是否成功以执行器保存的回执为准。
        image = ((artifacts.get("render_manifest") or {}).get("images") or {}).get(resource_id) or {}
        review["chapter_character"] = {"asset_id": resource_id, "name": spec.get("name"),
                                       "version": spec.get("version"), "image_available": bool(image.get("image"))}
    if phase == "video_plan":
        review["image_bindings"] = {sid: row["bindings_revision"] for sid, row in
                                    (artifacts.get("image_bindings") or {}).items()}
        review["read_bindings"] = "Read each needed segment's image_bindings fields before writing its final prompt."
    return review
