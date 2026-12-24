"""单集审阅的版本判定、阶段交接和提交前校验。媒体调用只在制作节点发生。"""

from copy import deepcopy

from chain_parallelism.api_services.video_routes import VideoCatalog
from chain_parallelism.creative.artifacts import ArtifactError, content_digest
from chain_parallelism.video_concat.client import MAX_CLIPS

STAGES = ("story", "preview", "images", "video_plan", "videos", "delivery")
CHARACTER_STAGES = ("character_image_plan", "character_image")
ARTIFACTS = ("story_emotion_curve", "director_storyboard", "video_groups", "image_seal", "image_bindings", "video_plan", "video_seal")
GOALS = {
    "character_image_plan": "本轮只设计一张角色图。沿用本章角色 ID，保存单个角色的完整生图提示词后交用户确认。",
    "character_image": "本轮角色图已交回。按用户要求修改同一角色或解释现有图片；修改规格或重抽须重新确认。",
    "story": "只完成本集导演简述、故事概要、人物小传和分场剧本，保存后交回审阅。",
    "preview": "按本集场序保存导演分镜、自然分组和实际所需图片规格，提交预览以便用户决定是否生图。",
    "video_plan": "读取本集实际图片绑定和逐段 revision，使用已审拍法写完整视频正文，提交逐段图文审阅。",
    "images": "按用户意见处理参考图或解释故障，补图或重抽须由用户确认图像范围。",
    "videos": "处理分段视频及用户的局部改动；只修改受影响的镜头、图片或正文。",
    "delivery": "回答成片问题，或按用户意见修改相关产物并重新交回相应阶段。",
}


def enabled(state):
    return state.get("request", {}).get("production", {}).get("review_workflow") in {"episode_v1", "episode_v2"}


def baseline(artifacts):
    values = {key: artifacts.get(key) for key in ("story_spec", "director_storyboard", "video_groups", "asset_specs", "video_plan")}
    rounds = artifacts.get("dialog_regenerations") or {}
    values.update(image_rounds=rounds.get("images"), video_rounds=rounds.get("videos"))
    return {key: content_digest(value) for key, value in values.items()}


def manager_goal(state):
    dialog = state["dialog"]
    if dialog["mode"] == "revise":
        return ("按本轮意见回答或局部修订；仅提问时直接用文字答复，已修改的产物才提交审阅。"
                "改动剧本、拍法或素材须回到相应审阅。当前阶段要求：" + GOALS[dialog["phase"]])
    return GOALS[dialog["phase"]]


def _image_seal(state, max_clips=MAX_CLIPS):
    from chain_parallelism.creative.episode_artifacts import image_seal

    production = state["request"]["production"]
    provider = (production.get("video") or {}).get("provider", "veyra-pro")
    limits = VideoCatalog.get(provider).paths
    return image_seal(state["artifacts"], production=production, max_clips=max_clips,
                      min_references=limits.min_reference_images, max_references=limits.max_reference_images)


def try_rebind_images(before, state):
    """已有图的替换可以当场重新绑定；换拍法或需要制作新图时仍由预览页确认。"""
    from chain_parallelism.creative.episode_artifacts import freeze_image_bindings

    if not before.get("image_bindings") or state["dialog"]["phase"] in {"story", "preview"}:
        return False
    old, new = (a.get("video_groups") or {} for a in (before, state["artifacts"]))
    def directions(groups):
        return [{k: v for k, v in g.items() if k != "references"} for g in groups.get("groups", [])]
    if directions(old) != directions(new):
        return False
    candidate = dict(state["artifacts"])
    try:
        candidate["image_seal"] = _image_seal(state)
        candidate["image_bindings"] = freeze_image_bindings(candidate)
    except ValueError:
        return False
    state["artifacts"] = candidate
    return True


def submit_stage(state, *, max_clips=MAX_CLIPS):
    """仅就当前完整版本封存；基线判断支持从后期退回早期审阅。"""
    from chain_parallelism.creative.episode_artifacts import freeze_image_bindings, video_seal

    dialog, artifacts = state["dialog"], state["artifacts"]
    if dialog["phase"] in CHARACTER_STAGES:
        from chain_parallelism.creative.character_image import standalone_character_seal

        standalone_character_seal(state)
        previous, current = dialog["baseline"], baseline(artifacts)
        if any(previous.get(key) != current[key] for key in ("asset_specs", "image_rounds")):
            return "character_image_plan"
        return dialog["phase"]
    if (artifacts.get("story_spec") or {}).get("schema_version") != 3:
        raise ArtifactError("请先保存本集的 V3 剧本。")
    old, current = dialog["baseline"], baseline(artifacts)
    changed = {key for key in current if current[key] != old.get(key)}
    phase = dialog["phase"]
    if "story_spec" in changed:
        phase = "story"
    elif changed & {"director_storyboard", "asset_specs", "image_rounds"}:
        phase = "preview"
    elif "video_groups" in changed:
        # 仅换用已有实图时可以立即审新版图文。新镜序或欠缺素材则先确认分镜。
        all_bound = False
        if phase not in {"story", "preview"} and artifacts.get("image_seal"):
            try:
                all_bound = freeze_image_bindings(artifacts) == artifacts.get("image_bindings")
            except ValueError:
                pass
        phase = "video_plan" if all_bound else "preview"
    elif changed & {"video_plan", "video_rounds"}:
        phase = "video_plan"
    try:
        if phase == "preview":
            artifacts["image_seal"] = _image_seal(state, max_clips)
        elif phase == "video_plan":
            artifacts["video_seal"] = video_seal(artifacts)
    except ValueError as exc:
        raise ArtifactError(str(exc)) from exc
    return phase


def require_reviewable(state):
    from chain_parallelism.creative.episode_artifacts import require_image_seal, require_video_seal

    artifacts, phase = state["artifacts"], state["dialog"]["phase"]
    if phase in CHARACTER_STAGES:
        from chain_parallelism.creative.character_image import standalone_character_seal, was_standalone_character

        standalone_character_seal(state)
        if phase == "character_image" and not state["dialog"].get("media_failure"):
            rid = state["dialog"]["character_asset_id"]
            row = (artifacts.get("render_manifest") or {}).get("images", {}).get(rid) or {}
            image = row.get("image") or {}
            if (not was_standalone_character(artifacts, rid) or image.get("resource_id") != rid
                    or not all(image.get(key) for key in ("asset_id", "content_sha256", "s3_url"))):
                raise ArtifactError("当前版本的角色图尚无成功回执。")
    elif phase == "story":
        if (artifacts.get("story_spec") or {}).get("schema_version") != 3:
            raise ArtifactError("当前没有可审阅的本集剧本。")
    elif phase in {"preview", "images"}:
        require_image_seal(artifacts)
    else:
        require_video_seal(artifacts)


def after_images(state, output):
    """图片成功后自动开始一个文字工作回合；此交接不授权制作任何视频。"""
    artifacts = {**state["artifacts"], **output["artifacts"]}
    return {**deepcopy(state["dialog"]), "phase": "video_plan", "mode": "create", "ready": False,
            "turn": state["dialog"]["turn"] + 1, "baseline": baseline(artifacts),
            "feedback": "", "user_record_id": "", "message": "", "allow_source_rewrite": False,
            "production_approval": "", "regeneration_requests": [], "media_failure": False}
